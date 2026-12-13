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

"""Preflight checks run before a page write."""

import re
from collections.abc import Iterator

from bookstack_mcp.editing._text import plain_text
from bookstack_mcp.editing.errors import PageStale, ShrinkRefused
from bookstack_mcp.editing.source import SourceField

SHRINK_RATIO = 0.5
# A code fence, after any list or quote markers: three or more backticks or tildes.
_CONTAINERS = r"(?:[ \t]*+(?:>|(?:[-+*]|\d{1,9}[.)])(?=[ \t])))*+[ \t]*+"
_FENCE = re.compile(_CONTAINERS + r"(`{3,}+|~{3,}+)")
_FENCE_CLOSE = re.compile(_CONTAINERS + r"(`{3,}+|~{3,}+)[ \t]*$")
# A line of an indented code block: four columns of indentation.
_INDENTED = re.compile(r" {0,3}\t| {4}")
_BLANK_LINE = re.compile(r"\n[ \t]*(?=\n)")
_BACKTICKS = re.compile(r"`+")
# An autolink, `<https://example.com>` or `<name@example.com>`: text, not a tag.
_AUTOLINK = re.compile(r"<([A-Za-z][A-Za-z0-9+.-]{1,31}:[^\s<>]*|[^\s<>@]+@[^\s<>]+)>")


def check_shrink(
    before: str,
    after: str,
    allow_shrink: bool = False,
    *,
    before_field: SourceField | None = None,
    after_field: SourceField | None = None,
) -> None:
    """Refuse a result under half the original size unless ``allow_shrink``.

    Guards against an anchor that accidentally swallows most of a page. Raises
    ``ShrinkRefused`` with both sizes in characters. When the format changes (HTML to
    markdown or back), markup and markdown syntax are not comparable, so only the text is
    measured: tags, and link destinations, left out; code counted in full.
    """
    if allow_shrink:
        return
    if before_field is not None and after_field is not None and before_field != after_field:
        before_text, after_text = _text(before, before_field), _text(after, after_field)
        if len(after_text) < SHRINK_RATIO * len(before_text):
            raise ShrinkRefused(len(before_text), len(after_text), text_only=True)
    elif len(after) < SHRINK_RATIO * len(before):
        raise ShrinkRefused(len(before), len(after))


def _text(source: str, field: SourceField) -> str:
    return _markdown_text(source) if field == "markdown" else plain_text(source)


def _markdown_text(markdown: str) -> str:
    """The text of ``markdown``: code as it is; elsewhere tags and link destinations left out.

    HTML shows code as text (``<pre><code>&lt;tag&gt;``), so markdown code counts in full.
    """
    prose: list[str] = []
    code: list[str] = []
    fence = ""
    indented_code_can_start = True
    for line in markdown.splitlines():
        if fence:
            closing = _FENCE_CLOSE.match(line)
            if closing and closing[1][0] == fence[0] and len(closing[1]) >= len(fence):
                fence = ""
            else:
                code.append(line)
            continue
        opening = _FENCE.match(line)
        if opening and not (opening[1][0] == "`" and "`" in line[opening.end() :]):
            fence = opening[1]
            prose.append("")
        elif not line.strip():
            prose.append("")
            indented_code_can_start = True
        elif indented_code_can_start and _INDENTED.match(line):
            code.append(line)
            prose.append("")
        else:
            prose.append(line)
            indented_code_can_start = False
    return " ".join(" ".join([_prose_text("\n".join(prose)), *code]).split())


def _prose_text(markdown: str) -> str:
    """Markdown outside code blocks: code spans kept, link destinations and tags left out."""
    outside: list[str] = []
    spans: list[str] = []
    for paragraph in _BLANK_LINE.split(markdown):
        end = 0
        for start, content_start, content_end, span_end in _code_spans(paragraph):
            outside.append(paragraph[end:start])
            spans.append(paragraph[content_start:content_end])
            end = span_end
        outside.append(paragraph[end:])
    text = _AUTOLINK.sub(r"\1", _without_destinations(" ".join(outside)))
    return " ".join([plain_text(text), *spans])


def _code_spans(paragraph: str) -> Iterator[tuple[int, int, int, int]]:
    """Each code span's start, content start, content end and end, in one pass.

    A run of backticks opens a span that the next run of the same length closes.
    """
    runs = [match.span() for match in _BACKTICKS.finditer(paragraph)]
    closer: list[int | None] = [None] * len(runs)
    next_of_length: dict[int, int] = {}
    for index in range(len(runs) - 1, -1, -1):
        length = runs[index][1] - runs[index][0]
        closer[index] = next_of_length.get(length)
        next_of_length[length] = index
    index = 0
    while index < len(runs):
        close = closer[index]
        if close is None:
            index += 1
            continue
        yield runs[index][0], runs[index][1], runs[close][0], runs[close][1]
        index = close + 1


def _without_destinations(text: str) -> str:
    """``text`` with each link or image destination (`](url "title")`) left out."""
    kept: list[str] = []
    end = 0
    while (start := text.find("](", end)) != -1:
        close = text.find(")", start + 2)
        if close == -1:
            break
        kept.append(text[end : start + 1])
        end = close + 1
    kept.append(text[end:])
    return "".join(kept)


def check_stale(page_updated_at: str, expected_updated_at: str | None) -> None:
    """Raise ``PageStale`` when the page's ``updated_at`` differs from the expected one.

    The values are compared as strings, exactly as BookStack returned them; no
    timestamp parsing. ``None`` skips the check. This is a preflight, not a lock:
    BookStack has no conditional update, so a write can still race another one.
    """
    if expected_updated_at is not None and page_updated_at != expected_updated_at:
        raise PageStale(page_updated_at, expected_updated_at)
