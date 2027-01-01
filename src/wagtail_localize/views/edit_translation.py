import contextlib
import json
import os
import tempfile

import polib

from django.conf import settings
from django.contrib.admin.utils import quote
from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.serializers.json import DjangoJSONEncoder
from django.db import models, transaction
from django.db.models import F
from django.forms import Media
from django.http import Http404, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.decorators import method_decorator
from django.utils.functional import cached_property
from django.utils.text import capfirst, slugify
from django.utils.translation import gettext as _
from django.views.decorators.http import require_GET, require_POST
from modelcluster.fields import ParentalKey
from rest_framework import serializers, status
from rest_framework.authentication import SessionAuthentication
from rest_framework.decorators import (
    api_view,
    authentication_classes,
    permission_classes,
)
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from wagtail import VERSION as WAGTAIL_VERSION
from wagtail import blocks
from wagtail.admin import messages
from wagtail.admin.modal_workflow import render_modal_workflow
from wagtail.admin.panels import FieldPanel, InlinePanel, ObjectList, TabbedInterface
from wagtail.admin.panels import PanelGroup as BaseCompositeEditHandler
from wagtail.admin.panels import get_edit_handler as get_snippet_edit_handler
from wagtail.admin.templatetags.wagtailadmin_tags import avatar_url
from wagtail.admin.ui.components import MediaContainer
from wagtail.admin.views.pages.utils import get_valid_next_url_from_request
from wagtail.coreutils import cautious_slugify
from wagtail.documents.blocks import DocumentChooserBlock
from wagtail.documents.models import AbstractDocument
from wagtail.fields import RichTextField, StreamField
from wagtail.images.blocks import ImageChooserBlock
from wagtail.images.models import AbstractImage
from wagtail.models import DraftStateMixin, TranslatableMixin
from wagtail.rich_text import expand_db_html
from wagtail.snippets.blocks import SnippetChooserBlock
from wagtail.snippets.models import get_snippet_models
from wagtail.snippets.permissions import get_permission_name, user_can_edit_snippet_type
from wagtail.utils.decorators import xframe_options_sameorigin_override

from wagtail_localize.compare import compare_source_texts
from wagtail_localize.compat import DATE_FORMAT
from wagtail_localize.machine_translators import get_machine_translator
from wagtail_localize.models import (
    OverridableSegment,
    RichTextNotImported,
    SegmentOverride,
    Translation,
    TranslationSource,
    TranslationUnit,
    UnitTranslation,
)
from wagtail_localize.strings import (
    StringValue,
    extract_strings,
    get_lost_formats,
    is_same_rich_text,
    restore_translated_rich_text,
)


if WAGTAIL_VERSION >= (8, 0):
    import swapper

    Page = swapper.load_model("wagtailcore", "Page")
else:
    from wagtail.models import Page


class UserSerializer(serializers.ModelSerializer):
    full_name = serializers.ReadOnlyField(source="get_full_name")
    avatar_url = serializers.SerializerMethodField("get_avatar_url")

    def get_avatar_url(self, user):
        return avatar_url(user, size=25)

    class Meta:
        model = get_user_model()
        fields = ["full_name", "avatar_url"]


class UnitTranslationSerializer(serializers.ModelSerializer):
    segment_id = serializers.ReadOnlyField(source="unit_id")
    error = serializers.ReadOnlyField(source="get_error")
    comment = serializers.ReadOnlyField(source="get_comment")
    last_translated_by = UserSerializer()
    needs_review = serializers.SerializerMethodField()
    source_changed = serializers.ReadOnlyField(source="has_source_changed")
    rich_text = serializers.SerializerMethodField()

    def get_needs_review(self, translation):
        return translation.translated_from != translation.unit.source_text

    def get_rich_text(self, translation):
        if not translation.unit.rich:
            return None

        widget = get_rich_text_widget(self.context["source_instance"], translation.unit)
        return {
            "html": expand_db_html(translation.data),
            "value": widget.format_value(translation.data),
            "lost_formats": get_formats_lost_in_editor(widget, translation.data),
        }

    class Meta:
        model = UnitTranslation
        fields = [
            "segment_id",
            "data",
            "error",
            "comment",
            "last_translated_by",
            "needs_review",
            "source_changed",
            "rich_text",
        ]


class SegmentOverrideSerializer(serializers.ModelSerializer):
    segment_id = serializers.SerializerMethodField("get_segment_id")
    error = serializers.ReadOnlyField(source="get_error")

    def get_segment_id(self, override):
        if "translation_source" in self.context:
            translation_source = self.context["translation_source"]

            try:
                return (
                    translation_source.overridablesegment_set.only("id")
                    .get(
                        context_id=override.context_id,
                    )
                    .id
                )
            except OverridableSegment.DoesNotExist:
                return

    class Meta:
        model = SegmentOverride
        fields = ["segment_id", "data", "error"]


class TabHelper:
    def __init__(self, instance):
        self.instance = instance

    @cached_property
    def edit_handler(self):
        if isinstance(self.instance, Page):
            return self.instance.get_edit_handler()
        else:
            return get_snippet_edit_handler(self.instance.__class__)

    @cached_property
    def tabs(self):
        tabs = []

        if isinstance(self.edit_handler, TabbedInterface):
            for tab in self.edit_handler.children:
                # On Pages, the TabbedInterface children are instances of ObjectList
                # which contain the fields
                # On Snippets, the fields can be added directly into the TabbedInterface
                # In this case, we do not want to add any tabs and instead just fall back
                # to the default "Content" tab added below.
                if isinstance(tab, ObjectList):
                    tabs.append(tab.heading)

        # Add a default "Content" tab if this object doesn't have any tabs
        if not tabs:
            tabs = [_("Content")]

        return tabs

    @property
    def tabs_with_slugs(self):
        return [
            {
                "label": label,
                "slug": cautious_slugify(label),
            }
            for label in self.tabs
        ]

    @cached_property
    def field_tab_mapping(self):
        # ObjectList used to inherit from TabbedInterface pre 3.0. Now they both inherit from PanelGroup
        # Ideally we would check on PanelGroup, however FieldRowPanel and MultiRowPanel do so too, but we're
        # only interested in "tabbing"
        is_tabbed = isinstance(self.edit_handler, TabbedInterface | ObjectList)

        if is_tabbed:
            field_tabs = {}
            for tab in self.edit_handler.children:
                form_options = tab.get_form_options()
                required_fields = form_options.get("fields", [])
                required_formsets = form_options.get("formsets", {}).keys()

                for tab_field in required_fields:
                    field_tabs[tab_field] = tab.heading

                for tab_formset in required_formsets:
                    field_tabs[tab_formset] = tab.heading

            return field_tabs
        else:
            return {}

    def get_field_tab(self, field_name):
        if field_name in self.field_tab_mapping:
            return self.field_tab_mapping[field_name]
        else:
            raise KeyError(f"Cannot find tab for field '{field_name}''")

    @cached_property
    def field_ordering_mapping(self):
        # ObjectList used to inherit from TabbedInterface pre 3.0. Now they both inherit from PanelGroup
        # Ideally we would check on PanelGroup, however FieldRowPanel and MultiRowPanel do so too, but we're
        # only interested in "tabbing"
        is_tabbed = isinstance(self.edit_handler, TabbedInterface | ObjectList)

        if is_tabbed:
            field_orderings = {}
            order = 0
            for tab in self.edit_handler.children:
                form_options = tab.get_form_options()
                required_fields = form_options.get("fields", [])
                required_formsets = form_options.get("formsets", {})
                for tab_field in required_fields:
                    # TODO(someday): Orderings of fields within inline panels.
                    # (currently, they will all be assigned the same order value,
                    # so they will end up being order by how they are defined on
                    # the model instead of the panel definition.
                    # But this should be OK for most people)
                    field_orderings[tab_field] = order
                    order += 1

                for tab_formset in required_formsets:
                    field_orderings[tab_formset] = order
                    order += 1

            return field_orderings
        else:
            return {}

    def get_field_order(self, field_name):
        if field_name in self.field_ordering_mapping:
            return self.field_ordering_mapping[field_name]
        else:
            raise KeyError(f"Cannot find ordering for field '{field_name}''")

    @cached_property
    def field_edit_handler_mapping(self):
        # TODO (someday): Extract mappings out of inline panels
        field_edit_handlers = {}

        def walk(edit_handler):
            if isinstance(edit_handler, BaseCompositeEditHandler):
                for child in edit_handler.children:
                    walk(child)

            elif isinstance(edit_handler, FieldPanel):
                field_edit_handlers[edit_handler.field_name] = edit_handler

            elif (
                isinstance(edit_handler, InlinePanel) and edit_handler.model is not None
            ):
                for panel in edit_handler.child_edit_handler.children:
                    walk(panel)

        walk(self.edit_handler)

        return field_edit_handlers

    def get_field_edit_handler(self, field_name):
        if field_name in self.field_edit_handler_mapping:
            return self.field_edit_handler_mapping[field_name]


class FieldHasNoEditPanelError(KeyError):
    pass


def get_segment_location_info(
    source_instance, tab_helper, content_path, field_path, widget=False
):
    content_path_components = content_path.split(".")
    field_path_components = field_path.split(".")
    field = source_instance._meta.get_field(field_path_components[0])

    # Work out which tab the segment is on from edit handler
    try:
        tab = cautious_slugify(tab_helper.get_field_tab(field.name))
    except KeyError as err:
        raise FieldHasNoEditPanelError from err

    order = tab_helper.get_field_order(field.name)

    def widget_from_field(field):
        if isinstance(field, models.ForeignKey):
            if issubclass(field.related_model, Page):
                edit_handler = tab_helper.get_field_edit_handler(field.name)

                # @see https://github.com/wagtail/wagtail/pull/7684
                # the target_models is set in the ModelFieldRegistry for ForeignKeys
                widget_overrides = edit_handler.get_form_options().get("widgets", {})
                # Check for explicit `page_types` kwarg in PageChooserPanel
                if field.name in widget_overrides and hasattr(
                    widget_overrides[field.name], "target_models"
                ):
                    allowed_page_types = [
                        f"{model._meta.app_label}.{model._meta.model_name}"
                        for model in widget_overrides[field.name].target_models
                    ]
                else:
                    from wagtail.admin.forms.models import registry

                    allowed_page_types = [
                        f"{model._meta.app_label}.{model._meta.model_name}"
                        for model in registry.foreign_key_lookup(field)[
                            "widget"
                        ].target_models
                    ]
                return {
                    "type": "page_chooser",
                    "allowed_page_types": allowed_page_types,
                }

            elif issubclass(field.related_model, AbstractDocument):
                return {"type": "document_chooser"}

            elif issubclass(field.related_model, AbstractImage):
                return {"type": "image_chooser"}

            elif issubclass(field.related_model, tuple(get_snippet_models())):
                chooser_url = reverse(
                    f"wagtailsnippetchoosers_{field.related_model._meta.app_label}_{field.related_model._meta.model_name}:choose"
                )
                return {
                    "type": "snippet_chooser",
                    "snippet_model": {
                        "app_label": field.related_model._meta.app_label,
                        "model_name": field.related_model._meta.model_name,
                        "verbose_name": field.related_model._meta.verbose_name,
                        "verbose_name_plural": field.related_model._meta.verbose_name_plural,
                    },
                    "chooser_url": chooser_url,
                }

        elif isinstance(
            field,
            models.CharField | models.TextField | models.EmailField | models.URLField,
        ):
            return {
                "type": "text",
            }

        return {"type": "unknown"}

    def widget_from_block(block, content_components=None):
        if isinstance(block, blocks.PageChooserBlock):
            return {
                "type": "page_chooser",
                "allowed_page_types": [
                    f"{model._meta.app_label}.{model._meta.model_name}"
                    # Note: Unlike PageChooserPanel, the block doesn't automatically fall back to [Page]
                    for model in block.target_models or [Page]
                ],
            }

        elif isinstance(block, DocumentChooserBlock):
            return {"type": "document_chooser"}

        elif isinstance(block, ImageChooserBlock):
            return {"type": "image_chooser"}

        elif isinstance(block, SnippetChooserBlock):
            chooser_url = reverse(
                f"wagtailsnippetchoosers_{block.target_model._meta.app_label}_{block.target_model._meta.model_name}:choose"
            )
            return {
                "type": "snippet_chooser",
                "snippet_model": {
                    "app_label": block.target_model._meta.app_label,
                    "model_name": block.target_model._meta.model_name,
                    "verbose_name": block.target_model._meta.verbose_name,
                    "verbose_name_plural": block.target_model._meta.verbose_name_plural,
                },
                "chooser_url": chooser_url,
            }

        elif isinstance(
            block,
            blocks.CharBlock
            | blocks.TextBlock
            | blocks.RichTextBlock
            | blocks.EmailBlock
            | blocks.URLBlock,
        ):
            return {
                "type": "text",
            }
        elif (
            isinstance(block, blocks.StructBlock | blocks.StreamBlock)
            and content_components
            and isinstance(content_components, list)
        ):
            block_field_name = content_components.pop(0)
            return widget_from_block(
                block.child_blocks.get(block_field_name), content_components
            )
        elif isinstance(block, blocks.ListBlock):
            if content_components is not None:
                return widget_from_block(block.child_block, content_components[1:])
            return widget_from_block(block.child_block)

        return {"type": "unknown"}

    if isinstance(field, StreamField):
        block_type_name = field_path_components[1]
        block_type = field.stream_block.child_blocks[block_type_name]

        if isinstance(block_type, blocks.StructBlock | blocks.StreamBlock):
            block_field_name = field_path_components[2]
            block_field = block_type.child_blocks[block_field_name].label
            content_components = field_path_components[2:]
        elif isinstance(block_type, blocks.ListBlock):
            block_field = None
            content_components = None
            if isinstance(
                block_type.child_block, blocks.StructBlock | blocks.StreamBlock
            ):
                block_field_name = field_path_components[3]
                block_field = block_type.child_block.child_blocks[
                    block_field_name
                ].label
                content_components = field_path_components[2:]
        else:
            block_field = None
            content_components = None

        return {
            "tab": tab,
            "field": capfirst(block_type.label),
            "order": order,
            "blockId": content_path_components[1],
            "fieldHelpText": "",
            "subField": block_field,
            "widget": widget_from_block(block_type, content_components)
            if widget
            else None,
        }

    elif (
        isinstance(field, models.ManyToOneRel)
        and isinstance(field.remote_field, ParentalKey)
        and issubclass(field.related_model, TranslatableMixin)
    ):
        child_field = field.related_model._meta.get_field(field_path_components[1])

        return {
            "tab": tab,
            "field": capfirst(field.related_model._meta.verbose_name),
            "order": order,
            "blockId": content_path_components[1],
            "fieldHelpText": getattr(child_field, "help_text", ""),
            "subField": capfirst(child_field.verbose_name)
            if hasattr(child_field, "verbose_name")
            else None,
            "widget": widget_from_field(child_field) if widget else None,
        }

    else:
        return {
            "tab": tab,
            "field": capfirst(field.verbose_name),
            "order": order,
            "blockId": None,
            "fieldHelpText": getattr(field, "help_text", ""),
            "subField": None,
            "widget": widget_from_field(field) if widget else None,
        }


def get_unit_label(source_instance, unit):
    """
    Returns the name that the translation editor shows for a unit.
    """
    try:
        location = get_segment_location_info(
            source_instance,
            TabHelper(source_instance),
            unit.context.path,
            unit.context.get_field_path(source_instance),
        )
    except FieldHasNoEditPanelError:
        return unit.location

    if location["subField"]:
        return f"{location['field']} ({location['subField']})"
    return location["field"]


def get_rich_text_widget(source_instance, unit):
    """
    Returns the rich text editor of the field or block that a unit comes from, so
    that its translation is edited with the same features.
    """
    field_name, *path = unit.context.get_field_path(source_instance).split(".")
    field = source_instance._meta.get_field(field_name)

    if isinstance(field, models.ManyToOneRel):
        # A field of an inline child object
        field_name, *path = path
        field = field.related_model._meta.get_field(field_name)

    if isinstance(field, RichTextField):
        return field.formfield().widget

    block = field.stream_block
    for name in path:
        if isinstance(block, blocks.ListBlock):
            block = block.child_block
        else:
            block = block.child_blocks[name]

    return block.field.widget


def get_formats_lost_in_editor(widget, html):
    """
    Returns the names of the formats that the rich text would lose if it was opened
    in this editor and saved, because the field doesn't allow them.
    """
    converted_html = widget.converter.to_database_format(widget.format_value(html))
    return get_lost_formats(html, converted_html)


def edit_translation(request, translation: Translation, instance):
    if isinstance(instance, Page):
        # Page
        # Note: Edit permission is already checked by the edit page view

        page_perms = instance.permissions_for_user(request.user)

        is_page = True
        is_live = instance.live
        is_locked = instance.locked

        if instance.live_revision:
            last_published_at = instance.live_revision.created_at
            last_published_by = instance.live_revision.user
        else:
            last_published_at = instance.last_published_at
            last_published_by = None

        live_url = instance.full_url if instance.live else None

        can_publish = page_perms.can_publish()
        can_unpublish = page_perms.can_unpublish()
        can_lock = page_perms.can_lock()
        can_unlock = page_perms.can_unlock()
        can_delete = page_perms.can_delete()
    elif isinstance(instance, DraftStateMixin):
        # Draftable Snippet
        # Note: Edit permission is already checked by the edit snippet view
        page_perms = None

        is_page = False
        is_live = bool(instance.live_revision)
        is_locked = False
        last_published_at = instance.live_revision.created_at if is_live else None
        last_published_by = instance.live_revision.user if is_live else None
        live_url = None

        can_publish = (
            request.user.has_perm(get_permission_name("publish", instance.__class__))
            or request.user.is_superuser
        )

        can_unpublish = False  # Snippets can't be unpublished
        can_lock = False
        can_unlock = False
        can_delete = request.user.has_perm(
            get_permission_name("delete", instance.__class__)
        )
    else:
        # Snippet
        # Note: Edit permission is already checked by the edit snippet view
        page_perms = None

        is_page = False
        is_live = True
        is_locked = False
        last_published_at = None
        last_published_by = None
        live_url = None

        can_publish = True
        can_unpublish = False
        can_lock = False
        can_unlock = False
        can_delete = request.user.has_perm(
            get_permission_name("delete", instance.__class__)
        )

    source_instance = translation.source.get_source_instance()

    if request.method == "POST":
        if request.POST.get("action") == "publish":
            if isinstance(instance, DraftStateMixin):
                if isinstance(instance, Page):
                    if not page_perms.can_publish():
                        raise PermissionDenied

                elif (
                    not request.user.has_perm(
                        get_permission_name("publish", instance.__class__)
                    )
                    and not request.user.is_superuser
                ):
                    raise PermissionDenied

            try:
                translation.save_target(user=request.user, publish=True)

            except ValidationError:
                messages.error(
                    request,
                    _(
                        "New validation errors were found when publishing '{object}' in {locale}. Please fix them or click publish again to ignore these translations for now."
                    ).format(
                        object=str(instance),
                        locale=translation.target_locale.get_display_name(),
                    ),
                )

            else:
                # Refresh instance to title in success message is up to date
                instance.refresh_from_db()

                units = (
                    translation.source.translationunit_set.filter(active=True)
                    .annotate_translation(translation.target_locale)
                    .annotate_saved_translation(translation.target_locale)
                )

                if units.filter(saved_translation__isnull=True).exists():
                    # One or more units have an error or no translation
                    messages.warning(
                        request,
                        _(
                            "Published '{object}' in {locale} with missing translations - see below."
                        ).format(
                            object=str(instance),
                            locale=translation.target_locale.get_display_name(),
                        ),
                    )

                else:
                    messages.success(
                        request,
                        _("Published '{object}' in {locale}.").format(
                            object=str(instance),
                            locale=translation.target_locale.get_display_name(),
                        ),
                    )

                if units.filter(
                    translation__isnull=True, saved_translation__isnull=False
                ).exists():
                    messages.warning(
                        request,
                        _("Some translations need a review. You can see them below."),
                    )

        return redirect(request.path)

    units = translation.source.translationunit_set.filter(active=True).order_by("order")
    unit_translations = UnitTranslation.objects.filter(
        unit__in=units,
        locale=translation.target_locale,
    ).select_related("unit__context")

    overridable_segments = translation.source.overridablesegment_set.all().order_by(
        "order"
    )
    segment_overrides = overridable_segments.get_overrides(translation.target_locale)
    related_object_segments = (
        translation.source.relatedobjectsegment_set.all().order_by("order")
    )

    tab_helper = TabHelper(source_instance)

    breadcrumb = []
    title_segment_id = None
    if isinstance(instance, Page):
        # find the closest common ancestor of the pages that this user has direct explore permission
        # (i.e. add/edit/publish/lock) over; this will be the root of the breadcrumb
        from wagtail.permission_policies.pages import PagePermissionPolicy

        cca = PagePermissionPolicy().explorable_root_instance(request.user)
        if cca:
            breadcrumb = [
                {
                    "id": page.id,
                    "isRoot": page.is_root(),
                    "title": page.title,
                    "exploreUrl": reverse("wagtailadmin_explore_root")
                    if page.is_root()
                    else reverse("wagtailadmin_explore", args=[page.id]),
                }
                for page in instance.get_ancestors(inclusive=False).descendant_of(
                    cca, inclusive=True
                )
            ]

        # Set to the ID of a string segment that represents the title.
        # If this segment has a translation, the title will be replaced with that translation.
        with contextlib.suppress(TranslationUnit.DoesNotExist):
            title_segment_id = units.get(context__path="title").id

    machine_translator = None
    translator = get_machine_translator()
    if translator and translator.can_translate(
        translation.source.locale, translation.target_locale
    ):
        machine_translator = {
            "name": translator.display_name,
            "url": reverse("wagtail_localize:machine_translate", args=[translation.id]),
        }

    segments = []
    rich_text_media = Media()

    for unit in units:
        try:
            location_info = get_segment_location_info(
                source_instance,
                tab_helper,
                unit.context.path,
                unit.context.get_field_path(source_instance),
            )
        except FieldHasNoEditPanelError:
            continue

        rich_text = None
        if unit.rich:
            widget = get_rich_text_widget(source_instance, unit)
            rich_text_media += widget.media
            rich_text = {
                "sourceHtml": expand_db_html(unit.source_text),
                "lostFormats": get_formats_lost_in_editor(widget, unit.source_text),
                "editorOptions": json.dumps(widget.options, cls=DjangoJSONEncoder),
            }

        segments.append(
            {
                "type": "string",
                "id": unit.id,
                "contentPath": unit.context.path,
                "source": unit.source_text,
                "richText": rich_text,
                "location": location_info,
                "editUrl": reverse(
                    "wagtail_localize:edit_string_translation",
                    kwargs={
                        "translation_id": translation.id,
                        "string_segment_id": unit.id,
                    },
                ),
                "sourceChangesUrl": reverse(
                    "wagtail_localize:source_changes",
                    args=[translation.id, unit.id],
                ),
                "order": unit.order,
            }
        )

    for segment in overridable_segments:
        try:
            location_info = get_segment_location_info(
                source_instance,
                tab_helper,
                segment.context.path,
                segment.context.get_field_path(source_instance),
                widget=True,
            )
        except FieldHasNoEditPanelError:
            continue

        segments.append(
            {
                "type": "synchronised_value",
                "id": segment.id,
                "contentPath": segment.context.path,
                "location": location_info,
                "value": segment.data,
                "editUrl": reverse(
                    "wagtail_localize:edit_override",
                    kwargs={
                        "translation_id": translation.id,
                        "overridable_segment_id": segment.id,
                    },
                ),
                "order": segment.order,
            }
        )

    def get_edit_url(instance):
        if isinstance(instance, Page):
            return reverse("wagtailadmin_pages:edit", args=[instance.id])

        elif instance._meta.model in get_snippet_models():
            return reverse(
                f"wagtailsnippets_{instance._meta.app_label}_{instance._meta.model_name}:edit",
                args=[quote(instance.pk)],
            )

        elif "wagtail_localize.modeladmin" in settings.INSTALLED_APPS:
            return reverse(
                f"{instance._meta.app_label}_{instance._meta.model_name}_modeladmin_edit",
                args=[quote(instance.pk)],
            )

    def get_delete_url(instance):
        if isinstance(instance, Page):
            return reverse("wagtailadmin_pages:delete", args=[instance.id])
        elif instance._meta.model in get_snippet_models():
            return reverse(
                f"wagtailsnippets_{instance._meta.app_label}_{instance._meta.model_name}:delete",
                args=[quote(instance.pk)],
            )

        elif "wagtail_localize.modeladmin" in settings.INSTALLED_APPS:
            return reverse(
                f"{instance._meta.app_label}_{instance._meta.model_name}_modeladmin_delete",
                args=[quote(instance.pk)],
            )

    def get_submit_translation_url(instance):
        if isinstance(instance, Page):
            return reverse(
                "wagtail_localize:submit_page_translation", args=[instance.id]
            )

        elif instance._meta.model in get_snippet_models():
            return reverse(
                "wagtail_localize:submit_snippet_translation",
                args=[
                    instance._meta.app_label,
                    instance._meta.model_name,
                    quote(instance.id),
                ],
            )

        elif "wagtail_localize.modeladmin" in settings.INSTALLED_APPS:
            return reverse(
                "wagtail_localize_modeladmin:submit_translation",
                args=[
                    instance._meta.app_label,
                    instance._meta.model_name,
                    quote(instance.id),
                ],
            )

    def get_source_object_info(segment):
        instance = segment.get_source_instance()

        if isinstance(instance, Page):
            return {
                "title": str(instance),
                "isLive": instance.live,
                "liveUrl": instance.full_url,
                "editUrl": get_edit_url(instance),
                "createTranslationRequestUrl": get_submit_translation_url(instance),
            }
        else:
            return {
                "title": str(instance),
                "isLive": instance.live
                if isinstance(instance, DraftStateMixin)
                else True,
                "editUrl": get_edit_url(instance),
                "createTranslationRequestUrl": get_submit_translation_url(instance),
            }

    def get_dest_object_info(segment):
        instance = segment.object.get_instance_or_none(translation.target_locale)
        if not instance:
            return

        if isinstance(instance, Page):
            return {
                "title": str(instance),
                "isLive": instance.live,
                "liveUrl": instance.full_url,
                "editUrl": get_edit_url(instance),
            }
        else:
            return {
                "title": str(instance),
                "isLive": instance.live
                if isinstance(instance, DraftStateMixin)
                else True,
                "editUrl": get_edit_url(instance),
            }

    def get_translation_progress(segment, locale):
        try:
            translation = Translation.objects.get(
                source__object_id=segment.object_id, target_locale=locale, enabled=True
            )

        except Translation.DoesNotExist:
            return None

        total_segments, translated_segments = translation.get_progress()

        return {
            "totalSegments": total_segments,
            "translatedSegments": translated_segments,
        }

    for segment in related_object_segments:
        try:
            location_info = get_segment_location_info(
                source_instance,
                tab_helper,
                segment.context.path,
                segment.context.get_field_path(source_instance),
            )
        except FieldHasNoEditPanelError:
            continue

        segments.append(
            {
                "type": "related_object",
                "id": segment.id,
                "contentPath": segment.context.path,
                "location": location_info,
                "order": segment.order,
                "source": get_source_object_info(segment),
                "dest": get_dest_object_info(segment),
                "translationProgress": get_translation_progress(
                    segment, translation.target_locale
                ),
            }
        )

    # Order segments by how they appear in the content panels
    # segment['location']['order'] is the content panel ordering
    # segment['order'] is the model field ordering
    # User's expect segments to follow the panel ordering as that's the ordering
    # that is used in the page editor of the source page. However, segments that
    # come from the same streamfield/inline panel are given the same value for
    # panel ordering, so we need to order by model field ordering as well (all
    # segments have a unique value for model field ordering)
    segments.sort(key=lambda segment: (segment["location"]["order"], segment["order"]))

    # Display a warning to the user if the schema of the source model has been updated since the source was last updated
    if translation.source.schema_out_of_date():
        messages.warning(
            request,
            _(
                "The data model for '{model_name}' has been changed since the last translation sync. "
                "If any new fields have been added recently, these may not be visible until the next translation sync."
            ).format(model_name=capfirst(source_instance._meta.verbose_name)),
        )

    if isinstance(instance, Page):
        try:
            # Check that there is a parent page.
            add_convert_to_alias_url = (
                Page.objects.filter(
                    translation_key=instance.translation_key,
                    locale_id=TranslationSource.objects.get(
                        object_id=instance.translation_key,
                        specific_content_type=instance.content_type_id,
                        translations__target_locale=instance.locale,
                    ).locale_id,
                )
                .exclude(pk=instance.pk)
                .exists()
            )
        except (TranslationSource.DoesNotExist, IndexError):
            add_convert_to_alias_url = False
    else:
        add_convert_to_alias_url = False

    translations = instance.get_translations().select_related("locale")
    props_translations = [
        {
            "title": str(translated_instance),
            "locale": {
                "code": translated_instance.locale.language_code,
                "displayName": translated_instance.locale.get_display_name(),
            },
            "editUrl": get_edit_url(translated_instance),
        }
        for translated_instance in translations
    ]

    context = {
        "translation": translation,
        "instance": instance,
        "is_page": is_page,
        "page_perms": page_perms,
        "model_opts": instance._meta,
        "source_translation": [
            _translation
            for _translation in props_translations
            if _translation["locale"]["code"] == translation.source.locale.language_code
        ][0],
        "translations": [
            (_translation["locale"]["displayName"], _translation["editUrl"])
            for _translation in props_translations
            if _translation["locale"]["code"] != translation.source.locale.language_code
        ],
        "source_locale": translation.source.locale,
        "target_locale": translation.target_locale,
        # These props are passed directly to the TranslationEditor react component
        "props": json.dumps(
            {
                "adminBaseUrl": reverse("wagtailadmin_home"),
                "object": {
                    "title": str(instance),
                    "titleSegmentId": title_segment_id,
                    "isLive": is_live,
                    "isLocked": is_locked,
                    "lastPublishedDate": last_published_at.strftime(DATE_FORMAT)
                    if last_published_at is not None
                    else None,
                    "lastPublishedBy": UserSerializer(last_published_by).data
                    if last_published_by is not None
                    else None,
                    "liveUrl": live_url,
                },
                "breadcrumb": breadcrumb,
                "tabs": tab_helper.tabs_with_slugs,
                "sourceLocale": {
                    "code": translation.source.locale.language_code,
                    "displayName": translation.source.locale.get_display_name(),
                },
                "locale": {
                    "code": translation.target_locale.language_code,
                    "displayName": translation.target_locale.get_display_name(),
                },
                "translations": props_translations,
                "perms": {
                    "canPublish": can_publish,
                    "canUnpublish": can_unpublish,
                    "canLock": can_lock,
                    "canUnlock": can_unlock,
                    "canDelete": can_delete,
                },
                "links": {
                    "downloadPofile": reverse(
                        "wagtail_localize:download_pofile", args=[translation.id]
                    ),
                    "uploadPofile": reverse(
                        "wagtail_localize:upload_pofile", args=[translation.id]
                    ),
                    "unpublishUrl": reverse(
                        "wagtailadmin_pages:unpublish", args=[instance.id]
                    )
                    if isinstance(instance, Page)
                    else None,
                    "lockUrl": reverse("wagtailadmin_pages:lock", args=[instance.id])
                    if isinstance(instance, Page)
                    else None,
                    "unlockUrl": reverse(
                        "wagtailadmin_pages:unlock", args=[instance.id]
                    )
                    if isinstance(instance, Page)
                    else None,
                    "deleteUrl": get_delete_url(instance),
                    "stopTranslationUrl": reverse(
                        "wagtail_localize:stop_translation", args=[translation.id]
                    ),
                    "convertToAliasUrl": reverse(
                        "wagtail_localize:convert_to_alias", args=[instance.id]
                    )
                    if add_convert_to_alias_url
                    else None,
                },
                "previewModes": [
                    {
                        "mode": mode,
                        "label": label,
                        "url": reverse(
                            "wagtail_localize:preview_translation",
                            args=[translation.id],
                        )
                        if mode == instance.default_preview_mode
                        else reverse(
                            "wagtail_localize:preview_translation",
                            args=[translation.id, mode],
                        ),
                    }
                    for mode, label in (
                        instance.preview_modes if isinstance(instance, Page) else []
                    )
                ],
                "machineTranslator": machine_translator,
                "segments": segments,
                # We serialize the translation data using Django REST Framework.
                # This gives us a consistent representation with the APIs so we
                # can dynamically update translations in the view.
                "initialStringTranslations": UnitTranslationSerializer(
                    unit_translations,
                    many=True,
                    context={"source_instance": source_instance},
                ).data,
                "initialOverrides": SegmentOverrideSerializer(
                    segment_overrides,
                    many=True,
                    context={"translation_source": translation.source},
                ).data,
            },
            cls=DjangoJSONEncoder,
        ),
    }

    side_panels = []
    if is_page:
        from wagtail.admin.ui.side_panels import PageStatusSidePanel

        side_panels = [
            PageStatusSidePanel(
                instance,
                request,
                show_schedule_publishing_toggle=False,
                live_object=instance,
                scheduled_object=instance.get_scheduled_revision_as_object(),
                locale=translation.target_locale,
                translations=[
                    {
                        "locale": _translation.locale,
                        "url": reverse(
                            "wagtailadmin_pages:edit", args=[_translation.id]
                        ),
                    }
                    for _translation in translations
                    if _translation.permissions_for_user(request.user).can_edit()
                ],
            )
        ]
    elif hasattr(instance, "snippet_viewset"):
        from wagtail.admin.ui.side_panels import StatusSidePanel
        from wagtail.log_actions import registry as log_registry

        viewset = instance.snippet_viewset
        usage_url = None
        if usage_url_name := viewset.get_url_name("usage"):
            usage_url = reverse(usage_url_name, args=[instance.pk])
        side_panels = [
            StatusSidePanel(
                instance,
                request,
                locale=translation.target_locale,
                translations=[
                    {
                        "locale": _translation.locale,
                        "url": reverse(
                            viewset.get_url_name("edit"), args=[_translation.id]
                        ),
                    }
                    for _translation in translations
                ],
                usage_url=usage_url,
                last_updated_info=log_registry.get_logs_for_instance(instance).first(),
            )
        ]

    context["media"] = MediaContainer(side_panels).media
    context["rich_text_media"] = rich_text_media
    context["side_panels"] = side_panels

    template = "wagtail_localize/admin/edit_translation.html"
    return render(request, template, context)


def user_can_edit_instance(user, instance):
    if isinstance(instance, Page):
        # Page
        page_perms = instance.permissions_for_user(user)
        return page_perms.can_edit()

    else:
        # Snippet
        return user_can_edit_snippet_type(user, instance.__class__)


@method_decorator(xframe_options_sameorigin_override)
def preview_translation(request, translation_id, mode=None):
    translation = get_object_or_404(Translation, id=translation_id)

    instance = translation.get_target_instance()

    if not isinstance(instance, Page):
        raise Http404

    if not user_can_edit_instance(request.user, instance):
        raise PermissionDenied

    if mode is None:
        mode = instance.default_preview_mode

    if mode not in dict(instance.preview_modes):
        raise Http404

    translation = translation.source.get_ephemeral_translated_instance(
        translation.target_locale, fallback=True
    )

    return translation.make_preview_request(request, mode)


@require_POST
def stop_translation(request, translation_id):
    translation = get_object_or_404(Translation, id=translation_id)

    instance = translation.get_target_instance()
    if not user_can_edit_instance(request.user, instance):
        raise PermissionDenied

    translation.enabled = False
    translation.save(update_fields=["enabled"])

    next_url = get_valid_next_url_from_request(request)
    if not next_url:
        # Note: You should always provide a next URL when using this view!
        next_url = reverse("wagtailadmin_home")

    messages.success(request, _("Translation has been stopped."))

    return redirect(next_url)


@require_POST
def restart_translation(request, translation, instance):
    # This view is hooked in using the before_edit_page hook so we don't need to check for edit permission
    translation.enabled = True
    translation.save(update_fields=["enabled"])

    messages.success(request, _("Translation has been restarted."))

    if isinstance(instance, Page):
        return redirect("wagtailadmin_pages:edit", instance.id)
    elif instance._meta.model in get_snippet_models():
        return redirect(
            reverse(
                f"wagtailsnippets_{instance._meta.app_label}_{instance._meta.model_name}:edit",
                args=[quote(instance.pk)],
            )
        )
    elif "wagtail_localize.modeladmin" in settings.INSTALLED_APPS:
        return redirect(
            f"{instance._meta.app_label}_{instance._meta.model_name}_modeladmin_edit",
            instance_pk=quote(instance.pk),
        )


@api_view(["PUT", "DELETE"])
@permission_classes([IsAuthenticated])
@authentication_classes([SessionAuthentication])
def edit_string_translation(request, translation_id, string_segment_id):
    translation = get_object_or_404(Translation, id=translation_id)
    unit = get_object_or_404(
        TranslationUnit, id=string_segment_id, source=translation.source, active=True
    )

    instance = translation.get_target_instance()
    if not user_can_edit_instance(request.user, instance):
        raise PermissionDenied

    source_instance = translation.source.get_source_instance()

    if request.method == "PUT":
        value = request.POST["value"]
        if unit.rich:
            # The editor sends its own format. Convert it to HTML, without
            # anything that the field doesn't allow
            widget = get_rich_text_widget(source_instance, unit)
            value = widget.value_from_datadict({"value": value}, {}, "value")

        # The source text can change while the editor is open. Forms send line breaks
        # as "\r\n"
        source_text = request.POST.get("source", unit.source_text)
        source_text = source_text.replace("\r\n", "\n")
        if unit.rich:
            source_has_changed = not is_same_rich_text(source_text, unit.source_text)
        else:
            source_has_changed = source_text != unit.source_text.replace("\r\n", "\n")

        unit_translation, created = UnitTranslation.objects.update_or_create(
            unit=unit,
            locale_id=translation.target_locale_id,
            defaults={
                "data": value,
                "translated_from": source_text
                if source_has_changed
                else unit.source_text,
                "translation_type": UnitTranslation.TRANSLATION_TYPE_MANUAL,
                "tool_name": "",
                "last_translated_by": request.user,
                "has_error": False,
                "field_error": "",
            },
        )

        data = UnitTranslationSerializer(
            unit_translation, context={"source_instance": source_instance}
        ).data
        if source_has_changed and not data["error"]:
            data["comment"] = _(
                "Your translation was saved, but the original text has changed. "
                "Reload the page to review it."
            )

        return Response(
            data, status=status.HTTP_201_CREATED if created else status.HTTP_200_OK
        )

    elif request.method == "DELETE":
        unit_translation = UnitTranslation.objects.filter(
            unit=unit, locale_id=translation.target_locale_id
        ).first()

        if unit_translation:
            unit_translation.delete()

            return Response(
                UnitTranslationSerializer(
                    unit_translation, context={"source_instance": source_instance}
                ).data,
                status=status.HTTP_200_OK,
            )

        else:
            # Note: this is still considered a success in the frontend
            return Response(status=status.HTTP_404_NOT_FOUND)


@require_GET
def source_changes(request, translation_id, string_segment_id):
    """
    Shows what changed in a source text since it was translated.
    """
    translation = get_object_or_404(Translation, id=translation_id)
    if not user_can_edit_instance(request.user, translation.get_target_instance()):
        raise PermissionDenied

    unit_translation = get_object_or_404(
        UnitTranslation.objects.select_related("unit__context"),
        unit_id=string_segment_id,
        unit__source=translation.source,
        unit__active=True,
        locale=translation.target_locale,
    )
    if not unit_translation.has_source_changed():
        raise Http404

    unit = unit_translation.unit
    return render_modal_workflow(
        request,
        "wagtail_localize/admin/source_changes.html",
        template_vars={
            "label": get_unit_label(translation.source.get_source_instance(), unit),
            "language": translation.source.locale.get_display_name(),
            "language_code": translation.source.locale.language_code,
            "changes": compare_source_texts(
                unit_translation.translated_from, unit.source_text, rich=unit.rich
            ),
        },
    )


@api_view(["PUT", "DELETE"])
@permission_classes([IsAuthenticated])
@authentication_classes([SessionAuthentication])
def edit_override(request, translation_id, overridable_segment_id):
    translation = get_object_or_404(Translation, id=translation_id)
    overridable_segment = get_object_or_404(
        OverridableSegment, id=overridable_segment_id
    )

    if overridable_segment.context.object_id != translation.source.object_id:
        raise Http404

    instance = translation.get_target_instance()
    if not user_can_edit_instance(request.user, instance):
        raise PermissionDenied

    if request.method == "PUT":
        override, created = SegmentOverride.objects.update_or_create(
            locale_id=translation.target_locale_id,
            context_id=overridable_segment.context_id,
            defaults={
                "data_json": json.dumps(request.POST["value"]),
                "last_translated_by": request.user,
            },
        )

        return Response(
            SegmentOverrideSerializer(
                override, context={"translation_source": translation.source}
            ).data,
            status=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
        )

    elif request.method == "DELETE":
        override = SegmentOverride.objects.filter(
            locale_id=translation.target_locale_id,
            context_id=overridable_segment.context_id,
        ).first()

        if override:
            override.delete()

            return Response(
                SegmentOverrideSerializer(
                    override, context={"translation_source": translation.source}
                ).data,
                status=status.HTTP_200_OK,
            )

        else:
            # Note: this is still considered a success in the frontend
            return Response(status=status.HTTP_404_NOT_FOUND)


def download_pofile(request, translation_id):
    translation = get_object_or_404(Translation, id=translation_id)

    instance = translation.get_target_instance()
    if not user_can_edit_instance(request.user, instance):
        raise PermissionDenied

    response = HttpResponse(
        str(translation.export_po()), content_type="text/x-gettext-translation"
    )
    response["Content-Disposition"] = (
        f"attachment; filename={slugify(translation.source.object_repr)}-{translation.target_locale.language_code}.po"
    )
    return response


@require_POST
def upload_pofile(request, translation_id):
    translation = get_object_or_404(Translation, id=translation_id)

    instance = translation.get_target_instance()
    if not user_can_edit_instance(request.user, instance):
        raise PermissionDenied

    do_import = True

    # Set delete to false. This fixes some windows errors when creating tempfiles.
    # This is due to the Windows OS locking temporary files when open.
    # https://github.com/wagtail/wagtail-localize/issues/757
    with tempfile.NamedTemporaryFile(delete=False) as f:
        # Note: polib.pofile accepts either a filename or contents. We cannot pass the
        # contents directly into polib.pofile or users could upload a file containing
        # a filename and this will be read by polib!
        f.write(request.FILES["file"].read())
        f.flush()

    # Move indentation back, we should open the file outside of the with statement.
    # Delete must be set to false, otherwise the file will be deleted before we can open it.
    try:
        po = polib.pofile(f.name)

    except (OSError, UnicodeDecodeError):
        # Annoyingly, POLib uses OSError for parser exceptions...
        messages.error(request, _("Please upload a valid PO file."))
        do_import = False

    if do_import:
        translation_id = po.metadata["X-WagtailLocalize-TranslationID"]
        if translation_id != str(translation.uuid):
            messages.error(
                request,
                _(
                    "Cannot import PO file that was created for a different translation."
                ),
            )
            do_import = False

    if do_import:
        warnings = translation.import_po(po, user=request.user, tool_name="PO File")
        messages.success(request, _("Successfully imported translations from PO File."))

        source_instance = translation.source.get_source_instance()
        not_imported = [
            get_unit_label(source_instance, warning.unit)
            for warning in warnings
            if isinstance(warning, RichTextNotImported)
        ]
        if not_imported:
            messages.warning(
                request,
                _(
                    "Some paragraphs were not imported, because they have invalid HTML, "
                    "they lost a link, or the text was translated in Wagtail with other "
                    "paragraphs: {}"
                ).format(", ".join(not_imported)),
            )

    # Delete the created tempfile
    with contextlib.suppress(OSError):
        os.unlink(f.name)

    # Work out where to redirect to
    next_url = get_valid_next_url_from_request(request)
    if not next_url:
        # Note: You should always provide a next URL when using this view!
        next_url = reverse("wagtailadmin_home")

    return redirect(next_url)


def apply_machine_translation(
    translation_id, user, machine_translator, replace_outdated=False
):
    """
    Translates the texts that don't have a translation. The translations whose source
    text has changed are only replaced if replace_outdated is True.
    """
    translation = get_object_or_404(Translation, id=translation_id)

    instance = translation.get_target_instance()
    if not user_can_edit_instance(user, instance):
        raise PermissionDenied

    if not machine_translator.can_translate(
        translation.source.locale, translation.target_locale
    ):
        raise Http404

    translations_to_keep = UnitTranslation.objects.filter(
        locale=translation.target_locale
    )
    if replace_outdated:
        translations_to_keep = translations_to_keep.filter(
            translated_from=F("unit__source_text")
        )

    units = translation.source.translationunit_set.filter(active=True).exclude(
        pk__in=translations_to_keep.values("unit_id")
    )
    if not units:
        return False

    # Machine translators work with short texts, so send rich text by paragraphs
    paragraphs = {}
    texts = {}  # Used as an ordered set, to send each text only once
    for unit in units:
        if unit.rich:
            paragraphs[unit] = extract_strings(unit.source_text)
            texts.update((text, None) for text, attrs in paragraphs[unit][1])
        else:
            texts[StringValue(unit.source_text)] = None

    translations = machine_translator.translate(
        translation.source.locale, translation.target_locale, texts.keys()
    )

    # Without replace_outdated, a translation saved in the meantime is kept
    if replace_outdated:
        save_translation = UnitTranslation.objects.update_or_create
    else:
        save_translation = UnitTranslation.objects.get_or_create

    with transaction.atomic():
        for unit in units:
            if unit.rich:
                data = restore_translated_rich_text(*paragraphs[unit], translations)
            else:
                translated = translations.get(StringValue(unit.source_text))
                data = translated.data if translated else None

            if data is None:
                # Don't create a translation if the machine can't provide
                continue

            save_translation(
                unit=unit,
                locale=translation.target_locale,
                defaults={
                    "data": data,
                    "translated_from": unit.source_text,
                    "translation_type": UnitTranslation.TRANSLATION_TYPE_MACHINE,
                    "tool_name": machine_translator.display_name,
                    "last_translated_by": user,
                    "has_error": False,
                    "field_error": "",
                },
            )

    return True


@require_POST
def machine_translate(request, translation_id):
    machine_translator = get_machine_translator()
    if machine_translator is None:
        raise Http404

    if apply_machine_translation(
        translation_id,
        request.user,
        machine_translator,
        replace_outdated="replace_outdated" in request.POST,
    ):
        messages.success(
            request,
            _("Successfully translated with {}.").format(
                machine_translator.display_name
            ),
        )

    else:
        messages.warning(request, _("There isn't anything left to translate."))

    # Work out where to redirect to
    next_url = get_valid_next_url_from_request(request)
    if not next_url:
        # Note: You should always provide a next URL when using this view!
        next_url = reverse("wagtailadmin_home")

    return redirect(next_url)


def edit_translatable_alias_page(request, page):
    return render(
        request,
        "wagtail_localize/admin/edit_translatable_alias.html",
        {
            "page": page,
            "page_for_status": page,
            "content_type": page.cached_content_type,
            "next": get_valid_next_url_from_request(request),
            "locale": page.locale,
            "translations": [
                {
                    "locale": translation.locale,
                    "url": reverse("wagtailadmin_pages:edit", args=[translation.id]),
                }
                for translation in page.get_translations()
                .only("id", "locale")
                .select_related("locale")
            ],
        },
    )
