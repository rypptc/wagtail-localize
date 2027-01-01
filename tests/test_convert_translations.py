import importlib
import json

from datetime import UTC, datetime
from unittest.mock import patch

from django.db import connection
from django.db.migrations.loader import MigrationLoader
from django.test import TestCase
from wagtail import VERSION as WAGTAIL_VERSION
from wagtail.models import Locale

from tests.utils import make_test_page
from wagtail_localize.models import (
    Translation,
    TranslationContext,
    TranslationSource,
    TranslationUnit,
    UnitTranslation,
)
from wagtail_localize.strings import extract_strings


if WAGTAIL_VERSION >= (8, 0):
    import swapper

    Page = swapper.load_model("wagtailcore", "Page")
else:
    from wagtail.models import Page


convert_translations = importlib.import_module(
    "wagtail_localize.migrations.0018_convert_translations"
).convert_translations
check_everything_was_converted = importlib.import_module(
    "wagtail_localize.migrations.0019_delete_string_models"
).check_everything_was_converted

# In the order that they can be created
OLD_MODELS = [
    "Template",
    "String",
    "TemplateSegment",
    "StringSegment",
    "StringTranslation",
]

CREATED_AT = datetime(2026, 1, 10, tzinfo=UTC)
UPDATED_AT = datetime(2026, 3, 20, tzinfo=UTC)


class TestConvertTranslations(TestCase):
    RICH_TEXT = (
        '<p data-block-key="a1b2c">Yeasts are <b>eukaryotic</b></p>'
        '<p data-block-key="d3e4f">See <a href="https://a.org">the study</a></p>'
    )

    @classmethod
    def setUpClass(cls):
        # The tables that were deleted after converting the translations
        cls.apps = (
            MigrationLoader(connection)
            .project_state([("wagtail_localize", "0018_convert_translations")])
            .apps
        )
        with connection.schema_editor() as schema_editor:
            for name in OLD_MODELS:
                schema_editor.create_model(cls.apps.get_model("wagtail_localize", name))
        super().setUpClass()

    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        with connection.schema_editor() as schema_editor:
            for name in reversed(OLD_MODELS):
                schema_editor.delete_model(cls.apps.get_model("wagtail_localize", name))

    def setUp(self):
        self.fr_locale = Locale.objects.create(language_code="fr")
        self.page = make_test_page(
            Page.objects.get(depth=1),
            slug="wild-yeast",
            test_charfield="Tracking Wild Yeast",
            test_richtextfield=self.RICH_TEXT,
        )
        self.source, created = TranslationSource.get_or_create_from_instance(self.page)
        self.translation = Translation.objects.create(
            source=self.source, target_locale=self.fr_locale
        )
        TranslationUnit.objects.all().delete()

        # Store the page like it was before the units
        self.add_text("test_charfield", "Tracking Wild Yeast", order=1)

        template, strings = extract_strings(self.RICH_TEXT)
        self.create(
            "TemplateSegment",
            template=self.create(
                "Template",
                uuid="4599eabc-3f8e-41a9-be61-95417d26a8cd",
                template=template,
                template_format="html",
                string_count=len(strings),
            ),
            context_id=self.get_context("test_richtextfield").pk,
            source_id=self.source.pk,
            order=2,
        )
        for order, (string, attrs) in enumerate(strings, start=3):
            self.add_text("test_richtextfield", string.data, order, attrs)

        self.link_context = self.get_context("test_richtextfield.'https://a.org'")
        self.create(
            "OverridableSegment",
            source_id=self.source.pk,
            context_id=self.link_context.pk,
            order=5,
            data_json=json.dumps("https://a.org"),
        )

    def create(self, model, **fields):
        return self.apps.get_model("wagtail_localize", model).objects.create(**fields)

    def get_context(self, path):
        return TranslationContext.objects.get_or_create(
            object_id=self.source.object_id, path=path
        )[0]

    def add_text(self, path, text, order, attrs=None):
        string = self.create(
            "String",
            locale_id=self.source.locale_id,
            data=text,
            data_hash=f"00000000-0000-0000-0000-{order:012}",
        )
        self.create(
            "StringSegment",
            string=string,
            attrs=json.dumps(attrs or {}),
            context_id=self.get_context(path).pk,
            source_id=self.source.pk,
            order=order,
        )

    def translate(self, path, text, data, **fields):
        StringTranslation = self.apps.get_model("wagtail_localize", "StringTranslation")
        translation = self.create(
            "StringTranslation",
            translation_of=self.apps.get_model(
                "wagtail_localize", "String"
            ).objects.get(data=text),
            locale_id=self.fr_locale.pk,
            context_id=self.get_context(path).pk,
            data=data,
            translation_type="manual",
            **fields,
        )
        StringTranslation.objects.filter(pk=translation.pk).update(
            created_at=CREATED_AT, updated_at=UPDATED_AT
        )

    def translate_rich_text(self):
        self.translate(
            "test_richtextfield",
            "Yeasts are <b>eukaryotic</b>",
            "Les levures sont <b>eucaryotes</b>",
        )
        self.translate(
            "test_richtextfield",
            'See <a id="a1">the study</a>',
            '<a id="a1">L\'étude</a>',
        )

    def change_link(self, href):
        self.create(
            "SegmentOverride",
            locale_id=self.fr_locale.pk,
            context_id=self.link_context.pk,
            data_json=json.dumps(href),
        )

    def convert(self):
        convert_translations(self.apps, None)

    def get_translation(self, location):
        return UnitTranslation.objects.get(unit__location=location)

    def test_plain_text(self):
        self.translate(
            "test_charfield",
            "Tracking Wild Yeast",
            "Sur la piste des levures",
            tool_name="PO File",
            has_error=True,
            field_error="Too long",
        )
        self.convert()

        translation = self.get_translation("test_charfield")
        self.assertEqual(translation.data, "Sur la piste des levures")
        self.assertEqual(translation.translated_from, "Tracking Wild Yeast")
        self.assertEqual(translation.translation_type, "manual")
        self.assertEqual(translation.tool_name, "PO File")
        self.assertEqual(translation.field_error, "Too long")
        self.assertTrue(translation.has_error)
        self.assertEqual(translation.created_at, CREATED_AT)
        self.assertEqual(translation.updated_at, UPDATED_AT)

    def test_rich_text_is_put_together(self):
        self.translate_rich_text()
        self.convert()

        translation = self.get_translation("test_richtextfield")
        self.assertEqual(translation.unit.source_text, self.RICH_TEXT)
        self.assertEqual(
            translation.data,
            '<p data-block-key="a1b2c">Les levures sont <b>eucaryotes</b></p>'
            '<p data-block-key="d3e4f"><a href="https://a.org">L\'étude</a></p>',
        )
        self.assertEqual(translation.translated_from, self.RICH_TEXT)
        self.assertEqual(translation.updated_at, UPDATED_AT)

    def test_rich_text_with_untranslated_paragraphs_has_to_be_reviewed(self):
        self.translate(
            "test_richtextfield",
            "Yeasts are <b>eukaryotic</b>",
            "Les levures sont <b>eucaryotes</b>",
        )
        self.convert()

        # It keeps what the translated page shows
        translation = self.get_translation("test_richtextfield")
        self.assertIn("Les levures sont", translation.data)
        self.assertIn('See <a href="https://a.org">the study</a>', translation.data)
        self.assertNotEqual(translation.translated_from, translation.unit.source_text)
        self.assertIn("Some paragraphs are not translated", translation.get_comment())

        # A PO file only has the paragraphs that are translated
        self.assertEqual(
            [
                entry.msgstr
                for entry in self.translation.export_po()
                if entry.msgctxt == "test_richtextfield"
            ],
            ["Les levures sont <b>eucaryotes</b>", ""],
        )

    def test_links_changed_in_a_language(self):
        self.translate_rich_text()
        self.change_link("https://a.org/fr")
        self.convert()

        translation = self.get_translation("test_richtextfield")
        self.assertIn('<a href="https://a.org/fr">L\'étude</a>', translation.data)
        self.assertIn('<a href="https://a.org">', translation.unit.source_text)
        self.assertEqual(translation.translated_from, self.RICH_TEXT)

        # The page can be published
        self.translation.save_target()
        fr_page = self.page.get_translation(self.fr_locale)
        self.assertEqual(fr_page.test_richtextfield, translation.data)

    def test_texts_without_translation(self):
        self.convert()

        self.assertEqual(
            list(
                TranslationUnit.objects.order_by("order").values_list(
                    "location", "rich"
                )
            ),
            [("test_charfield", False), ("test_richtextfield", True)],
        )
        self.assertFalse(UnitTranslation.objects.exists())

    def test_syncing_keeps_the_translations_up_to_date(self):
        self.translate_rich_text()
        self.translate("test_charfield", "Tracking Wild Yeast", "Levures sauvages")
        self.convert()
        ids = set(TranslationUnit.objects.values_list("pk", flat=True))

        self.source.refresh_segments()

        self.assertEqual(set(TranslationUnit.objects.values_list("pk", flat=True)), ids)
        self.assertEqual(self.translation.get_progress(), (2, 2))

    def test_sources_that_already_have_units_are_skipped(self):
        self.translate_rich_text()
        self.convert()
        UnitTranslation.objects.update(data="<p>Nouvelle traduction</p>")

        self.convert()

        self.assertEqual(
            self.get_translation("test_richtextfield").data,
            "<p>Nouvelle traduction</p>",
        )

    def test_the_old_tables_are_only_deleted_if_everything_was_converted(self):
        self.convert()
        check_everything_was_converted(self.apps, None)

        # For example, a rich text with missing paragraphs
        TranslationUnit.objects.filter(rich=True).delete()
        with self.assertRaisesMessage(
            RuntimeError, "test_richtextfield of 'Test page' (translation source"
        ):
            check_everything_was_converted(self.apps, None)

    def test_rich_text_with_missing_paragraphs_is_not_converted(self):
        self.apps.get_model("wagtail_localize", "StringSegment").objects.filter(
            string__data="Yeasts are <b>eukaryotic</b>"
        ).delete()

        with patch("builtins.print") as mock_print:
            self.convert()

        self.assertIn("missing paragraphs", mock_print.call_args.args[0])
        with self.assertRaises(RuntimeError):
            check_everything_was_converted(self.apps, None)
