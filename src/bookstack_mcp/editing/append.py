# Portions ported from pnocera/bookstack-mcp-server v2.1.1 (src/utils/page-content.ts,
# src/tools/pages.ts), used under the MIT License:
#
# Copyright (c) 2025 BookStack MCP Server Contributors
#
# Permission is hereby granted, free of charge, to any person obtaining a copy
# of this software and associated documentation files (the "Software"), to deal
# in the Software without restriction, including without limitation the rights
# to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
# copies of the Software, and to permit persons to whom the Software is
# furnished to do so, subject to the following conditions:
#
# The above copyright notice and this permission notice shall be included in all
# copies or substantial portions of the Software.
#
# THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
# IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
# FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
# AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
# LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
# OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
# SOFTWARE.

"""Insert content at the end of a page, or at the end or start of a named section."""

import re
from typing import Literal

from bookstack_mcp.editing.errors import InvalidArgument
from bookstack_mcp.editing.outline import (
    OLDEST_RULES,
    Heading,
    MarkdownRules,
    build_outline,
    continued_block,
    find_section,
)
from bookstack_mcp.editing.source import SourceField

Position = Literal["end", "section_end", "after_heading"]

_HTML_TAG = re.compile(r"</?[a-zA-Z][^>]*>")
_BLANK_LINE = re.compile(r"\n[ \t]*(?:\r?\n)+")
_STARTS_BLANK = re.compile(r"[ \t]*(?:\r\n|\r(?!\n)|\n)[ \t]*(?:\r\n|\r(?!\n)|\n)")
_LINE_BREAK = re.compile(r"^(?:\r\n|\r|\n)")
_NEWLINE = re.compile(r"\r\n|\r|\n")
# What a separator below a markdown heading starts with: the end of the heading line.
_ENDS_LINE = re.compile(r"[ \t]*(?:\r\n|\r|\n)")
# A line break followed by a line with something on it.
_BEFORE_LINE = re.compile(r"(?:\r\n|\r(?!\n)|\n)(?=[^\r\n])")
# An HTML start tag; quoted attribute values may hold '>'.
_HTML_START_TAG = re.compile(r"""<([A-Za-z][A-Za-z0-9-]*)(?:[^<>"']|"[^"]*"|'[^']*')*>""")
_HTML_VOID = frozenset(
    {
        "area",
        "base",
        "br",
        "col",
        "embed",
        "hr",
        "img",
        "input",
        "link",
        "meta",
        "param",
        "source",
        "track",
        "wbr",
    }
)


def insert(
    text: str,
    content: str,
    field: SourceField,
    *,
    position: Position = "end",
    section: str | None = None,
    separator: str | None = None,
    rules: MarkdownRules = OLDEST_RULES,
) -> str:
    """Return ``text`` with ``content`` inserted.

    ``position`` is ``"end"`` (end of the page; ``section`` must be ``None``),
    ``"section_end"`` (end of the named section including its subsections, before
    the next heading of the same or a higher level) or ``"after_heading"`` (right
    after the heading line, or after the closing ``</hN>``). An end position first
    steps back over trailing whitespace so the content stays inside the section.

    ``separator`` goes between the existing text and the content. For markdown it defaults
    to a blank line, or to one line break when the content continues the list or table the
    text ends with (``outline.continued_block``): a blank line would make the list loose
    or end the table. For HTML it defaults to ``"\\n"``. Below a markdown heading it must
    start with a line break (after spaces or tabs at most), or what comes before one would
    join the heading line; text right below the heading is kept a blank line away from the
    content (a line break when the content ends in an item of the list there), whatever the
    separator. On an HTML page, content
    with no HTML tag is treated as plain text and wrapped in escaped ``<p>`` paragraphs.
    ``rules``: how the instance reads markdown (``outline.MarkdownRules``).
    Raises ``InvalidArgument``, ``SectionNotFound`` or ``SectionAmbiguous``.
    """
    if not content.strip():
        raise InvalidArgument("content must not be empty.")
    if position == "end":
        if section is not None:
            raise InvalidArgument(
                'section is only used with position "section_end" or "after_heading".'
            )
    elif position in ("section_end", "after_heading"):
        if section is None or not section.strip():
            raise InvalidArgument(f'position "{position}" needs a section name.')
    else:
        raise InvalidArgument(
            f'position must be "end", "section_end" or "after_heading", not {position!r}.'
        )
    join = separator is None and field == "markdown"  # pick the separator from the text
    if separator is None:
        separator = "\n\n" if field == "markdown" else "\n"
    elif field == "markdown" and position == "after_heading" and not _ENDS_LINE.match(separator):
        raise InvalidArgument(
            'With position "after_heading" on a markdown page, separator must start with a '
            "line break (spaces or tabs may come before it): anything else before it would "
            "join the heading line."
        )
    content = prepare_content(content, field)

    tail = ""
    indent = 0
    if section is None:
        at = _back_over_space(text, 0, len(text))
    else:
        outline = build_outline(text, field, rules=rules)
        heading = find_section(outline, section)
        # Past the heading: its line, its setext underline, or its closing </hN>.
        heading_end = heading.offset + heading.heading_length
        section_end = heading.offset + heading.section_length
        if position == "after_heading":
            at = heading_end
        else:
            at = _back_over_space(text, heading_end, section_end)
            following = next((h for h in outline if h.offset == section_end), None)
            if field == "html" and following is not None:
                at = _back_over_start_tags(text, heading_end, at)
            elif following is not None and _is_setext_without_blank_line(text, at, following):
                # Content right above a setext heading's text would become part of it.
                tail = "\n"
        # Inside list items, the content goes into the innermost one still open where it
        # lands: the heading's own, or one around it when the section runs on past it.
        indent = next(
            (column for column, end in reversed(heading.list_items) if end is None or end > at),
            0,
        )
    before, after = text[:at], text[at:]
    if (
        join
        and before
        and continued_block(before, _indented("\n" + content, indent)[1:], rules=rules)
    ):
        separator = "\n"  # an item of the list, or rows of the table, the text ends with
    below = position == "after_heading" and bool(after.strip()) and not _STARTS_BLANK.match(after)
    if below:
        # Keep the content its own block: without a blank line after it, markdown would
        # merge it into the paragraph below, whatever the separator. The separator
        # replaces the heading's own line break.
        tail = "\n\n" if field == "markdown" else separator
        after = _LINE_BREAK.sub("", after, count=1)
    inserted = _indented((separator if before else "") + content, indent)
    if (
        below
        and field == "markdown"
        and continued_block(before + inserted, after, rules=rules) == "list"
    ):
        tail = "\n"  # the list below goes on with the content's last item
    return before + inserted + tail + after


def _indented(text: str, indent: int) -> str:
    """``text`` with ``indent`` spaces after each line break followed by a line."""
    if not indent:
        return text
    return _BEFORE_LINE.sub(lambda m: m.group(0) + " " * indent, text)


def prepare_content(content: str, field: SourceField) -> str:
    """Return the content as it will be inserted: plain text on an HTML page becomes ``<p>``."""
    if field == "html" and not _holds_html(content):
        return plain_text_to_html(content)
    return content


def _holds_html(content: str) -> bool:
    """Whether ``content`` holds a tag or a comment. A tag ends at a `>`, so the search
    stops at the last one: past it, every `<` would be tried to the end of the content."""
    return "<!--" in content or _HTML_TAG.search(content, 0, content.rfind(">") + 1) is not None


def plain_text_to_html(content: str) -> str:
    """Split plain text on blank lines, escape ``&<>`` and wrap each paragraph in ``<p>``."""
    paragraphs = [p.strip() for p in _BLANK_LINE.split(content.replace("\r\n", "\n"))]
    return "\n".join(
        "<p>" + p.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;") + "</p>"
        for p in paragraphs
        if p
    )


def _is_setext_without_blank_line(text: str, at: int, heading: Heading) -> bool:
    """Whether ``heading`` is a setext one (its lines hold a line break) and no blank line
    separates ``at`` from it."""
    end = heading.offset + heading.heading_length
    return bool(_NEWLINE.search(text, heading.offset, end)) and not _STARTS_BLANK.match(text, at)


def _back_over_start_tags(text: str, start: int, end: int) -> int:
    """Step back from ``end`` over the start tags (and whitespace) that open the next section.

    ``<div><h2>B</h2>`` wraps section B: content for the section before it goes before the
    ``<div>``, not inside it. Void elements such as ``<hr>`` wrap nothing and stay before.
    """
    while True:
        lt = text.rfind("<", start, end)
        tag = _HTML_START_TAG.fullmatch(text, lt, end) if lt != -1 else None
        if tag is None or tag.group(1).lower() in _HTML_VOID or text[end - 2 : end] == "/>":
            return end
        end = _back_over_space(text, start, lt)


def _back_over_space(text: str, start: int, end: int) -> int:
    while end > start and text[end - 1].isspace():
        end -= 1
    return end
