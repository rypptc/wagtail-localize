import json
import uuid

from unittest.mock import patch

import polib

from django.test import TestCase
from wagtail import VERSION as WAGTAIL_VERSION
from wagtail.models import Locale

from tests.testapp.models import CustomStructBlock
from tests.utils import create_translation, make_test_page
from wagtail_localize.models import (
    RichTextNotImported,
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


class TranslationUnitsTestCase(TestCase):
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


class TestTranslationUnits(TranslationUnitsTestCase):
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


class TestRichTextInPOFiles(TranslationUnitsTestCase):
    SOURCE = (
        '<p>Read <a href="https://a.org">this</a> and <a href="https://b.org">that</a>.</p>'
        "<h3>Contrast with Molds</h3><p>Most are 3–4 µm<br/></p>"
    )
    TRANSLATION = (
        '<p>Lisez <a href="https://b.org">cela</a> et <a href="https://a.org">ceci</a>.</p>'
        "<h3>Contraste avec les moisissures</h3><p>La plupart font 3–4 µm </p>"
    )
    LINKS = 'Read <a id="a1">this</a> and <a id="a2">that</a>.'
    TRANSLATED_LINKS = 'Lisez <a id="a2">cela</a> et <a id="a1">ceci</a>.'

    def setUp(self):
        super().setUp()
        self.change_source(self.SOURCE)

    def change_source(self, html):
        self.page.test_richtextfield = html
        self.sync()

    def translate(self, data=TRANSLATION):
        return create_translation(
            self.page.test_richtextfield, "test_richtextfield", self.fr_locale, data
        )

    def export(self):
        """Exports a PO file and reads it back, like a translator would."""
        return polib.pofile(str(self.translation.export_po()))

    def get_texts(self, po):
        return {
            entry.msgid: entry.msgstr
            for entry in po
            if entry.msgctxt == "test_richtextfield"
        }

    def get_fuzzy_texts(self, po):
        """The texts to review, with their earlier source text."""
        return {entry.msgid: entry.previous_msgid for entry in po if entry.fuzzy}

    def fill(self, po, texts):
        for entry in po:
            if entry.msgid in texts:
                entry.msgstr = texts[entry.msgid]
                if entry.fuzzy:
                    entry.flags.remove("fuzzy")

    def test_export_by_paragraphs(self):
        untranslated = {
            self.LINKS: "",
            "Contrast with Molds": "",
            "Most are 3–4 µm": "",
        }
        self.assertEqual(self.get_texts(self.source.export_po()), untranslated)
        self.assertEqual(self.get_texts(self.export()), untranslated)

        # Each link keeps the id that it has in the source, whatever its order
        self.translate()
        self.assertEqual(
            self.get_texts(self.export()),
            {
                self.LINKS: self.TRANSLATED_LINKS,
                "Contrast with Molds": "Contraste avec les moisissures",
                "Most are 3–4 µm": "La plupart font 3–4 µm",
            },
        )

    def test_import_puts_the_paragraphs_together(self):
        po = self.export()
        self.fill(
            po,
            {
                self.LINKS: self.TRANSLATED_LINKS,
                "Contrast with Molds": "Contraste avec les moisissures",
                "Most are 3–4 µm": "La plupart font 3–4 µm",
            },
        )

        self.assertEqual(self.translation.import_po(po), [])

        translation = UnitTranslation.objects.get()
        self.assertEqual(
            translation.data, self.TRANSLATION.replace("3–4 µm </p>", "3–4 µm<br/></p>")
        )
        self.assertTrue(self.is_up_to_date("test_richtextfield"))

    def test_import_of_an_unchanged_file_changes_nothing(self):
        translation = self.translate()

        self.assertEqual(self.translation.import_po(self.export()), [])

        updated_at = translation.updated_at
        translation.refresh_from_db()
        self.assertEqual(translation.updated_at, updated_at)
        self.assertEqual(translation.data, self.TRANSLATION)

    def test_import_changes_one_paragraph(self):
        self.translate()
        po = polib.POFile()
        po.append(
            polib.POEntry(
                msgctxt="test_richtextfield",
                msgid="Contrast with Molds",
                msgstr="Différences avec les moisissures",
            )
        )

        self.assertEqual(self.translation.import_po(po), [])

        data = UnitTranslation.objects.get().data
        self.assertIn("<h3>Différences avec les moisissures</h3>", data)
        self.assertIn("La plupart font 3–4 µm", data)

    def test_wrong_paragraphs_are_not_imported(self):
        for source, wrong in [
            (self.LINKS, 'Lisez <a id="a1">ceci</a>.'),
            ("Contrast with Molds", "<script>alert(1)</script>"),
            ("Contrast with Molds", '<b onclick="alert(1)">Contraste</b>'),
        ]:
            with self.subTest(wrong=wrong):
                UnitTranslation.objects.all().delete()
                po = self.export()
                self.fill(po, {"Most are 3–4 µm": "La plupart font 3–4 µm"})
                self.fill(po, {source: wrong})

                self.assertEqual(
                    self.translation.import_po(po),
                    [RichTextNotImported(self.get_unit("test_richtextfield"))],
                )
                # The other paragraph is saved
                self.assertEqual(
                    [text for text in self.get_texts(self.export()).values() if text],
                    ["La plupart font 3–4 µm"],
                )
                self.assertNotIn("alert", UnitTranslation.objects.get().data)

    def test_translating_a_file_little_by_little(self):
        # Pontoon uploads the file while it's being translated, and gets it back
        po = self.export()
        self.fill(po, {"Contrast with Molds": "Contraste avec les moisissures"})
        self.assertEqual(self.translation.import_po(po), [])

        po = self.export()
        texts = {
            self.LINKS: "",
            "Contrast with Molds": "Contraste avec les moisissures",
            "Most are 3–4 µm": "",
        }
        self.assertEqual(self.get_texts(po), texts)
        self.assertEqual(self.get_fuzzy_texts(po), {})

        # The others have the original text, and it has to be reviewed
        translation = UnitTranslation.objects.get()
        self.assertIn('Read <a href="https://a.org">this</a>', translation.data)
        self.assertIn("Some paragraphs are not translated", translation.get_comment())
        self.assertFalse(self.is_up_to_date("test_richtextfield"))

        # Nothing changes if it's uploaded again
        self.assertEqual(self.translation.import_po(po), [])
        updated_at = translation.updated_at
        translation.refresh_from_db()
        self.assertEqual(translation.updated_at, updated_at)

        self.fill(
            po,
            {
                self.LINKS: self.TRANSLATED_LINKS,
                "Most are 3–4 µm": "La plupart font 3–4 µm",
            },
        )
        self.assertEqual(self.translation.import_po(po), [])
        self.assertTrue(self.is_up_to_date("test_richtextfield"))

    def test_the_source_changes_while_a_file_is_being_translated(self):
        po = self.export()
        self.fill(po, {"Contrast with Molds": "Contraste avec les moisissures"})
        self.translation.import_po(po)

        self.change_source(self.SOURCE.replace("3–4", "5–6"))

        po = self.export()
        self.assertEqual(
            self.get_texts(po),
            {
                self.LINKS: "",
                "Contrast with Molds": "Contraste avec les moisissures",
                "Most are 5–6 µm": "",
            },
        )
        self.assertEqual(self.get_fuzzy_texts(po), {})

    def test_translating_one_of_the_paragraphs_that_changed(self):
        self.translate()
        self.change_source(
            self.SOURCE.replace("3–4", "5–6").replace("with Molds", "with Mushrooms")
        )
        po = self.export()
        self.fill(po, {"Contrast with Mushrooms": "Contraste avec les champignons"})
        self.assertEqual(self.translation.import_po(po), [])

        # The other one keeps its earlier translation, still to be reviewed
        data = UnitTranslation.objects.get().data
        self.assertIn("Contraste avec les champignons", data)
        self.assertIn("La plupart font 3–4 µm", data)
        self.assertEqual(
            self.get_fuzzy_texts(self.export()), {"Most are 5–6 µm": "Most are 3–4 µm"}
        )
        self.assertFalse(self.is_up_to_date("test_richtextfield"))

    def test_an_incomplete_file_doesnt_replace_other_paragraphs(self):
        translation = self.translate("<p>Tout dans un seul paragraphe</p>")
        po = self.export()
        self.fill(po, {"Contrast with Molds": "Contraste avec les moisissures"})

        self.assertEqual(
            self.translation.import_po(po),
            [RichTextNotImported(self.get_unit("test_richtextfield"))],
        )
        translation.refresh_from_db()
        self.assertEqual(translation.data, "<p>Tout dans un seul paragraphe</p>")
        self.assertTrue(self.is_up_to_date("test_richtextfield"))

    def test_only_the_changed_paragraphs_are_left_to_translate(self):
        translation = self.translate()
        self.change_source(
            self.SOURCE.replace("3–4", "5–6").replace("<h3>", "<p>Yeasts</p><h3>")
        )

        po = self.export()
        self.assertEqual(
            self.get_texts(po),
            {
                self.LINKS: self.TRANSLATED_LINKS,
                "Yeasts": "",
                "Contrast with Molds": "Contraste avec les moisissures",
                "Most are 5–6 µm": "La plupart font 3–4 µm",
            },
        )
        self.assertEqual(
            self.get_fuzzy_texts(po), {"Most are 5–6 µm": "Most are 3–4 µm"}
        )

        # Nothing is imported while it's marked to be reviewed
        self.assertEqual(self.translation.import_po(po, delete=True), [])
        translation.refresh_from_db()
        self.assertEqual(translation.data, self.TRANSLATION)
        self.assertFalse(self.is_up_to_date("test_richtextfield"))

        self.fill(
            po, {"Yeasts": "Levures", "Most are 5–6 µm": "La plupart font 5–6 µm"}
        )
        self.assertEqual(self.translation.import_po(po), [])
        self.assertTrue(self.is_up_to_date("test_richtextfield"))

    def test_a_translation_with_other_paragraphs_is_kept(self):
        translation = self.translate("<p>Tout dans un seul paragraphe</p>")

        # The file only warns that there is a translation
        po = self.export()
        self.assertEqual(set(self.get_texts(po).values()), {""})
        warned = [entry for entry in po if entry.comment]
        self.assertEqual([entry.msgid for entry in warned], [self.LINKS])
        self.assertIn("already has a translation in Wagtail", warned[0].comment)

        self.assertEqual(self.translation.import_po(po, delete=True), [])
        translation.refresh_from_db()
        self.assertEqual(translation.data, "<p>Tout dans un seul paragraphe</p>")

    def test_a_paragraph_with_another_link_has_to_be_reviewed(self):
        self.translate(self.TRANSLATION.replace("https://a.org", "https://a.org/fr"))

        po = self.export()

        self.assertEqual(
            self.get_texts(po)[self.LINKS], 'Lisez <a id="a2">cela</a> et ceci.'
        )
        self.assertEqual(self.get_fuzzy_texts(po), {self.LINKS: None})

    def test_plain_text_whose_source_changed_has_to_be_reviewed(self):
        translation = create_translation(
            "Tracking Wild Yeast", "test_charfield", self.fr_locale, "Les levures"
        )
        self.page.test_charfield = "Tracking Wild Yeast at Home"
        self.sync()

        po = self.export()
        entry = po.find("test_charfield", by="msgctxt")
        self.assertEqual(entry.msgid, "Tracking Wild Yeast at Home")
        self.assertEqual(entry.msgstr, "Les levures")
        self.assertEqual(entry.previous_msgid, "Tracking Wild Yeast")
        self.assertTrue(entry.fuzzy)

        # It's kept while it's marked
        self.translation.import_po(po, delete=True)
        self.assertFalse(self.is_up_to_date("test_charfield"))
        translation.refresh_from_db()
        self.assertEqual(translation.data, "Les levures")

        # Without the mark, it's reviewed
        entry.flags.remove("fuzzy")
        self.translation.import_po(po)
        self.assertTrue(self.is_up_to_date("test_charfield"))
