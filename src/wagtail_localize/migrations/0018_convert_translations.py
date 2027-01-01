import json
import uuid

from collections import Counter, defaultdict

from django.db import migrations

from wagtail_localize.strings import (
    UNTRANSLATED,
    StringValue,
    extract_ids,
    restore_strings,
)


# The same as TranslationUnit.LOCATION_UUID_NAMESPACE
LOCATION_UUID_NAMESPACE = uuid.UUID("5b1c2a3e-8d0f-4f6b-9a47-2e6f1d3c7b90")


def convert_translations(apps, schema_editor):
    """
    Moves the translations from StringTranslation to UnitTranslation.

    A rich text field or block was a template and the texts of its paragraphs, each
    with its own translation. Now it's a single unit, so its paragraphs are put together.
    """
    TranslationSource = apps.get_model("wagtail_localize", "TranslationSource")
    TranslationUnit = apps.get_model("wagtail_localize", "TranslationUnit")

    for source in TranslationSource.objects.exclude(
        id__in=TranslationUnit.objects.values("source_id")
    ).iterator():
        convert_source(apps, source)


def convert_source(apps, source):
    StringSegment = apps.get_model("wagtail_localize", "StringSegment")
    StringTranslation = apps.get_model("wagtail_localize", "StringTranslation")
    TemplateSegment = apps.get_model("wagtail_localize", "TemplateSegment")
    TranslationUnit = apps.get_model("wagtail_localize", "TranslationUnit")

    segments = list(
        StringSegment.objects.filter(source=source)
        .select_related("string", "context")
        .order_by("order", "id")
    )
    template_segments = list(
        TemplateSegment.objects.filter(source=source)
        .select_related("template", "context")
        .order_by("order", "id")
    )

    # A text has the same translation everywhere it's used in the same field or block
    translations = defaultdict(dict)
    for translation in StringTranslation.objects.filter(
        context__object_id=source.object_id
    ):
        key = (translation.translation_of_id, translation.context_id)
        translations[key][translation.locale_id] = translation

    # The links of the rich texts, that could be changed in each language
    links = get_links(apps, source, template_segments)

    path_counts = Counter()

    def create_unit(segment, source_text, rich):
        path = segment.context.path
        location = path
        if path_counts[path]:
            location += f"#~{path_counts[path]}"
        path_counts[path] += 1

        return TranslationUnit.objects.create(
            source=source,
            context=segment.context,
            order=segment.order,
            location=location,
            location_id=uuid.uuid5(LOCATION_UUID_NAMESPACE, location),
            source_text=source_text,
            rich=rich,
        )

    rich_text_segment_ids = set()
    for template_segment in template_segments:
        # The paragraphs of a rich text come right after its template
        first = template_segment.order
        last = first + template_segment.template.string_count
        paragraphs = [
            segment
            for segment in segments
            if segment.context_id == template_segment.context_id
            and first < segment.order <= last
        ]
        rich_text_segment_ids.update(segment.id for segment in paragraphs)

        if len(paragraphs) != template_segment.template.string_count:
            print(
                f"\n  Couldn't convert {template_segment.context.path} of the "
                f"translation source {source.id}: it has missing paragraphs"
            )
            continue

        template = template_segment.template.template
        unit = create_unit(
            template_segment,
            restore_strings(
                template,
                [
                    (StringValue(paragraph.string.data), get_attrs(paragraph))
                    for paragraph in paragraphs
                ],
            ),
            rich=True,
        )
        convert_rich_text_translations(
            apps,
            unit,
            template,
            paragraphs,
            translations,
            links[template_segment.context_id],
        )

    for segment in segments:
        if segment.id in rich_text_segment_ids:
            continue

        unit = create_unit(segment, segment.string.data, rich=False)
        for translation in translations[
            (segment.string_id, segment.context_id)
        ].values():
            create_translation(
                apps,
                unit,
                translation.locale_id,
                [translation],
                data=translation.data,
                translated_from=unit.source_text,
                has_error=translation.has_error,
                field_error=translation.field_error,
            )


def get_attrs(segment):
    return json.loads(segment.attrs or "{}") or {}


def get_links(apps, source, template_segments):
    """
    Returns the links that were changed in each language, for the context of each rich
    text. They are now part of its translation, so the segments that were used to change
    them are deleted.
    """
    OverridableSegment = apps.get_model("wagtail_localize", "OverridableSegment")
    SegmentOverride = apps.get_model("wagtail_localize", "SegmentOverride")

    links = defaultdict(lambda: defaultdict(dict))
    context_ids = {
        segment.context.path: segment.context_id for segment in template_segments
    }
    for segment in OverridableSegment.objects.filter(source=source).select_related(
        "context"
    ):
        # For example: body.<block id>.'https://example.com'
        path, separator, href = segment.context.path.partition(".'")
        if not separator or path not in context_ids:
            continue

        for override in SegmentOverride.objects.filter(
            context=segment.context, has_error=False
        ):
            links[context_ids[path]][override.locale_id][
                json.loads(segment.data_json)
            ] = override
        segment.delete()

    return links


def convert_rich_text_translations(
    apps, unit, template, paragraphs, translations, links
):
    translated_paragraphs = [
        translations[(paragraph.string_id, paragraph.context_id)]
        for paragraph in paragraphs
    ]
    locale_ids = set(links).union(*translated_paragraphs)

    for locale_id in locale_ids:
        strings = []
        source_strings = []
        used = []

        for paragraph, translated in zip(
            paragraphs, translated_paragraphs, strict=True
        ):
            attrs = get_attrs(paragraph)
            translation = translated.get(locale_id)
            if (
                translation
                and translation.data
                and not translation.has_error
                and extract_ids(translation.data) <= attrs.keys()
            ):
                text = translation.data
                source_text = paragraph.string.data
                used.append(translation)
            else:
                # The translated page shows the original text
                text = paragraph.string.data
                source_text = UNTRANSLATED

            source_strings.append((StringValue(source_text), get_attrs(paragraph)))

            for tag_attrs in attrs.values():
                override = links[locale_id].get(tag_attrs.get("href"))
                if override and json.loads(override.data_json):
                    tag_attrs["href"] = json.loads(override.data_json)
                    used.append(override)

            strings.append((StringValue(text), attrs))

        if used:
            create_translation(
                apps,
                unit,
                locale_id,
                used,
                data=restore_strings(template, strings),
                # If some paragraphs aren't translated, it has to be reviewed
                translated_from=restore_strings(template, source_strings),
            )


def create_translation(apps, unit, locale_id, used, **fields):
    """
    Creates the translation of a unit from the translations that it's made of.
    """
    UnitTranslation = apps.get_model("wagtail_localize", "UnitTranslation")

    latest = max(used, key=lambda item: item.updated_at)
    is_machine = all(
        getattr(item, "translation_type", "manual") == "machine" for item in used
    )
    translation = UnitTranslation.objects.create(
        unit=unit,
        locale_id=locale_id,
        translation_type="machine" if is_machine else "manual",
        tool_name=getattr(latest, "tool_name", ""),
        last_translated_by_id=latest.last_translated_by_id,
        **fields,
    )
    # Keep the dates, that are set automatically when it's created
    UnitTranslation.objects.filter(pk=translation.pk).update(
        created_at=min(item.created_at for item in used), updated_at=latest.updated_at
    )


class Migration(migrations.Migration):
    dependencies = [
        ("wagtail_localize", "0017_unit_models"),
    ]

    operations = [
        migrations.RunPython(convert_translations, migrations.RunPython.noop),
    ]
