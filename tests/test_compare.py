from django.test import TestCase

from wagtail_localize.compare import compare_source_texts


class TestCompareSourceTexts(TestCase):
    def assertChanges(self, earlier, current, expected):
        changes = compare_source_texts(earlier, current, rich=True)
        self.assertEqual(
            [(c["earlier"], c["current"], c["same_text"]) for c in changes], expected
        )

    def test_only_the_paragraphs_that_changed(self):
        self.assertChanges(
            "<h3>Yeasts</h3><p>Typically <b>3–4 µm</b> in diameter.</p>",
            "<h3>Yeasts</h3><p>Typically <b>5–6 µm</b> in diameter.</p>",
            [
                (
                    'Typically <b><span class="deletion">3–4</span> µm</b> in diameter.',
                    'Typically <b><span class="addition">5–6</span> µm</b> in diameter.',
                    False,
                )
            ],
        )

    def test_changes_across_formatting(self):
        self.assertChanges(
            "<p>Mix <b>the</b> bucket.</p>",
            "<p>Mix <b>the whole</b> big bucket.</p>",
            [
                (
                    "Mix <b>the</b> bucket.",
                    'Mix <b>the<span class="addition"> whole</span></b>'
                    '<span class="addition"> big</span> bucket.',
                    False,
                )
            ],
        )

    def test_added_and_removed_paragraphs(self):
        self.assertChanges(
            "<p>Flour</p><p>Water</p>",
            "<p>Salt</p><p>Flour</p>",
            [
                ("", '<span class="addition">Salt</span>', False),
                ('<span class="deletion">Water</span>', "", False),
            ],
        )

    def test_changes_in_the_formatting_or_the_links(self):
        self.assertChanges(
            '<p>Has 10<sup>7</sup> yeasts</p><p>Read</p><p><a href="https://a.org">This</a></p>',
            '<p>Has 107 yeasts</p><p>Read</p><p><a href="https://b.org">This</a></p>',
            [
                (
                    'Has <span class="deletion">10</span><sup>'
                    '<span class="deletion">7</span></sup> yeasts',
                    'Has <span class="addition">107</span> yeasts',
                    True,
                ),
                (
                    '<a href="https://a.org"><span class="deletion">This</span></a>',
                    '<a href="https://b.org"><span class="addition">This</span></a>',
                    True,
                ),
            ],
        )

    def test_changes_in_the_structure(self):
        self.assertChanges("<h2>Yeasts</h2>", "<h3>Yeasts</h3><hr/>", [])

    def test_plain_text_is_escaped(self):
        changes = compare_source_texts("Salt &lt;i&gt;", "Salt &lt;script&gt;")
        self.assertEqual(
            changes[0]["current"], 'Salt &lt;<span class="addition">script</span>&gt;'
        )
