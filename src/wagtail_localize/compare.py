import re

from difflib import SequenceMatcher
from itertools import zip_longest

from bs4 import BeautifulSoup
from django.utils.safestring import mark_safe
from wagtail.rich_text import expand_db_html

from .strings import StringValue, extract_strings


def _get_words(html):
    """
    Returns the words of a text, each one with the tags and links of its characters.
    """
    text = ""
    formats = []
    for node in BeautifulSoup(html, "html.parser").find_all(string=True):
        node_format = [(tag.name, tag.get("href")) for tag in node.parents]
        text += str(node)
        formats += [node_format] * len(node)

    return [
        (match.group(), formats[match.start() : match.end()])
        for match in re.finditer(r"\w+|\W", text)
    ]


def _mark_text(html, ranges, class_name):
    """
    Puts the given ranges of the text in <span> tags, without changing its formatting.
    """
    soup = BeautifulSoup(html, "html.parser")
    position = 0
    for node in soup.find_all(string=True):
        text = str(node)
        pieces = []
        done = 0
        for start, end in ranges:
            start = max(start - position, done)
            end = min(end - position, len(text))
            if start < end:
                span = soup.new_tag("span", attrs={"class": class_name})
                span.string = text[start:end]
                pieces += [text[done:start], span]
                done = end

        if pieces:
            node.replace_with(*[piece for piece in [*pieces, text[done:]] if piece])
        position += len(text)

    return mark_safe(str(soup))  # noqa: S308


def _compare_words(earlier, current):
    """
    Returns the ranges of each text that changed, by whole words.
    """
    earlier_ranges, current_ranges = [], []

    def add_range(ranges, words, start, end):
        if start == end:
            return
        first = sum(len(word) for word, formats in words[:start])
        last = first + sum(len(word) for word, formats in words[start:end])
        if ranges and first - ranges[-1][1] <= 1:
            # Don't leave a single character unmarked between two changes
            first = ranges.pop()[0]
        ranges.append((first, last))

    matcher = SequenceMatcher(
        None, [str(word) for word in earlier], [str(word) for word in current], False
    )
    for tag, start, end, new_start, new_end in matcher.get_opcodes():
        if tag != "equal":
            add_range(earlier_ranges, earlier, start, end)
            add_range(current_ranges, current, new_start, new_end)

    return earlier_ranges, current_ranges


def compare_source_texts(earlier, current, rich=False):
    """
    Compares two versions of a source text, for the people who translate it.

    Returns a list with a dict for each paragraph that changed, with its "earlier" and
    "current" HTML. They are empty if the paragraph was added or removed. The words that
    changed are marked, and "same_text" is True if only their formatting or links changed.
    """

    def get_paragraphs(html):
        if rich:
            return [
                expand_db_html(string.render_html(attrs))
                for string, attrs in extract_strings(html)[1]
            ]
        return [StringValue(html).data]

    earlier_paragraphs = get_paragraphs(earlier)
    current_paragraphs = get_paragraphs(current)
    matcher = SequenceMatcher(
        None, earlier_paragraphs, current_paragraphs, autojunk=False
    )

    changes = []
    for tag, start, end, new_start, new_end in matcher.get_opcodes():
        if tag == "equal":
            continue

        for old, new in zip_longest(
            earlier_paragraphs[start:end],
            current_paragraphs[new_start:new_end],
            fillvalue="",
        ):
            old_words, new_words = _get_words(old), _get_words(new)
            old_ranges, new_ranges = _compare_words(old_words, new_words)
            changes.append(
                {
                    "earlier": _mark_text(old, old_ranges, "deletion"),
                    "current": _mark_text(new, new_ranges, "addition"),
                    "same_text": [word for word, formats in old_words]
                    == [word for word, formats in new_words],
                }
            )

    return changes
