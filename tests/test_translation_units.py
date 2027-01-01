import json
import uuid

from unittest.mock import patch

from django.test import TestCase
from wagtail import VERSION as WAGTAIL_VERSION
from wagtail.models import Locale

from tests.testapp.models import CustomStructBlock
from tests.utils import create_translation, make_test_page
from wagtail_localize.models import (
    Translation,
    TranslationSource,
    TranslationUnit,
    UnitTranslation,
)
from wagtail_localize.segments import StringSegmentValue


if WAGTAIL_VERSION >= (8, 0):
    import swapper

    Page = swapper.load_model("wagtailcore", "Page")
else:
    from wagtail.models import Page


BLOCK_ID = uuid.UUID("53b474c5-2718-4f91-b0a1-c71344759cfa")


def get_repeated_segments(self, value):
    """Gives both texts of a CustomStructBlock the same path."""
    return [
        StringSegmentValue("field_a", value["field_a"]),
        StringSegmentValue("field_a", value["field_b"]),
    ]


class TestTranslationUnits(TestCase):
    def setUp(self):
        self.fr_locale = Locale.objects.create(language_code="fr")
        self.page = make_test_page(
            Page.objects.get(depth=1),
            slug="wild-yeast",
            test_charfield="Tracking Wild Yeast",
            test_richtextfield="<p>Yeasts are eukaryotic</p><p>Most are 3–4 µm</p>",
        )
        self.sync()
        self.translation = Translation.objects.create(
            source=self.source, target_locale=self.fr_locale
        )

    def sync(self):
        self.source, created = TranslationSource.update_or_create_from_instance(
            self.page
        )

    def get_unit(self, location):
        return self.source.translationunit_set.get(location=location)

    def is_up_to_date(self, location):
        units = TranslationUnit.objects.filter(pk=self.get_unit(location).pk)
        unit = units.annotate_translation(self.fr_locale).get()
        return unit.translation is not None

    def test_rich_text_is_one_unit(self):
        unit = self.source.translationunit_set.get(rich=True)

        self.assertEqual(unit.location, "test_richtextfield")
        self.assertEqual(unit.source_text, self.page.test_richtextfield)

    def test_a_changed_text_keeps_its_unit_and_translation(self):
        unit = self.get_unit("test_charfield")
        translation = create_translation(
            "Tracking Wild Yeast", "test_charfield", self.fr_locale, "Levures sauvages"
        )
        self.assertTrue(self.is_up_to_date("test_charfield"))

        self.page.test_charfield = "Tracking Wild Yeast at Home"
        self.sync()

        changed_unit = self.get_unit("test_charfield")
        self.assertEqual(changed_unit.pk, unit.pk)
        self.assertEqual(changed_unit.source_text, "Tracking Wild Yeast at Home")
        self.assertEqual(changed_unit.translations.get(), translation)
        self.assertFalse(self.is_up_to_date("test_charfield"))

    def test_publishing_keeps_a_translation_to_review(self):
        create_translation(
            "Tracking Wild Yeast", "test_charfield", self.fr_locale, "Levures sauvages"
        )

        self.page.test_charfield = "Tracking Wild Yeast at Home"
        self.sync()
        self.translation.save_target()

        fr_page = self.page.get_translation(self.fr_locale)
        self.assertEqual(fr_page.test_charfield, "Levures sauvages")

        # It still counts as not translated
        total, translated = self.translation.get_progress()
        self.assertEqual(translated, 0)

    def test_a_removed_text_keeps_its_unit_and_translation(self):
        create_translation(
            "Tracking Wild Yeast", "test_charfield", self.fr_locale, "Levures sauvages"
        )

        self.page.test_charfield = ""
        self.sync()
        self.assertFalse(self.get_unit("test_charfield").active)

        # If the text comes back, so does its translation
        self.page.test_charfield = "Tracking Wild Yeast"
        self.sync()
        self.assertTrue(self.get_unit("test_charfield").active)
        self.assertTrue(self.is_up_to_date("test_charfield"))

    def test_saving_rich_text_without_changes_keeps_its_translation_up_to_date(self):
        create_translation(
            self.page.test_richtextfield,
            "test_richtextfield",
            self.fr_locale,
            "<p>Les levures</p>",
        )

        # The editor adds a key to each block
        self.page.test_richtextfield = (
            '<p data-block-key="p1szz">Yeasts are eukaryotic</p>'
            '<p data-block-key="0hi9b">Most are 3–4 µm</p>'
        )
        self.sync()
        self.assertTrue(self.is_up_to_date("test_richtextfield"))

        self.page.test_richtextfield = self.page.test_richtextfield.replace(
            "3–4", "5–6"
        )
        self.sync()
        self.assertFalse(self.is_up_to_date("test_richtextfield"))

    def test_invalid_html_is_only_an_error_in_plain_text(self):
        plain = create_translation(
            "Tracking Wild Yeast", "test_charfield", self.fr_locale, "<p>Levures</p>"
        )
        rich = create_translation(
            self.page.test_richtextfield,
            "test_richtextfield",
            self.fr_locale,
            "<p>Les levures</p>",
        )

        self.assertTrue(plain.has_error)
        self.assertFalse(rich.has_error)
        self.assertFalse(self.is_up_to_date("test_charfield"))

    def test_importing_a_po_file_with_delete_keeps_rich_text_translations(self):
        rich = create_translation(
            self.page.test_richtextfield,
            "test_richtextfield",
            self.fr_locale,
            "<p>Les levures</p>",
        )

        self.translation.import_po(self.translation.export_po(), delete=True)

        self.assertEqual(UnitTranslation.objects.get(), rich)

    def test_texts_with_the_same_path_have_their_own_unit(self):
        # Only a custom block can give two texts the same path
        field = self.page._meta.get_field("test_streamfield")
        self.page.test_streamfield = field.to_python(
            json.dumps(
                [
                    {
                        "id": str(BLOCK_ID),
                        "type": "test_customstructblock",
                        "value": {"field_a": "Flour", "field_b": "Water"},
                    }
                ]
            )
        )

        with patch.object(
            CustomStructBlock, "get_translatable_segments", get_repeated_segments
        ):
            self.sync()
            units = self.source.translationunit_set.filter(
                location__startswith="test_streamfield", active=True
            ).order_by("order")
            expected = [
                (f"test_streamfield.{BLOCK_ID}.field_a", "Flour"),
                (f"test_streamfield.{BLOCK_ID}.field_a#~1", "Water"),
            ]
            self.assertEqual(
                list(units.values_list("location", "source_text")), expected
            )

            # They keep their units the next time
            ids = list(units.values_list("pk", flat=True))
            self.sync()
            self.assertEqual(list(units.values_list("pk", flat=True)), ids)
