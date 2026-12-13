# Behaviour adapted from pnocera/bookstack-mcp-server v2.1.1 (src/utils/page-content.ts),
# used under the MIT License:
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

"""Heading outline of markdown or HTML page source, and section lookup."""

import re
from collections.abc import Sequence
from dataclasses import dataclass

from bookstack_mcp.editing._text import plain_text
from bookstack_mcp.editing.errors import InvalidArgument, SectionAmbiguous, SectionNotFound
from bookstack_mcp.editing.source import SourceField

# A closing run of '#' only counts when preceded by whitespace, so "# C#" keeps "C#".
_MD_HEADING = re.compile(r"^ {0,3}(#{1,6})[ \t]+(.+?)(?:[ \t]+#+)?[ \t]*$")
# A setext underline turns the paragraph line above it into a level 1 (=) or 2 (-) heading.
_MD_SETEXT = re.compile(r"^ {0,3}(=+|-+)[ \t]*$")
# Lines that are not paragraph text, so an underline after them is not a setext heading.
_MD_NOT_PARAGRAPH = re.compile(r"^(?: {4}|\t| {0,3}(?:[-*+>|]|\d{1,9}[.)])(?:[ \t]|$))")
_MD_CODE_SPAN = re.compile(r"(`+)(.+?)\1")
_MD_MASKED = re.compile("\x00(\\d+)\x00")
# A fence: a backtick fence's info string may not hold a backtick ("```a`b" is a code span).
_MD_FENCE = re.compile(r"^ {0,3}(?:(`{3,})(?=[^`]*$)|(~{3,}))")
# CommonMark's raw HTML blocks: what opens one, and what closes it (None: a blank line).
# Their lines are HTML, never headings. Only blocks at the start of a line count: one indented
# inside a list item ends with the item, which this line-based parser does not track, so it is
# left alone. CommonMark's seventh kind (any lone tag) is left out for the same reason: after a
# list item or quote it is part of that item's paragraph, not a block.
_MD_BLOCK_TAGS = (
    "address|article|aside|base|basefont|blockquote|body|caption|center|col|colgroup|dd|"
    "details|dialog|dir|div|dl|dt|fieldset|figcaption|figure|footer|form|frame|frameset|"
    "h[1-6]|head|header|hr|html|iframe|legend|li|link|main|menu|menuitem|nav|noframes|ol|"
    "optgroup|option|p|param|search|section|summary|table|tbody|td|tfoot|th|thead|title|tr|"
    "track|ul"
)
_MD_HTML_BLOCKS: tuple[tuple[re.Pattern[str], re.Pattern[str] | None], ...] = (
    (
        re.compile(r"<(?:pre|script|style|textarea)(?:[ \t>]|$)", re.IGNORECASE | re.ASCII),
        re.compile(r"</(?:pre|script|style|textarea)>", re.IGNORECASE | re.ASCII),
    ),
    (re.compile(r"<!--"), re.compile(r"-->")),
    (re.compile(r"<\?"), re.compile(r"\?>")),
    (re.compile(r"<![A-Za-z]"), re.compile(r">")),
    (re.compile(r"<!\[CDATA\["), re.compile(r"\]\]>")),
    (re.compile(rf"</?(?:{_MD_BLOCK_TAGS})(?:[ \t>]|/>|$)", re.IGNORECASE | re.ASCII), None),
)
_HTML_HEADING = re.compile(r"<h([1-6])\b([^>]*)>([\s\S]*?)</h\1\s*>", re.IGNORECASE)
# An HTML comment: "<!-->" and "<!--->" close at once, an unclosed one runs to the end.
_HTML_COMMENT = re.compile(r"<!--(?:-?>|[\s\S]*?--!?>|[\s\S]*)")
# Lines end with \n, \r\n or a bare \r, as in CommonMark; str.splitlines would also split on
# U+2028, \x0c and others.
_LINE = re.compile(r"[^\r\n]*(?:\r\n|\r|\n)|[^\r\n]+")
_HTML_ID = re.compile(r"""(?:^|\s)id\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'>]+))""", re.IGNORECASE)


@dataclass(frozen=True, slots=True)
class Heading:
    """One heading in the source text.

    ``offset`` is where the heading starts (the line start in markdown, the ``<h``
    in HTML). ``length`` runs to the next heading of any level; ``section_length``
    runs to the next heading of the same or a higher level, or to the end.
    """

    level: int
    text: str
    anchor: str | None
    offset: int
    length: int
    section_length: int


def build_outline(text: str, field: SourceField) -> list[Heading]:
    """List the headings of ``text``, parsed as markdown or HTML according to ``field``."""
    raw = _markdown_headings(text) if field == "markdown" else _html_headings(text)
    # A section ends at the next heading of the same or a higher level: keep the headings
    # still open on a stack, and close those a new heading ends.
    section_ends = [len(text)] * len(raw)
    open_sections: list[int] = []
    for i, (level, _, _, offset) in enumerate(raw):
        while open_sections and raw[open_sections[-1]][0] >= level:
            section_ends[open_sections.pop()] = offset
        open_sections.append(i)
    headings: list[Heading] = []
    for i, (level, title, anchor, offset) in enumerate(raw):
        next_any = raw[i + 1][3] if i + 1 < len(raw) else len(text)
        headings.append(
            Heading(level, title, anchor, offset, next_any - offset, section_ends[i] - offset)
        )
    return headings


def find_section(outline: Sequence[Heading], name: str) -> Heading:
    """Find a heading by exact case-insensitive text, falling back to a unique substring.

    A heading text used more than once is told apart by a path: the texts of the headings
    above it and its own, joined with " > " ("POST /books > Example"), from any level
    down. Raises ``InvalidArgument`` for a blank name, ``SectionNotFound`` when nothing
    matches and ``SectionAmbiguous`` when several headings match equally well, listing
    their paths.
    """
    wanted = name.strip().casefold()
    if not wanted:
        # A blank name would match an empty heading, or every heading as a substring.
        raise InvalidArgument("The section name must not be blank.")
    paths = _paths(outline)
    exact = [i for i, h in enumerate(outline) if h.text.casefold() == wanted]
    if len(exact) == 1:
        return outline[exact[0]]
    if exact:
        raise SectionAmbiguous(name, [_PATH_SEP.join(paths[i]) for i in exact])
    if ">" in name:
        wanted_path = _path_key(name)
        by_path = [
            i
            for i, path in enumerate(paths)
            if any(_path_key(">".join(path[-k:])) == wanted_path for k in range(1, len(path) + 1))
        ]
        if len(by_path) == 1:
            return outline[by_path[0]]
        if by_path:
            raise SectionAmbiguous(name, [_PATH_SEP.join(paths[i]) for i in by_path])
    partial = [i for i, h in enumerate(outline) if wanted in h.text.casefold()]
    if not partial:
        raise SectionNotFound(name, [h.text for h in outline])
    if len(partial) > 1:
        raise SectionAmbiguous(name, [_PATH_SEP.join(paths[i]) for i in partial])
    return outline[partial[0]]


_PATH_SEP = " > "


def _paths(outline: Sequence[Heading]) -> list[list[str]]:
    """Each heading's path: the texts of the headings it sits under, then its own."""
    paths: list[list[str]] = []
    above: list[Heading] = []
    for heading in outline:
        while above and above[-1].level >= heading.level:
            above.pop()
        paths.append([h.text for h in above] + [heading.text])
        above.append(heading)
    return paths


def _path_key(path: str) -> str:
    """A path compared case-insensitively, whatever the spacing around its '>'."""
    return _PATH_SEP.join(part.strip() for part in path.split(">")).casefold()


_RawHeading = tuple[int, str, str | None, int]


def _markdown_headings(text: str) -> list[_RawHeading]:
    found: list[_RawHeading] = []
    fence: str | None = None
    # Inside a raw HTML block: the pattern that closes it, or None when a blank line does.
    html_block: tuple[re.Pattern[str] | None] | None = None
    offset = 0
    # The previous line and its offset while it could be the text of a setext heading.
    paragraph: tuple[str, int] | None = None
    for line in _LINE.findall(text):
        stripped = line.rstrip("\r\n")
        fence_match = _MD_FENCE.match(stripped)
        candidate = paragraph
        paragraph = None
        if html_block is not None:
            closes = html_block[0]
            if closes.search(stripped) if closes is not None else not stripped.strip(" \t"):
                html_block = None
        elif fence is None:
            if fence_match:
                fence = fence_match.group(1) or fence_match.group(2)
            elif opened := _html_block_start(stripped):
                closes = opened[0]
                if closes is None or not closes.search(stripped):
                    html_block = opened
            elif heading := _MD_HEADING.match(stripped):
                found.append((len(heading.group(1)), _heading_text(heading.group(2)), None, offset))
            elif candidate and (underline := _MD_SETEXT.match(stripped)):
                level = 1 if underline.group(1)[0] == "=" else 2
                found.append((level, _heading_text(candidate[0]), None, candidate[1]))
            elif stripped.strip() and not _MD_NOT_PARAGRAPH.match(stripped):
                paragraph = (stripped, offset)
        elif (
            fence_match
            and (closing := fence_match.group(1) or fence_match.group(2))[0] == fence[0]
            and len(closing) >= len(fence)
            # Only spaces and tabs may follow a closing fence, not a no-break space.
            and not stripped[fence_match.end() :].strip(" \t")
        ):
            fence = None
        offset += len(line)
    return found


def _html_block_start(line: str) -> tuple[re.Pattern[str] | None] | None:
    """The closing pattern of the raw HTML block ``line`` opens, wrapped, or ``None``."""
    for opens, closes in _MD_HTML_BLOCKS:
        if opens.match(line):
            return (closes,)
    return None


def mask_html_comments(text: str) -> str:
    """``text`` with every HTML comment blanked out, newlines and offsets kept."""
    return _HTML_COMMENT.sub(lambda m: re.sub(r"[^\n]", " ", m.group(0)), text)


def _heading_text(source: str) -> str:
    """Markdown heading text: tags stripped and entities decoded, except inside code spans."""
    spans: list[str] = []

    def mask(match: re.Match[str]) -> str:
        spans.append(match.group(0))
        return f"\x00{len(spans) - 1}\x00"

    text = plain_text(_MD_CODE_SPAN.sub(mask, source))
    return _MD_MASKED.sub(lambda m: spans[int(m.group(1))], text)


def _html_headings(text: str) -> list[_RawHeading]:
    found: list[_RawHeading] = []
    # Blank out comments, keeping offsets, so a commented-out heading is not matched.
    masked = mask_html_comments(text)
    for match in _HTML_HEADING.finditer(masked):
        id_match = _HTML_ID.search(match.group(2))
        anchor = next((g for g in id_match.groups() if g is not None), None) if id_match else None
        title = _HTML_COMMENT.sub("", text[match.start(3) : match.end(3)])
        found.append((int(match.group(1)), plain_text(title), anchor, match.start()))
    return found
