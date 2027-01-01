import json
import re

from collections import Counter
from difflib import SequenceMatcher

from bs4 import BeautifulSoup, NavigableString, Tag
from django.utils.html import escape
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy


# List of tags that are allowed in segments
INLINE_TAGS = [
    "a",
    "abbr",
    "acronym",
    "b",
    "br",
    "code",
    "em",
    "i",
    "s",
    "strong",
    "sub",
    "sup",
]


def lstrip_keep(text):
    """
    Like lstrip, but also returns the whitespace that was stripped off
    """
    text_length = len(text)
    new_text = text.lstrip()
    prefix = text[0 : (text_length - len(new_text))]
    return new_text, prefix


def rstrip_keep(text):
    """
    Like rstrip, but also returns the whitespace that was stripped off
    """
    text_length = len(text)
    new_text = text.rstrip()
    if text_length != len(new_text):
        suffix = text[-(text_length - len(new_text)) :]
    else:
        suffix = ""
    return new_text, suffix


def validate_element(element):
    """
    Checks the given BeautifulSoup element for anything that we disallow from strings.
    """
    if isinstance(element, NavigableString):
        return

    # Validate tag and attributes
    if isinstance(element, Tag) and element.name != "[document]":
        # Block tags are not allowed in strings
        if element.name not in INLINE_TAGS:
            raise ValueError(
                _(
                    "<{}> tag is not allowed. Strings can only contain standard HTML inline tags (such as <b>, <a>)"
                ).format(element.name)
            )

        # Elements can't have attributes, except for <a> tags
        keys = set(element.attrs.keys())
        if element.name == "a" and "id" in keys:
            keys.remove("id")
        if keys:
            raise ValueError(
                _(
                    "Strings cannot have any HTML tags with attributes (except for 'id' in <a> tags)"
                )
            )

    # Traverse children
    for child_element in element.children:
        validate_element(child_element)


class StringValue:
    """
    A fragment of HTML that only contains inline tags with all attributes stripped out.

    Attributes:
        data (str): The HTML fragment.
    """

    def __init__(self, data):
        self.data = data

    @classmethod
    def from_plaintext(cls, text):
        """
        Initialises a StringValue from a plain text string.

        Args:
            text (str): The plain text to turn into a StringValue.

        Returns:
            StringValue: The initialised StringValue.
        """
        # Escapes all HTML characters and replaces newlines with <br> tags
        elements = []

        for line in text.split("\n"):
            if line:
                elements.append(escape(line))

            elements.append("<br>")

        # Remove last element which is an extra br tag
        elements.pop()

        # Join the elements then pass through beautiful soup to normalize the HTML
        return cls(str(BeautifulSoup("".join(elements), "html.parser")))

    @classmethod
    def from_source_html(cls, html):
        """
        Initialises a StringValue from a HTML string.

        Source HTML is the HTML you get in Wagtail field data. This contains HTML attributes that
        must first be stripped out before the string can be translated.

        Args:
            html (str): The HTML to turn into a StringValue.

        Returns:
            tuple[StringValue, dict]: The initialised StringValue and a dictionary of extracted HTML attributes.
        """
        # Extracts attributes from any tags (eg, href from <a> tags) and stores a version
        # with just the translatable HTML
        soup = BeautifulSoup(html, "html.parser")
        attrs = {}
        counter = Counter()

        def walk(soup):
            for element in soup.children:
                if isinstance(element, NavigableString):
                    pass

                else:
                    # Extract HTML attributes replacing them with an ID
                    if element.attrs:
                        counter[element.name] += 1
                        element_id = element.name + str(counter[element.name])
                        attrs[element_id] = element.attrs
                        element.attrs = {"id": element_id}

                    # Traverse into element children
                    walk(element)

        walk(soup)

        validate_element(soup)

        return cls(str(soup)), attrs

    @classmethod
    def from_translated_html(cls, html):
        """
        Initialises a StringValue from a HTML string.

        HTML attributes are stripped out before translation, so translated HTML does not
        need to have them stripped out.

        Args:
            html (str): The HTML to turn into a StringValue.

        Returns:
            StringValue: The initialised StringValue.
        """
        soup = BeautifulSoup(html, "html.parser")

        validate_element(soup)

        return cls(str(soup))

    def render_text(self):
        """
        Returns a plain text representation of the string.

        Note: If the string was initialised from HTML, all HTML tags will be stripped out.

        Returns:
            str: The plain text representation of the string.
        """
        soup = BeautifulSoup(self.data, "html.parser")
        texts = []

        def walk(soup):
            for element in soup.children:
                if isinstance(element, NavigableString):
                    texts.append(element)

                elif element.name == "br":
                    texts.append("\n")

                else:
                    walk(element)

        walk(soup)

        return "".join(texts)

    def render_soup(self, attrs):
        """
        Returns a BeautifulSoup instance containing the string.

        This is equivalent to: ``BeautifulSoup(string.render_html(attrs), "html.parser")``

        The .render_html() method calls this internally so it would be more performant to call this directly if a
        BeautifulSoup object is what you need.

        Returns:
            BeautifulSoup: A BeautifulSoup object representing the HTML of the string.
        """
        soup = BeautifulSoup(self.data, "html.parser")

        def walk(soup):
            for element in soup.children:
                if isinstance(element, NavigableString):
                    pass

                else:
                    # Restore HTML attributes
                    if "id" in element.attrs:
                        element.attrs = attrs[element.attrs["id"]]

                    # Traverse into element children
                    walk(element)

        walk(soup)

        return soup

    def render_html(self, attrs):
        """
        Returns a HTML representation of the string.

        Note: If the string was initialised from plain text, all special characters will be escaped.

        Returns:
            str: The HTML representation of the string.
        """
        return str(self.render_soup(attrs))

    def get_translatable_html(self):
        """
        Returns a HTML string without restoring any HTML attributes.

        Note: If the string was initialised from plain text, all special characters will be escaped.

        Returns:
            str: The HTML representation of the string without HTML attributes
        """
        return self.data

    def __eq__(self, other):
        return isinstance(other, StringValue) and other.data == self.data

    def __repr__(self):
        return f"<StringValue '{self.data}'>"

    def __hash__(self):
        return hash(self.data)


def extract_strings(html):
    """
    This function extracts translatable strings from an HTML fragment.

    Inline elements and visible text are extracted together.

    This also returns a list of hrefs that were found in the HTML, these are also included in the strings.

    For example:

        <h1>Foo</h1>
        <p>
            Bar
            <ul>
                <li><b>Baz</b></li>
            </ul>
            <a href="http://example.com">A link</a>
        </p>

    Will produce the following two outputs (as a 3-tuple)

        <h1><text position="0"></h1>
        <p>
            <text position="1">
            <ul>
                <li><text position="2"></li>
            </ul>
        </p>

        [
            "Foo",
            "Bar",
            "<b>Baz</b>",
            "<a href="http://example.com">A link</a>"
        ]

    Args:
        html (str): The HTML to extract strings from.

    Returns:
        tuple[str, list[tuple[StringValue, dict]]]: Returns a template string, and list 2-tuples containing a
            StringValue and dict of HTML attribute
    """
    if html is None:
        html = ""

    soup = BeautifulSoup(html, "html.parser")

    def wrap(elements):
        """
        Wraps the given elements with a <text> tag

        The elements must be contiguous siblings or this might screw up the tree.
        """
        elements = list(elements)

        # Skip if there are no tags to wrap
        # We can get here after filters below have been applied
        if len(elements) == 0:
            return

        # If there is a single element and that is an inline tag, wrap just the contents.
        # We only care about inline tags that wrap only part of a segment
        if (
            len(elements) == 1
            and not isinstance(elements[0], NavigableString)
            and elements[0].name != "a"  # keep href translatable
            and elements[0].name in INLINE_TAGS
        ):
            wrap(elements[0].children)
            return

        def ignore_if_at_end(element):
            """
            Returns True if the given element should be ignored if it is at one of the ends
            """
            if isinstance(element, NavigableString):
                return False

            # Ignore if there are no text nodes
            # This will exclude both <br> tags and empty inline tags
            return not any(
                isinstance(desc, NavigableString) for desc in element.descendants
            )

        if ignore_if_at_end(elements[0]):
            wrap(elements[1:])
            return

        if ignore_if_at_end(elements[-1]):
            wrap(elements[:-1])
            return

        value = "".join(
            element.output_ready()
            if isinstance(element, NavigableString)
            else str(element)
            for element in elements
        )

        if value and not value.isspace():
            # Create <text> tag
            elements[0].insert_before(soup.new_tag("text", value=value))

            # Remove elements
            for element in elements:
                element.replace_with("")

    def walk(element):
        """
        Walks the tree in depth first search post-order.

        When it encounters an element that could be extracted, it wraps it with
        a <text> tag. These are extracted in the next stage (because we want to
        preserve order of occurrence).

        For example:

        <p>
            Foo
            <ul>
              <li>Bar</li>
            </ul>
            Baz
        </p>

        Is transformed to:

        <p>
            <text>Foo</text>
            <ul>
              <li><text><b>Bar</b></text></li>
            </ul>
            <text>Baz</text>
        </p>
        """
        if isinstance(element, NavigableString):
            return False, False

        has_block = False
        has_wrap = False
        buffer = []

        for child in element.children:
            child_has_wrap, is_block = walk(child)

            if child_has_wrap:
                has_wrap = True

            if is_block:
                has_block = True

                if buffer:
                    wrap(buffer)
                    buffer = []
                    has_wrap = True

            else:
                if not child_has_wrap:
                    buffer.append(child)

        if buffer and has_block:
            wrap(buffer)
            buffer = []
            has_wrap = True

        if element.name not in INLINE_TAGS:
            if buffer:
                wrap(buffer)
                has_wrap = True

            return has_wrap, True

        return has_wrap, False

    walk(soup)

    # Now extract strings from the <text> tags
    strings = []
    position = 0
    for element in soup.descendants:
        if element.name == "text":
            text = element.attrs.pop("value")

            # Strip leading and trailing whitespace. We keep the values and reinsert them
            # into the template
            # This is probably not necessary, but just to be on the safe side
            text, prefix = lstrip_keep(text)
            text, suffix = rstrip_keep(text)

            element.attrs["position"] = position
            position += 1
            string_val, attrs = StringValue.from_source_html(text)
            strings.append((string_val, attrs))

            if prefix:
                element.insert_before(prefix)

            if suffix:
                element.insert_after(suffix)

    return str(soup), strings


def restore_strings(template, strings):
    """
    Inserts a list of strings into the template.

    This reverses the `extract_strings` function.

    Args:
        template (str): The HTML template.
        strings (list[tuple[StringValue, dict]]): A list of 2-tuples containing a StringValue and HTML attributes dict
            for each string to reinsert into the template.

    Returns:
        str: A HTML blob with the strings inserted into the template.
    """
    soup = BeautifulSoup(template, "html.parser")
    for text_element in soup.find_all("text"):
        string, attrs = strings[int(text_element.get("position"))]
        text_element.replace_with(string.render_soup(attrs))

    return str(soup)


def extract_ids(template):
    """Extract link ids from one template string and return it in a set."""
    soup = BeautifulSoup(template, "html.parser")
    ids = set()
    for element in soup.descendants:
        if not isinstance(element, Tag):
            continue

        if element.name == "a" and "id" in element.attrs:
            ids.add(element.attrs["id"])

    return ids


def validate_translation_links(translation_of, data):
    """Check that the link id in a translation are present in its source."""
    id1s, id2s = extract_ids(translation_of), extract_ids(data)
    new_ids = id2s - id1s
    if new_ids:
        ids = ", ".join(sorted(new_ids))
        raise ValueError(_("Unrecognised id found in an <a> tag: {}").format(ids))


def _is_inline(node):
    return isinstance(node, NavigableString) or (
        isinstance(node, Tag) and node.name in INLINE_TAGS
    )


def rich_text_content(html):
    """
    Returns the rich text without what the editor adds or removes on its own:
    the key of each block, and the whitespace between blocks or list items. Repeated
    whitespace is reduced to one space, as it looks the same.
    """
    soup = BeautifulSoup(html, "html.parser")
    for element in soup.find_all(attrs={"data-block-key": True}):
        del element["data-block-key"]

    for container in [soup, *soup.find_all(["ul", "ol"])]:
        for node in list(container.children):
            if (
                isinstance(node, NavigableString)
                and not node.strip()
                and not _is_inline(node.previous_sibling)
                and not _is_inline(node.next_sibling)
            ):
                node.extract()

    return re.sub(r"[ \t\r\n]+", " ", str(soup))


def is_same_rich_text(html, other_html):
    """
    Whether two rich texts have the same content. See ``rich_text_content``.
    """
    return rich_text_content(html) == rich_text_content(other_html)


# The source text of the paragraphs that aren't translated, in the text that a translation
# was made from. They have the original text in the translation
UNTRANSLATED = "[[untranslated]]"


def _has_same_paragraphs(template, other_template):
    # Ignore the spaces and line breaks that were left at the end of a paragraph
    return re.sub(r"<br/>|\s", "", rich_text_content(template)) == re.sub(
        r"<br/>|\s", "", rich_text_content(other_template)
    )


def _use_source_links(translated, translated_attrs, attrs):
    """
    Gives the links of a translated paragraph the ids that they have in the source, as
    the ids only count the links in order. Links that aren't in the source are removed.
    """
    ids = {}
    for link_id, link_attrs in attrs.items():
        ids.setdefault(json.dumps(link_attrs, sort_keys=True), []).append(link_id)

    soup = BeautifulSoup(translated.data, "html.parser")
    for link in soup.find_all(id=True):
        link_ids = ids.get(json.dumps(translated_attrs[link["id"]], sort_keys=True))
        if link_ids:
            link["id"] = link_ids.pop(0)
        else:
            link.unwrap()

    return StringValue(str(soup))


def get_translated_strings(html, translated_html):
    """
    Returns a dict with the translation of each paragraph of a rich text, without the
    ones that have other links. It's empty if they don't have the same paragraphs.
    """
    template, strings = extract_strings(html)
    translated_template, translated_strings = extract_strings(translated_html)
    if not _has_same_paragraphs(template, translated_template):
        return {}

    translations = {}
    for (string, attrs), (translated, translated_attrs) in zip(
        strings, translated_strings, strict=True
    ):
        translated = _use_source_links(translated, translated_attrs, attrs)
        if len(translated_attrs) == len(attrs) == len(extract_ids(translated.data)):
            translations.setdefault(string, translated)

    return translations


def _pair_changed_strings(html, translated_from, translated_html):
    """
    Returns a dict with the earlier text and translation of the paragraphs of a rich
    text that changed after they were translated, or whose translation has other links.
    It's empty if the translation doesn't have the same paragraphs.
    """
    strings = extract_strings(html)[1]
    template, earlier_strings = extract_strings(translated_from)
    translated_template, translated_strings = extract_strings(translated_html)
    if not _has_same_paragraphs(template, translated_template):
        return {}

    translations = get_translated_strings(translated_from, translated_html)
    pairs = {}

    # Pair each paragraph that changed with its earlier text
    matcher = SequenceMatcher(
        None,
        [string.data for string, attrs in earlier_strings],
        [string.data for string, attrs in strings],
        autojunk=False,
    )
    for tag, start, end, new_start, new_end in matcher.get_opcodes():
        if tag not in ("equal", "replace"):
            continue

        for (string, _attrs), earlier, translated in zip(
            strings[new_start:new_end],
            earlier_strings[start:end],
            translated_strings[start:end],
            strict=False,
        ):
            if string not in translations and earlier[0].data != UNTRANSLATED:
                pairs.setdefault(string, (earlier, translated))

    return pairs


def get_fuzzy_strings(html, translated_from, translated_html):
    """
    Returns a dict with a translation to review for the paragraphs of a rich text that
    changed after they were translated, or whose translation has other links. Each one
    is a tuple with the translation and its earlier source text.
    """
    pairs = _pair_changed_strings(html, translated_from, translated_html)
    fuzzy_strings = {}
    for string, attrs in extract_strings(html)[1]:
        if string in pairs:
            (earlier, _attrs), translated = pairs[string]
            fuzzy_strings[string] = (_use_source_links(*translated, attrs), earlier)

    return fuzzy_strings


def merge_translated_strings(html, translations, translated_from, translated_html):
    """
    Puts a rich text together from the translations of some of its paragraphs. The
    others keep their earlier translation or, without one, the source text.

    Returns the translation and the source text that it was made from, which is the
    current one only if every paragraph is translated.
    """
    template, strings = extract_strings(html)
    pairs = _pair_changed_strings(html, translated_from, translated_html)

    translated_strings = []
    source_strings = []
    for string, attrs in strings:
        if string in translations:
            translated = (translations[string], attrs)
            source = (string, attrs)
        elif string in pairs:
            source, translated = pairs[string]
        else:
            translated = (string, attrs)
            source = (StringValue(UNTRANSLATED), {})
        translated_strings.append(translated)
        source_strings.append(source)

    data = restore_strings(template, translated_strings)
    if source_strings == strings:
        return data, html
    return data, restore_strings(template, source_strings)


def is_valid_translation(string, translated):
    """
    Whether the translation of a paragraph has valid HTML and the links of its source.
    """
    try:
        StringValue.from_translated_html(translated.data)
    except ValueError:
        return False
    return extract_ids(translated.data) == extract_ids(string.data)


def restore_translated_rich_text(template, strings, translations):
    """
    Puts a rich text back together from its translated paragraphs. Returns None if a
    paragraph isn't translated, or if its translation isn't valid or lost a link.
    """
    translated_strings = []
    for string, attrs in strings:
        translated = translations.get(string)
        if translated is None or translated.data is None:
            return None

        if not is_valid_translation(string, translated):
            return None

        translated_strings.append((translated, attrs))

    return restore_strings(template, translated_strings)


# Names of the rich text formats, for the people who translate
RICH_TEXT_FORMATS = {
    "a": gettext_lazy("links"),
    "b": gettext_lazy("bold"),
    "blockquote": gettext_lazy("quotes"),
    "br": gettext_lazy("line breaks"),
    "code": gettext_lazy("code"),
    "embed": gettext_lazy("images or embedded media"),
    "em": gettext_lazy("italic"),
    "h1": gettext_lazy("headings"),
    "h2": gettext_lazy("headings"),
    "h3": gettext_lazy("headings"),
    "h4": gettext_lazy("headings"),
    "h5": gettext_lazy("headings"),
    "h6": gettext_lazy("headings"),
    "hr": gettext_lazy("horizontal lines"),
    "i": gettext_lazy("italic"),
    "li": gettext_lazy("lists"),
    "ol": gettext_lazy("lists"),
    "s": gettext_lazy("strikethrough"),
    "strong": gettext_lazy("bold"),
    "sub": gettext_lazy("subscript"),
    "sup": gettext_lazy("superscript"),
    "ul": gettext_lazy("lists"),
}


def _count_formats(html):
    """
    Counts how many times a rich text uses each format.
    """
    soup = BeautifulSoup(html, "html.parser")
    return Counter(
        str(RICH_TEXT_FORMATS.get(tag.name, _("other formats")))
        for tag in soup.find_all(True)
        if tag.name != "p"
    )


def get_lost_formats(html, converted_html):
    """
    Returns the names of the formats that a rich text lost when it was converted,
    for example ["superscript"]. Empty if it didn't lose anything.
    """
    return sorted(_count_formats(html) - _count_formats(converted_html))
