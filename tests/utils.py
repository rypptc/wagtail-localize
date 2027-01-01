from django.conf import settings
from django.contrib import messages
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.urls import reverse
from wagtail import VERSION as WAGTAIL_VERSION


if settings.USE_CUSTOM_PAGE_MODEL:
    from tests.testapp.testpages_custombasepage.models import (
        TestPage,
    )
else:
    from tests.testapp.testpages_default.models import (
        TestPage,
    )


def assert_permission_denied(self, response):
    # Checks for Wagtail's permission denied response
    self.assertRedirects(response, reverse("wagtailadmin_home"))

    raised_messages = [
        (message.level_tag, message.message)
        for message in messages.get_messages(response.wsgi_request)
    ]
    self.assertIn(
        ("error", "Sorry, you do not have permission to access this area.\n\n\n\n\n"),
        raised_messages,
    )


def get_page_ptr_accessor_name():
    """When a custom page model is in use, the page_ptr accessor might be
    different than the default 'page_ptr'."""
    if WAGTAIL_VERSION >= (8, 0):
        import swapper

        page_model_name = swapper.get_model_name("wagtailcore", "Page")
        parent_rel_name = f"{page_model_name.lower()}_ptr".split(".")[-1]
        return parent_rel_name
    return "page_ptr"


def make_test_page(parent, cls=None, **kwargs):
    cls = cls or TestPage
    kwargs.setdefault("title", "Test page")
    return parent.add_child(instance=cls(**kwargs))


def make_user_translate_but_not_edit():
    """
    Removes user permissions so they can still access admin and submit translations
    but can't edit pages or snippets.
    """
    user = get_user_model().objects.get()
    user.is_superuser = False
    user.user_permissions.add(
        Permission.objects.get(codename="access_admin"),
        Permission.objects.get(codename="submit_translation"),
    )
    user.save()


def get_unit(text, context, source=None):
    """
    The active translation unit with this source text in this field.
    ``context`` is a TranslationContext or a content path.
    """
    from wagtail_localize.models import (
        TranslationContext,
        TranslationUnit,
    )

    units = TranslationUnit.objects.filter(active=True)
    if isinstance(context, TranslationContext):
        units = units.filter(context=context)
    else:
        units = units.filter(context__path=context)
    if source is not None:
        units = units.filter(source=source)
    units = [unit for unit in units if unit.source_text == text]
    if len(units) != 1:
        raise ValueError(f"{len(units)} units with {text!r} in {context}")
    return units[0]


def create_translation(translation_of, context, locale, data, **fields):
    """
    Saves the translation of the unit with the source text ``translation_of``
    in ``context`` (see ``get_unit``), made from its current text unless
    ``translated_from`` is given.
    """
    from wagtail_localize.models import (
        UnitTranslation,
    )

    unit = get_unit(translation_of, context, source=fields.pop("source", None))
    fields.setdefault("translated_from", unit.source_text)
    return UnitTranslation.objects.create(
        unit=unit, locale_id=getattr(locale, "pk", locale), data=data, **fields
    )


def create_removed_unit(source, path, text):
    """
    A unit of ``source`` at a place that no longer exists in it: its
    translations are kept for reference, as obsolete PO entries.
    """
    from wagtail_localize.models import TranslationContext, TranslationUnit

    context, _created = TranslationContext.objects.get_or_create(
        object_id=source.object_id, path=path
    )
    return TranslationUnit.objects.create(
        source=source,
        context=context,
        order=0,
        location=path,
        location_id=TranslationUnit.get_location_id(path),
        source_text=text,
        active=False,
    )
