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

import bisect
import html
import html.entities
import re
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, field
from typing import Literal

from bookstack_mcp.editing._markup import references_decoded
from bookstack_mcp.editing._text import plain_text, without_tags
from bookstack_mcp.editing.errors import InvalidArgument, SectionAmbiguous, SectionNotFound
from bookstack_mcp.editing.source import SourceField

# A closing run of '#' only counts when preceded by whitespace, so "# C#" keeps "C#".
_MD_HEADING = re.compile(r"^ {0,3}(#{1,6})[ \t]+(.+?)(?:[ \t]+#+)?[ \t]*$")
_MD_ATX_START = re.compile(r" {0,3}#{1,6}(?:[ \t]|$)")
# A setext underline turns the paragraph above it into a level 1 (=) or 2 (-) heading.
_MD_SETEXT = re.compile(r"^ {0,3}(=+|-+)[ \t]*$")
_MD_LIST_ITEM = re.compile(r" {0,3}(?:[-+*]|(\d{1,9})[.)])(?=[ \t]|$)")
_MD_QUOTE = re.compile(r" {0,3}> ?")
# What may start other than plain text in a line of text, each read where it starts, left to
# right, as league/commonmark's inline parser reads them: a backslash escape, a code span, an
# autolink (shown as its address) or raw HTML (not shown, AutolinkParser before
# HtmlInlineParser), and an entity. Comments, processing instructions, declarations and CDATA
# run to their end. A "<" that starts neither is text.
_MD_INLINE = re.compile(r"[\\`<&]")
_MD_BACKTICKS = re.compile(r"`+")
# The whitespace a markdown heading's text shows as one space: ASCII whitespace, and the
# no-break space, which BookStack's navigation shows as a space. Other spaces, such as U+2003
# or U+3000, show as they are, and only PHP's `trim` set is taken off its ends.
_MD_SPACES = re.compile(r"[ \t\n\r\f\xa0]+")
_MD_TRIMMED = " \t\n\r\x00\x0b"
_MD_AUTOLINK = re.compile(
    r"<([a-zA-Z0-9.!#$%&'*+/=?^_`{|}~-]++@[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?"
    r"(?:\.[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?)*+"
    r"|[A-Za-z][A-Za-z0-9.+-]{1,31}:[^<>\x00-\x20]*+)>"
)


def _inline_tag(letters: str) -> re.Pattern[str]:
    """An open or closing tag, its tag and attribute names made of ``letters``, digits and
    some punctuation (RegexHelper::PARTIAL_OPENTAG, PARTIAL_CLOSETAG)."""
    space = r"[ \t\n\x0b\x0c\r]"
    name = rf"[{letters}][{letters}0-9-]*+"
    value = r"""(?:[^"'=<>`\x00-\x20]++|'[^']*+'|"[^"]*+")"""
    attribute = rf"{space}++[{letters}_:][{letters}0-9:._-]*+(?:{space}*+={space}*+{value})?+"
    return re.compile(rf"<(?:{name}(?:{attribute})*+{space}*+/?>|/{name}{space}*+>)")


_MD_INLINE_TAGS = {False: _inline_tag("a-z"), True: _inline_tag("A-Za-z")}
# A fence: a backtick fence's info string may not hold a backtick ("```a`b" is a code span).
_MD_FENCE = re.compile(r" {0,3}(?:(`{3,})(?=[^`]*$)|(~{3,}))")
_MD_FENCE_CLOSE = re.compile(r" {0,3}(`{3,}|~{3,})[ \t]*$")
_MD_TABLE_DELIMITER_CELL = re.compile(r"[ \t]*:?-+:?[ \t]*")
_MD_TABLE_PIPE = re.compile(r"(?<!\\)\|")
_SPACES = re.compile(r"[ \t]*")
# Link reference definitions ("[docs]: https://..."), as league/commonmark reads them at the
# start of a paragraph (ReferenceParser, LinkParserHelper, RegexHelper).
_MD_ESCAPABLE_CHARS = "!\"#$%&'()*+,./:;<=>?@[\\]^_`{|}~-"
_MD_ESCAPABLE = f"[{re.escape(_MD_ESCAPABLE_CHARS)}]"
_MD_LABEL_PART = re.compile(r"(?:[^\\\[\]]++|\\.?)*+")
_MD_BRACED_DESTINATION = re.compile(r"<(?:[^<>\n\\\x00]|\\.)*+>")
_MD_TITLE_PARTS = {
    end: re.compile(rf"((?:\\{_MD_ESCAPABLE}|[^{re.escape(end)}\x00])*+)(?:{re.escape(end)})?")
    for end in "\"')"
}
# From league/commonmark 2.10.5 a title in parentheses holds no unescaped "(" either.
_MD_PAREN_TITLE_PART = re.compile(rf"((?:\\{_MD_ESCAPABLE}|[^()\x00])*+)\)?")
# Before league/commonmark 2.10.9 PHP reads a title, and a destination in angle brackets,
# with a pattern whose group repeats once per byte (once for an escape and the byte after
# it), each repeat taking a frame of PCRE's JIT stack. PHP gives that stack 192 KiB; when it
# runs out the match fails, and the definition ends there. Measured with PHP 8.2 and PCRE2
# 10.42: a title fails from 6,144 repeats on a line, a destination from 8,192. Without the
# JIT (pcre.jit=0) PHP reads far longer ones; this side lists a heading BookStack may not
# show rather than hide one it shows.
_MD_TITLE_REPEATS = 6144
_MD_BRACED_REPEATS = 8192
_MD_ANY_ESCAPED = re.compile(r"\\.")
_MD_TITLE_DELIMITERS = {'"': '"', "'": "'", "(": ")"}
_MD_ESCAPED = re.compile(rf"\\({_MD_ESCAPABLE})")
_MD_ENTITY = re.compile(r"&(?>#x[a-f0-9]{1,6}|#[0-9]{1,7}|[a-z][a-z0-9]{1,31});", re.IGNORECASE)
# The named references league/commonmark decodes: HTML5's, each with its semicolon.
_MD_NAMED = {name: text for name, text in html.entities.html5.items() if name.endswith(";")}
# CommonMark's raw HTML blocks: what opens one (after up to three spaces), and what closes it
# (None: a blank line). Their lines are HTML, never headings.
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
# The seventh kind: a complete open or closing tag alone on its line ("</pre>" too, as in
# league/commonmark; "<pre>" opens the first kind). It cannot interrupt a paragraph, so after
# text, a list item or a quote it is part of that paragraph.
_MD_ATTRIBUTE = (
    r"""[ \t]+[A-Za-z_:][A-Za-z0-9_.:-]*(?:[ \t]*=[ \t]*(?:[^ \t"'=<>`]+|'[^']*'|"[^"]*"))?"""
)
_MD_LONE_TAG = re.compile(
    rf"(?:<[A-Za-z][A-Za-z0-9-]*(?:{_MD_ATTRIBUTE})*[ \t]*/?>|</[A-Za-z][A-Za-z0-9-]*[ \t]*>)"
    r"[ \t]*$"
)
_HTML_HEADING = re.compile(r"<h([1-6])\b([^>]*)>([\s\S]*?)</h\1\s*>", re.IGNORECASE)
# An HTML comment: "<!-->" and "<!--->" close at once, an unclosed one runs to the end.
_HTML_COMMENT = re.compile(r"<!--(?:-?>|[\s\S]*?--!?>|[\s\S]*)")
# Lines end with \n, \r\n or a bare \r, as in CommonMark; str.splitlines would also split on
# U+2028, \x0c and others.
_LINE = re.compile(r"[^\r\n]*(?:\r\n|\r|\n)|[^\r\n]+")
_HTML_ID = re.compile(r"""(?:^|\s)id\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'>]+))""", re.IGNORECASE)

TableRows = Literal["pipe", "contained", "no_block"]
"""Which lines go on with an open markdown table, by the league/commonmark version that
BookStack renders with (``MarkdownRules.tables``).

``"pipe"`` (up to 2.10.4, BookStack 26.05 to 26.09.2): a line holding a pipe in the
table's container (the list items and block quotes holding it, or the page), and any line
that starts no block, in the container or lazily out of it. ``"contained"`` (from 2.10.5,
BookStack 26.09.3): the same, in the table's container only. ``"no_block"`` (from 2.10.10,
BookStack 26.12): a line in the table's container that starts no block, pipe or not, so a
line that starts one ends the table ("# B | C" is a heading).
"""


@dataclass(frozen=True, slots=True)
class MarkdownRules:
    """How BookStack reads markdown where the league/commonmark versions it bundles differ
    (``Features.markdown``). The defaults are those of the oldest supported version."""

    tables: TableRows = "pipe"
    """Which lines go on with an open table."""
    padded_one: bool = False
    """Whether an ordered list item numbered 1 with leading zeros ("01.", "001)") may
    interrupt a paragraph, as "1." may (from league/commonmark 2.10.9, BookStack 26.12).
    Before, only a literal "1" may."""
    matched_header: bool = False
    """Whether a table's header row has as many cells as its delimiter row, as GFM has it
    (from 2.10.2, BookStack 26.09). Before, it may have fewer, but the header paragraph
    must hold a pipe."""
    short_items: bool = False
    """Whether a list item with one character after the gap past its marker has its content
    past the gap, as one with more has (from 2.10.5, BookStack 26.09.3). Before, it counts
    as blank: its content starts one column past the marker ("-  x" at column 2)."""
    strict_paren_titles: bool = False
    """Whether a link reference definition's title in parentheses may not hold an unescaped
    "(" (from 2.10.5, BookStack 26.09.3)."""
    strict_destinations: bool = False
    """Whether other text after a link reference definition's destination on its line, not
    starting a title, makes it no definition (from 2.10.8, BookStack 26.12). Before, the
    definition stands and another may start there."""
    definitions_interrupt: bool = False
    """Whether a paragraph of link reference definitions only keeps the list items from
    interrupting it that a paragraph with content keeps (from 2.10.9, BookStack 26.12).
    Before, any item may start after it."""
    long_definitions: bool = False
    """Whether a link reference definition's title and destination in angle brackets may be
    of any length (from 2.10.9, BookStack 26.12). Before, a title of 6,144 bytes or more on
    a line, or such a destination of 8,192 or more, ends the definition: PHP's regex engine
    gives up on it."""
    any_case_tags: bool = False
    """Whether raw HTML in a line of text, such as a heading's, may name its tag and its
    attributes in upper case ("<B>"), as CommonMark has it (from 2.10.3, BookStack 26.09).
    Before, only lower case names make a tag: "<B>" is text."""
    astral_references: bool = False
    """Whether a numeric character reference may stand for any character up to U+10FFFF,
    and one for a surrogate for U+FFFD (from 2.10.9, BookStack 26.12). Before, one past
    U+2FFFF stands for U+FFFD, one for a surrogate shows nothing, and a decimal one of more
    than one zero ("&#00;") stands for NUL."""


OLDEST_RULES = MarkdownRules()
"""The markdown rules of the oldest supported BookStack version."""


@dataclass(frozen=True, slots=True)
class Heading:
    """One heading in the source text.

    ``offset`` is where the heading starts (the line start in markdown, the ``<h``
    in HTML). ``length`` runs to the next heading of any level; ``section_length``
    runs to the next heading of the same or a higher level, or to the end.
    ``heading_length`` covers the heading itself: its line, its lines down to a setext
    underline, or the element up to ``</hN>``, without a line break after it.
    ``list_items`` are the markdown list items holding the heading, outermost first: each
    one's content column and the offset of the line that ends it (``None`` when none does:
    the item is still open at the end of the text). Content indented by a column stays in that item.
    """

    level: int
    text: str
    anchor: str | None
    offset: int
    length: int
    section_length: int
    heading_length: int
    list_items: tuple[tuple[int, int | None], ...] = ()


def build_outline(
    text: str, field: SourceField, *, rules: MarkdownRules = OLDEST_RULES
) -> list[Heading]:
    """List the headings of ``text``, parsed as markdown (by ``rules``) or HTML according
    to ``field``."""
    raw = _scan_markdown(text, rules)[0] if field == "markdown" else _html_headings(text)
    # A section ends at the next heading of the same or a higher level: keep the headings
    # still open on a stack, and close those a new heading ends.
    section_ends = [len(text)] * len(raw)
    open_sections: list[int] = []
    for i, (level, _, _, offset, _, _) in enumerate(raw):
        while open_sections and raw[open_sections[-1]][0] >= level:
            section_ends[open_sections.pop()] = offset
        open_sections.append(i)
    headings: list[Heading] = []
    for i, (level, title, anchor, offset, end, list_items) in enumerate(raw):
        next_any = raw[i + 1][3] if i + 1 < len(raw) else len(text)
        headings.append(
            Heading(
                level,
                title,
                anchor,
                offset,
                next_any - offset,
                section_ends[i] - offset,
                end - offset,
                list_items,
            )
        )
    return headings


def find_section(outline: Sequence[Heading], name: str) -> Heading:
    """Find a heading by exact case-insensitive text, falling back to a unique substring.

    A heading text used more than once is told apart by a path: the texts of the headings
    above it and its own, joined with " > " ("POST /books > Example"), from any level
    down. Each of these is tried as written (but for the spaces no heading text starts or
    ends with), then with each run of spaces read as one.
    Raises ``InvalidArgument`` for a blank name, ``SectionNotFound`` when nothing matches
    and ``SectionAmbiguous`` when several headings match equally well, listing their paths.
    """
    if not name.strip():
        # A blank name would match an empty heading, or every heading as a substring.
        raise InvalidArgument("The section name must not be blank.")
    paths = _paths(outline)
    # A heading shows spaces other than ASCII ones ("a\u2003b"), and runs of spaces in a
    # code span, as they are, which a name may give as single spaces. So each way of
    # matching is tried as written first, then with each run of spaces read as one space;
    # several headings that match only so are ambiguous only if nothing else matches.
    several: list[int] = []
    for written, spaced in zip(
        _matches(outline, paths, name, spaced=False),
        _matches(outline, paths, name, spaced=True),
        strict=True,
    ):
        if len(written) == 1:
            return outline[written[0]]
        if written:
            raise SectionAmbiguous(name, [_PATH_SEP.join(paths[i]) for i in written])
        if len(spaced) == 1:
            return outline[spaced[0]]
        several = several or spaced
    if several:
        raise SectionAmbiguous(name, [_PATH_SEP.join(paths[i]) for i in several])
    raise SectionNotFound(name, [h.text for h in outline])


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


def _matches(
    outline: Sequence[Heading], paths: list[list[str]], name: str, *, spaced: bool
) -> Iterator[list[int]]:
    """The headings ``name`` matches by whole text, by path and by part of the text, in
    that order, compared case-insensitively, and with runs of spaces as one if ``spaced``."""
    read: Callable[[str], str] = _spaced if spaced else str
    wanted = read(_trimmed(name).casefold())
    texts = [read(h.text.casefold()) for h in outline]
    yield [i for i, text in enumerate(texts) if text == wanted]
    yield _on_path(paths, name, _spaced if spaced else _trimmed) if ">" in name else []
    yield [i for i, text in enumerate(texts) if wanted in text]


def _on_path(paths: list[list[str]], name: str, spaced: Callable[[str], str]) -> list[int]:
    """Which ``paths`` end in the path ``name``, compared case-insensitively, whatever the
    spacing around its '>', and with each heading text read by ``spaced``."""
    wanted = _path_key(name, spaced)
    return [
        i
        for i, path in enumerate(paths)
        if any(_path_key(">".join(path[-k:]), spaced) == wanted for k in range(1, len(path) + 1))
    ]


def _path_key(path: str, spaced: Callable[[str], str]) -> str:
    return _PATH_SEP.join(spaced(part) for part in path.split(">")).casefold()


def _trimmed(text: str) -> str:
    """``text`` without the spaces no heading text starts or ends with: those of PHP's
    ``trim`` and the no-break space, which shows as a space. Others, such as U+2003, a
    markdown heading's text may start or end with."""
    return text.strip(_MD_TRIMMED + "\xa0")


def _spaced(text: str) -> str:
    """``text`` with each run of whitespace as one space, none at its ends."""
    return " ".join(text.split())


# (level, text, anchor, offset, end, list items): where the heading starts and where it
# ends, and the list items holding it, as (content column, end).
_RawHeading = tuple[int, str, str | None, int, int, tuple[tuple[int, int | None], ...]]
# While parsing, a list item's end is a cell, filled in when the item ends.
_OpenHeading = tuple[int, str, str | None, int, int, list[tuple[int, list[int | None]]]]


# The states of league/commonmark's ReferenceParser: looking for a definition's "[", in its
# label, before its destination, before its title, in its title, and done (the paragraph's
# content has begun: no definition may follow).
_REF_START, _REF_LABEL, _REF_DESTINATION, _REF_START_TITLE, _REF_TITLE, _REF_DONE = range(6)


@dataclass(slots=True)
class _References:
    """The link reference definitions a paragraph starts with, read line by line as
    league/commonmark reads them: ``defined`` lines hold definitions, and only the lines after
    them are the paragraph's content. A paragraph of definitions only has none, so a setext
    underline below it makes no heading and a delimiter row no table.
    """

    rules: MarkdownRules = OLDEST_RULES
    lines: int = 0
    defined: int = 0
    state: int = _REF_START
    label: int = 0  # the label's length so far, a line break counting one
    label_blank: bool = True
    delimiter: str = ""  # the title's closing delimiter

    def read(self, line: str) -> None:
        """Read the paragraph's next line, without its leading spaces and tabs."""
        self.lines += 1
        at = 0
        while at < len(line) and self.state != _REF_DONE:
            at = self._step(line, at)
            if at < 0:
                self.state = _REF_DONE

    def _step(self, line: str, at: int) -> int:
        """Go on reading from ``at`` in the current state: the offset reached, or -1 when the
        line cannot go on with a definition."""
        if self.state != _REF_TITLE:
            at = _past_blanks(line, at)
        if self.state == _REF_START:
            if line[at : at + 1] != "[":
                return -1
            self.state, self.label, self.label_blank = _REF_LABEL, 0, True
            return self._label_line_end(line, at + 1)
        if self.state == _REF_LABEL:
            part = _MD_LABEL_PART.match(line, at)
            assert part is not None  # noqa: S101 - the pattern matches the empty string
            self.label += len(part.group())
            self.label_blank = self.label_blank and not part.group().strip(" \t\n\r\x00\x0b")
            if self._label_line_end(line, part.end()) == len(line):
                return len(line)  # the label goes on on the next line
            if line[part.end() : part.end() + 2] != "]:" or self.label > 999 or self.label_blank:
                return -1
            self.state = _REF_DESTINATION
            return _past_blanks(line, part.end() + 2)
        if self.state == _REF_DESTINATION:
            end = _destination_end(line, at)
            if end is None:
                return -1
            if (
                not self.rules.long_definitions
                and line.startswith("<", at)
                and _repeats(line[at + 1 : end - 1], _MD_ANY_ESCAPED) >= _MD_BRACED_REPEATS
            ):
                return -1
            past = _past_blanks(line, end)
            if past == len(line):
                self.defined = self.lines  # a definition, whether a title follows or not
            elif past == end:
                return -1  # a title must be apart from the destination
            elif self.rules.strict_destinations and line[past] not in _MD_TITLE_DELIMITERS:
                return -1  # other text: before 26.12, another definition may start there
            self.state = _REF_START_TITLE
            return past
        if self.state == _REF_START_TITLE:
            delimiter = _MD_TITLE_DELIMITERS.get(line[at : at + 1])
            if delimiter is None:
                self.state = _REF_START  # no title: maybe another definition, from here
                return at
            self.state, self.delimiter = _REF_TITLE, delimiter
            return at + 1
        paren = self.delimiter == ")" and self.rules.strict_paren_titles
        part = (_MD_PAREN_TITLE_PART if paren else _MD_TITLE_PARTS[self.delimiter]).match(line, at)
        assert part is not None  # noqa: S101 - the pattern matches the empty string
        if (
            not self.rules.long_definitions
            and _repeats(part.group(1), _MD_ESCAPED) >= _MD_TITLE_REPEATS
        ):
            return -1
        # league/commonmark looks for the delimiter after unescaping the title, so an escaped
        # one (\") or a character reference (&quot;) closes it too.
        text = _MD_ENTITY.sub(
            lambda m: html.unescape(m.group()), _MD_ESCAPED.sub(r"\1", part.group())
        )
        if not text.endswith(self.delimiter) and part.end() == len(line):
            return len(line)  # the title goes on on the next line
        if _past_blanks(line, part.end()) < len(line):
            return -1
        self.defined, self.state = self.lines, _REF_START
        return len(line)

    def _label_line_end(self, line: str, at: int) -> int:
        """``at``, counting the line break into the label when the line ends there."""
        if at == len(line):
            self.label += 1
        return at


def _repeats(text: str, escape: re.Pattern[str]) -> int:
    """How often a byte-wise pattern repeats its group over ``text``: once per UTF-8 byte,
    and once for each ``escape`` and the byte after its backslash."""
    size = len(text) if text.isascii() else len(text.encode("utf-8", "surrogatepass"))
    return size - sum(1 for _ in escape.finditer(text))


def _destination_end(line: str, at: int) -> int | None:
    """Where the link destination at ``line[at]`` ends, as league/commonmark reads it, or
    ``None`` when there is none: in angle brackets, or up to a space or an unbalanced ")",
    with at most 32 parentheses open."""
    if line.startswith("<", at):
        braced = _MD_BRACED_DESTINATION.match(line, at)
        return None if braced is None else braced.end()
    depth, i = 0, at
    while i < len(line):
        char = line[i]
        if char == "\\" and i + 1 < len(line) and line[i + 1] in _MD_ESCAPABLE_CHARS:
            i += 2
            continue
        if char == "(":
            depth += 1
            if depth > 32:
                return None
        elif char == ")":
            if depth < 1:
                break
            depth -= 1
        elif char in " \t\n\x0b\x0c\r":
            break
        i += 1
    if depth or (i == at and line[i : i + 1] != ")"):
        return None
    return i


def _past_blanks(line: str, at: int) -> int:
    """The offset past the spaces and tabs at ``line[at:]``."""
    blanks = _SPACES.match(line, at)
    assert blanks is not None  # noqa: S101 - the pattern matches the empty string
    return blanks.end()


@dataclass(slots=True)
class _Paragraph:
    """An open paragraph: its lines (trimmed), its container's column, and the link reference
    definitions it starts with; ``offset`` is where its content starts, past them."""

    column: int
    lines: list[str] = field(default_factory=list)
    offset: int = 0
    references: _References = field(default_factory=_References)
    last_pipe: int = -1  # the index of the last line holding a pipe

    def add(self, line: str, offset: int) -> None:
        """Add ``line``, which starts at ``offset`` in the text."""
        if self.references.defined == len(self.lines):
            self.offset = offset  # the content starts here, unless this line is a definition
        if "|" in line:
            self.last_pipe = len(self.lines)
        text = line.lstrip(" \t")
        # The spaces at the end stay: a code span shows them, and a backslash before them is
        # text, where at the end of the line it would escape the line ending, a hard break.
        self.lines.append(text)
        self.references.read(text)

    @property
    def has_pipe(self) -> bool:
        """Whether a line after the definitions holds a pipe."""
        return self.last_pipe >= self.references.defined

    @property
    def has_content(self) -> bool:
        """Whether lines follow the definitions: they make a setext heading's text or a
        table's header. A paragraph of definitions only has none."""
        return len(self.lines) > self.references.defined

    def content(self) -> list[str]:
        """The lines after the definitions."""
        return self.lines[self.references.defined :]


@dataclass(slots=True)
class _LineTail:
    """The end of a line that the scanner looks at from several offsets, one for each list
    item nested on it ("- - - x"): how long a run of spaces and tabs ends it, and a run of
    each thematic break mark, spaces and tabs. Each run is found once, so that asking at
    every offset whether the rest of the line is blank or a thematic break takes time in
    proportion to the line, not to its square.
    """

    line: str
    runs: dict[str, int] = field(default_factory=dict)

    def run(self, mark: str) -> int:
        """How long a run of ``mark`` (``""``: none), spaces and tabs ends the line."""
        if mark not in self.runs:
            self.runs[mark] = len(self.line) - len(self.line.rstrip(f"{mark} \t"))
        return self.runs[mark]

    def blank_from(self, at: int) -> bool:
        """Whether the line holds nothing but spaces and tabs from ``at`` on."""
        return at >= len(self.line) - self.run("")


@dataclass(frozen=True, slots=True)
class _MarkdownEnd:
    """What is still open at the end of markdown text.

    ``items``: the open list items, outermost first, as (content column, list kind: the
    bullet character, or "." or ")" after an ordered item's number). ``paragraph``: the
    open paragraph's container column, whether it is quoted and whether it has content past
    the link reference definitions it starts with. ``table``: an open table's
    container column. A quoted paragraph or table is the one open innermost in a block quote
    that is still open, which a line without quote markers can only go on with lazily; its
    column is that of the quote's container. ``table_quoted``: the table is quoted. ``raw``:
    a fenced code or raw HTML block is open outside any block quote.
    """

    items: tuple[tuple[int, str], ...]
    paragraph: tuple[int, bool, bool] | None
    table: int | None
    table_quoted: bool
    raw: bool


def continued_block(
    text: str, following: str, *, rules: MarkdownRules = OLDEST_RULES
) -> Literal["list", "table"] | None:
    """What markdown ``following``, placed right after ``text`` and one line break, continues.

    ``"list"``: its first line starts a list item, either in a list open at the end of
    ``text`` (an item of the same kind: the same bullet, or the same delimiter after the
    number) or nested in the last open item. ``"table"``: it is rows of the table that ends
    ``text`` (``rules``): each of its lines starts with a pipe, goes on with that table
    and is no delimiter row (which would start a table of its own). Before BookStack 26.12, any
    line holding a pipe in the table's container goes on with the table, whatever block it
    starts ("## A | B" becomes a row), so other content is not joined to it there. ``None``
    otherwise. A blank line in between instead would make the list loose (its items become
    paragraphs) or end the table.
    """
    lines = [raw.rstrip("\r\n") for raw in _LINE.findall(following)]
    while lines and not lines[-1].strip(" \t"):
        lines.pop()
    if not lines:
        return None
    line = lines[0]
    rows = all(row.lstrip(" \t").startswith("|") and not _table_columns(row) for row in lines)
    if not rows and not _MD_LIST_ITEM.match(line.lstrip(" \t")):
        return None  # neither rows nor an item: skip reading the text
    tables = rules.tables
    end = _scan_markdown(text, rules)[1]
    if end.raw:
        return None
    if rows:
        table = end.table is not None
        return "table" if table and all(_row(row, end, tables) for row in lines) else None
    indent = _indent(line)
    depth = _open_items(end, indent)
    column = end.items[depth - 1][0] if depth else 0
    rest = _from_column(line, *_advance(line, 0, 0, column))
    para = end.paragraph
    # A paragraph in the item's container keeps some items from interrupting it: one with
    # content, and from BookStack 26.12 one of link reference definitions only too.
    interrupts = False
    if para is not None and para[:2] == (column, False):
        interrupts = para[2] or rules.definitions_interrupt
    kind = _block_start(
        rest,
        interrupts=interrupts,
        paragraph=para is not None,
        lazy=para is not None or end.table is not None,
        padded_one=rules.padded_one,
    )
    contained = end.table is not None and indent >= end.table and not end.table_quoted
    if end.table is not None and _table_row(tables, line, contained, kind):
        return None  # the table would take the item as a row
    item = _MD_LIST_ITEM.match(rest) if kind == "list" else None
    if item is None or not end.items:
        return None
    # The item closes the open items from depth on, and joins the list of the first of them.
    if depth < len(end.items) and end.items[depth][1] != item.group(0)[-1]:
        return None
    return "list"


def _open_items(end: _MarkdownEnd, indent: int) -> int:
    """How many of the list items open at the end a line indented by ``indent`` continues."""
    depth = 0
    while depth < len(end.items) and indent >= end.items[depth][0]:
        depth += 1
    return depth


def _row(line: str, end: _MarkdownEnd, tables: TableRows) -> bool:
    """Whether ``line``, starting with a pipe, goes on with the table open at the end. The
    only block it can start is indented code, in the table's container or where it falls
    out of it."""
    assert end.table is not None  # noqa: S101 - only asked with a table open
    indent = _indent(line)
    depth = _open_items(end, indent)
    code = indent - (end.items[depth - 1][0] if depth else 0) >= 4
    contained = indent >= end.table and not end.table_quoted
    return _table_row(tables, line, contained, "code" if code else None)


def _table_row(tables: TableRows, line: str, contained: bool, kind: str | None) -> bool:
    """Whether ``line`` goes on with an open table (``TableRows``). ``contained``: it is in
    the table's container. ``kind``: the block it starts (``_block_start``), there or in
    the container it falls back to."""
    if tables == "no_block":
        return contained and kind is None
    if contained and "|" in line:
        return True
    return kind is None and (contained or tables == "pipe")


@dataclass(slots=True)
class _Blocks:
    """The blocks open in the page, or in one block quote: its list items and the leaf
    block open in the innermost of them (a paragraph, a table, fenced code or raw HTML).

    Columns are counted from where its content starts on each line: the page's at the start
    of the line, a block quote's past its marker. Only the page's own headings are listed;
    ``found`` is ``None`` in a block quote.
    """

    found: list[_OpenHeading] | None
    lists: list[int] = field(default_factory=list)  # content columns of the open list items
    kinds: list[str] = field(default_factory=list)  # each item's list kind: bullet or delimiter
    item_ends: list[list[int | None]] = field(default_factory=list)  # each item's end, as a cell
    empty_item: bool = False  # whether the innermost list item has no content yet
    fence: tuple[str, int] | None = None  # the opening fence and its container's column
    html: tuple[re.Pattern[str] | None, int] | None = None  # end pattern (None: blank line)
    table: int | None = None  # container column of an open table
    para: _Paragraph | None = None

    def blank_line(self, here: int) -> None:
        """A blank line, at ``here``, ends the paragraph or table, and an empty list item."""
        self.para = self.table = None
        if self.empty_item:  # a list item may start with at most one blank line
            self.lists.pop()
            self.kinds.pop()
            self.item_ends.pop()[0] = here
            self.empty_item = False

    def depth(self, indent: int) -> int:
        """How many of the open list items a line indented by ``indent`` continues: those
        whose content column it reaches."""
        depth = 0
        while depth < len(self.lists) and indent >= self.lists[depth]:
            depth += 1
        return depth


def _scan_markdown(
    text: str, rules: MarkdownRules = OLDEST_RULES
) -> tuple[list[_RawHeading], _MarkdownEnd]:
    """The ATX and setext headings of ``text``, at the top level or inside list items, and
    what is open at its end.

    A line-based approximation of CommonMark's block structure, as BookStack renders it
    (league/commonmark with GFM tables): list items and block quotes are followed as
    containers, paragraphs by their lines, so that a setext underline makes a heading of the
    whole paragraph above it, in the same container, past the link reference definitions it
    starts with. Fenced code, raw HTML blocks and tables hide their lines (``rules.tables``:
    which lines go on with a table). Headings inside a block quote are not listed: a section
    cut there would split the quote.

    The offset of a heading is the start of its first line, its end the end of its last.
    """
    found: list[_OpenHeading] = []
    # The page's blocks, then those of each block quote open in the innermost container of
    # the one before it.
    stack = [_Blocks(found)]
    offset = 0
    for raw in _LINE.findall(text):
        here, offset = offset, offset + len(raw)
        _scan_line(stack, raw.rstrip("\r\n"), here, rules)
    headings = [
        (level, title, anchor, start, end, tuple((column, cell[0]) for column, cell in items))
        for level, title, anchor, start, end, items in found
    ]
    page, tip = stack[0], stack[-1]
    paragraph: tuple[int, bool, bool] | None = None
    table = None
    if len(stack) > 1:
        # A block quote is open: a line without its marker can only go on lazily with the
        # paragraph, or table, open innermost in it.
        column = page.lists[-1] if page.lists else 0
        if tip.para is not None:
            paragraph = (column, True, tip.para.has_content)
        if tip.table is not None:
            table = column
    else:
        if page.para is not None:
            paragraph = (page.para.column, False, page.para.has_content)
        table = page.table
    return headings, _MarkdownEnd(
        items=tuple(zip(page.lists, page.kinds, strict=True)),
        paragraph=paragraph,
        table=table,
        table_quoted=table is not None and len(stack) > 1,
        raw=page.fence is not None or page.html is not None,
    )


def _scan_line(stack: list[_Blocks], line: str, here: int, rules: MarkdownRules) -> None:
    """Read ``line``, which starts at ``here`` in the text, into the open blocks ``stack``."""
    tail = _LineTail(line)
    # Follow the open block quotes: in each, the list items the line continues, then the
    # quote nested in the innermost of them, when the line has its marker there. ``at`` is
    # where the current blocks' content starts on the line, ``start`` its column.
    level = at = start = 0
    while True:
        blocks = stack[level]
        indent = _indent(line, start, at=at)
        blank = tail.blank_from(at)
        # Fenced code and raw HTML run to their end, or until a line falls out of the list
        # item holding them.
        if blocks.fence is not None:
            if blank or indent >= blocks.fence[1]:
                inner = _from_column(line, *_advance(line, at, start, blocks.fence[1]))
                if _closes_fence(inner, blocks.fence[0]):
                    blocks.fence = None
                return
            blocks.fence = None
        if blocks.html is not None:
            closes, column = blocks.html
            if blank or indent >= column:
                if closes.search(line, at) if closes is not None else blank:
                    blocks.html = None
                return
            blocks.html = None
        if blank:
            # A blank line has no quote marker: it ends the block quotes it would continue.
            del stack[level + 1 :]
            blocks.blank_line(here)
            return
        depth = blocks.depth(indent)
        column = blocks.lists[depth - 1] if depth else 0
        inner_at, inner_start = _advance(line, at, start, column)
        if level + 1 < len(stack) and depth == len(blocks.lists):
            marker = _quote_marker(line, inner_at, inner_start)
            if marker is not None:
                level, (at, start) = level + 1, marker
                continue
        break
    if level + 1 < len(stack):
        # The line has no marker for the block quote open here. It is a lazy continuation
        # line of the paragraph open innermost in the quote when it starts no block, or before
        # BookStack 26.09.3 a row of a table there (``TableRows``); otherwise it ends the quote.
        tip = stack[-1]
        lazy_table = tip.table is not None and rules.tables == "pipe"
        kind = _block_start(
            line,
            interrupts=False,
            paragraph=tip.para is not None,
            lazy=tip.para is not None or lazy_table,
            tail=tail,
            at=inner_at,
            start=inner_start,
            padded_one=rules.padded_one,
        )
        if kind is None and tip.para is not None:
            tip.para.add(_from_column(line, inner_at, inner_start), here)
            return
        if kind is None and lazy_table:
            return
        del stack[level + 1 :]
    _scan_blocks(stack, line, here, rules, (inner_at, inner_start, start), indent, depth)


def _scan_blocks(
    stack: list[_Blocks],
    line: str,
    here: int,
    rules: MarkdownRules,
    where: tuple[int, int, int],
    indent: int,
    depth: int,
) -> None:
    """Read ``line`` into the innermost open blocks of ``stack``, which it continues up to
    their list item at ``depth``. ``where``: the offset and column on the line past that
    item's indentation, and the column where those blocks' content starts on it; ``indent``:
    the width of the line's indentation there."""
    tables = rules.tables
    blocks = stack[-1]
    para = blocks.para
    inner_at, inner_start, start = where
    column = blocks.lists[depth - 1] if depth else 0
    rest = _from_column(line, inner_at, inner_start)
    here_para = para is not None and para.column == column
    # Only a paragraph with content becomes a setext heading or gives a table its header.
    # It keeps some list items from interrupting it, and from BookStack 26.12 a paragraph
    # of link reference definitions only does too.
    content = para is not None and here_para and para.has_content
    contained = blocks.table is not None and indent >= blocks.table
    # An open table takes a lone tag lazily only where it would take any lazy line.
    lazy = para is not None or (blocks.table is not None and (tables == "pipe" or contained))
    tail = _LineTail(rest)
    kind = _block_start(
        rest,
        interrupts=content or (here_para and rules.definitions_interrupt),
        paragraph=para is not None,
        lazy=lazy,
        tail=tail,
        padded_one=rules.padded_one,
    )
    if blocks.table is not None:
        if _table_row(tables, rest, contained, kind):
            return
        blocks.table = None
    if para is not None and kind is None and para.column > column:
        # A lazy continuation line: it belongs to the paragraph although it is not
        # indented for it, and cannot underline it.
        para.add(rest, here)
        return
    for ended in blocks.item_ends[depth:]:
        ended[0] = here
    del blocks.lists[depth:], blocks.kinds[depth:], blocks.item_ends[depth:]
    blocks.empty_item = False
    if para is not None and here_para:
        if content and (underline := _MD_SETEXT.match(rest)):
            if blocks.found is not None:
                level = 1 if underline.group(1)[0] == "=" else 2
                title = _heading_text("\n".join(para.content()), rules)
                items = list(zip(blocks.lists, blocks.item_ends, strict=True))
                blocks.found.append((level, title, None, para.offset, here + len(line), items))
            blocks.para = None
            return
        # league/commonmark tries a table's delimiter row after every other block start, so
        # one that starts a list item ("- |---|") is that item.
        columns = _table_columns(rest)
        if content and columns and kind != "list" and _table_header(para, columns, rules):
            blocks.table, blocks.para = column, None
            return
        if kind is None:
            para.add(rest, here)
            return
    blocks.para = None

    # The containers opened on this line, list items and block quotes, are followed by an
    # offset into rest and its column, which is only cut once they end: cutting it for each
    # would copy the line once per container. A tab only partly skipped stays where it is;
    # the column tells how much of it is left.
    at, at_column = 0, inner_start
    while kind in ("list", "quote"):
        lead = _past_blanks(rest, at)
        mark = at_column + _indent(rest, at_column, at=at)  # the marker's column
        if kind == "quote":
            # A block quote opens in the innermost container, with blocks of its own.
            at, at_column = _advance(rest, lead + 1, mark + 1, 1)
            blocks = _Blocks(None)
            stack.append(blocks)
            start, column = at_column, 0
        else:
            # The item's content starts a container at its own column, on this same line.
            item = _MD_LIST_ITEM.match(rest, lead)
            assert item is not None  # noqa: S101 - kind "list" means it matched
            past_marker = mark + item.end() - lead
            gap = _indent(rest, past_marker, at=item.end())
            # The content starts one column past the marker when the gap is wider than four,
            # or when the item is blank: before BookStack 26.09.3 league/commonmark takes it
            # for blank when at most one character follows the gap (``short_items``).
            past = _SPACES.match(rest, item.end())
            assert past is not None  # noqa: S101 - the pattern matches the empty string
            blank = len(rest) - past.end() <= (0 if rules.short_items else 1)
            skip = 1 if gap > 4 or blank else gap
            at, at_column = _advance(rest, item.end(), past_marker, skip)
            column = past_marker + skip - start
            blocks.lists.append(column)
            blocks.kinds.append(item.group(0)[-1])
            blocks.item_ends.append([None])
            blocks.empty_item = tail.blank_from(at)
        kind = _block_start(
            rest,
            interrupts=False,
            paragraph=False,
            lazy=False,
            tail=tail,
            at=at,
            start=at_column,
        )
    if at:
        rest = _from_column(rest, at, at_column)
    if kind == "fence":
        fence_match = _MD_FENCE.match(rest)
        assert fence_match is not None  # noqa: S101 - kind "fence" means it matched
        blocks.fence = (fence_match.group(1) or fence_match.group(2), column)
    elif kind == "html":
        opened = _html_block_start(rest)
        assert opened is not None  # noqa: S101 - kind "html" means it matched
        closes = opened[0]
        if closes is None or not closes.search(rest):
            blocks.html = (closes, column)
    elif kind == "atx":
        if (heading := _MD_HEADING.match(rest)) and blocks.found is not None:
            title = _heading_text(heading.group(2), rules)
            items = list(zip(blocks.lists, blocks.item_ends, strict=True))
            blocks.found.append((len(heading.group(1)), title, None, here, here + len(line), items))
    elif kind is None and rest.strip(" \t"):
        blocks.para = _Paragraph(column, references=_References(rules))
        blocks.para.add(rest, here)


def _block_start(
    line: str,
    *,
    interrupts: bool,
    paragraph: bool,
    lazy: bool,
    tail: _LineTail | None = None,
    at: int = 0,
    start: int = 0,
    padded_one: bool = False,
) -> str | None:
    """What block ``line[at:]`` (relative to its container, starting at column ``start``)
    starts, or ``None`` for text.

    ``interrupts``: a paragraph is open in the same container, so only some list items may
    start: not an empty one, and of the ordered ones only one numbered 1 ("1.", and with
    ``padded_one`` "01." too: ``MarkdownRules.padded_one``). ``paragraph``: a paragraph is
    open, so indented code may not start. ``lazy``: a paragraph or a table is open and would
    take the line, so a lone tag (HTML block kind 7) may not start. ``tail``: the
    ``_LineTail`` of ``line``, when it is asked from several offsets.
    """
    if _indent(line, start, at=at) >= 4:
        return None if paragraph else "code"
    # Less than four columns: the block starts past them, tabs among them included.
    at = _past_blanks(line, at)
    if _MD_FENCE.match(line, at):
        return "fence"
    if _MD_ATX_START.match(line, at):
        return "atx"
    if _MD_QUOTE.match(line, at):
        return "quote"
    tail = tail or _LineTail(line)
    if _thematic_break(line, tail, at):
        return "break"
    if item := _MD_LIST_ITEM.match(line, at):
        number = item.group(1)
        one = number is None or (int(number) == 1 if padded_one else number == "1")
        if not interrupts or (one and not tail.blank_from(item.end())):
            return "list"
    if _html_block_start(line, lone_tag=not lazy, at=at) is not None:
        return "html"
    return None


def _thematic_break(line: str, tail: _LineTail | None = None, at: int = 0) -> bool:
    """Whether ``line[at:]``, indented by less than four columns, is a thematic break: three
    or more of one of ``-``, ``*`` and ``_``, with nothing but spaces and tabs around them.

    The run of the mark, spaces and tabs that ends ``line`` (``tail``'s, when given) tells
    whether all of it is made of them, before its marks are counted.
    """
    lead = _past_spaces(line, at)
    mark = line[lead : lead + 1]
    if mark not in ("-", "*", "_"):
        return False
    run = (tail or _LineTail(line)).run(mark)
    return run >= len(line) - lead and line.count(mark, lead) >= 3


def _html_block_start(
    line: str, *, lone_tag: bool = True, at: int = 0
) -> tuple[re.Pattern[str] | None] | None:
    """The closing pattern of the raw HTML block ``line[at:]`` opens, wrapped, or ``None``.

    ``lone_tag``: whether a lone tag may open one (the seventh kind).
    """
    tag = _past_spaces(line, at)  # up to three spaces: four make indented code
    for opens, closes in _MD_HTML_BLOCKS:
        if opens.match(line, tag):
            return (closes,)
    if lone_tag and _MD_LONE_TAG.match(line, tag):
        return (None,)
    return None


def _closes_fence(line: str, opening: str) -> bool:
    """Whether ``line`` closes the fence ``opening`` began: the same character, at least as
    many, then only spaces and tabs (not a no-break space)."""
    closing = _MD_FENCE_CLOSE.match(line)
    return (
        closing is not None
        and closing.group(1)[0] == opening[0]
        and (len(closing.group(1)) >= len(opening))
    )


def _table_columns(line: str) -> int:
    """How many columns ``line`` declares as a GFM table delimiter row ("| --- | :-: |").

    0 when it is not one: a delimiter row needs a pipe, and dashes in every cell.
    """
    row = line.strip(" \t")
    if "|" not in row:
        return 0
    row = row.removeprefix("|").removesuffix("|")
    cells = row.split("|")
    return len(cells) if all(_MD_TABLE_DELIMITER_CELL.fullmatch(c) for c in cells) else 0


def _table_header(para: _Paragraph, columns: int, rules: MarkdownRules) -> bool:
    """Whether ``para``, which has content, gives its last line as the header of a table
    whose delimiter row declares ``columns`` (``MarkdownRules.matched_header``)."""
    cells = _table_cells(para.lines[-1])
    if rules.matched_header:
        return cells == columns
    return cells <= columns and para.has_pipe


def _table_cells(line: str) -> int:
    """How many cells a table header row has, split on pipes that are not escaped."""
    cells = _MD_TABLE_PIPE.split(line.strip(" \t").removeprefix("|"))
    return len(cells) - (cells[-1] == "")


def _advance(line: str, at: int, column: int, columns: int) -> tuple[int, int]:
    """Skip ``columns`` columns of the spaces and tabs at ``line[at:]``, which starts at
    ``column``: the offset and column reached. A tab only partly skipped is not passed: the
    offset stays on it, the column inside it, and the rest of it reaches the same tab stop.
    Stops early where the spaces and tabs end."""
    end = column + columns
    while column < end and at < len(line) and line[at] in " \t":
        width = 1 if line[at] == " " else 4 - column % 4
        if column + width > end:
            return at, end
        column += width
        at += 1
    return at, column


def _from_column(line: str, at: int, column: int) -> str:
    """``line[at:]``, which starts at ``column``, with its leading spaces and tabs as spaces,
    each tab as wide as it is where it stands: the rest of a line as its container reads it."""
    lead = _past_blanks(line, at)
    if lead == at:
        return line[at:]
    return " " * _indent(line, column, at=at) + line[lead:]


def _quote_marker(line: str, at: int, column: int) -> tuple[int, int] | None:
    """Where a block quote's content starts when ``line[at:]`` (at ``column``) starts with
    its marker: past the ``>`` and one column of a space or tab after it, as ``_advance``
    gives it; ``None`` without a marker."""
    indent = _indent(line, column, at=at)
    marker = _past_blanks(line, at)
    if indent >= 4 or line[marker : marker + 1] != ">":
        return None
    return _advance(line, marker + 1, column + indent + 1, 1)


def _indent(line: str, start: int = 0, *, at: int = 0) -> int:
    """The width of the spaces and tabs ``line[at:]`` starts with, ``line[at:]`` starting at
    column ``start``; a tab reaches the next multiple of 4."""
    width = start
    while at < len(line) and line[at] in " \t":
        width += 1 if line[at] == " " else 4 - width % 4
        at += 1
    return width - start


def _past_spaces(line: str, at: int) -> int:
    """The offset past the spaces at ``line[at:]``."""
    while line[at : at + 1] == " ":
        at += 1
    return at


def mask_html_comments(text: str) -> str:
    """``text`` with every HTML comment blanked out, newlines and offsets kept."""
    return _HTML_COMMENT.sub(lambda m: re.sub(r"[^\n]", " ", m.group(0)), text)


def strip_html_comments(fragment: str) -> str:
    """``fragment`` without its HTML comments."""
    return _HTML_COMMENT.sub("", fragment)


def _heading_text(source: str, rules: MarkdownRules) -> str:
    """Markdown heading text as BookStack shows it: a code span as its content, an escaped
    character as itself, an autolink as its address, raw HTML left out and entities decoded.
    Other inline markup, such as emphasis or a link, stays as it is written.

    Runs of ASCII whitespace and no-break spaces show as one space, but in a code span,
    whose spaces BookStack shows as they are (a no-break space as a space). Other spaces
    show as they are, as BookStack's navigation shows them."""
    last: dict[str, int] = {}  # where each terminator of raw HTML last occurs
    runs: dict[int, list[int]] = {}  # where the runs of backticks of each length start
    for run in _MD_BACKTICKS.finditer(source):
        runs.setdefault(run.end() - run.start(), []).append(run.start())
    parts: list[str] = []
    pieces: list[str] = []  # what shows since the last code span
    copied = at = 0
    while (found := _MD_INLINE.search(source, at)) is not None:
        start = found.start()
        shown, at = _inline(source, start, rules, last, runs)
        if shown is None:
            continue
        pieces.append(source[copied:start])
        if source[start] == "`":
            parts += [_MD_SPACES.sub(" ", "".join(pieces)), shown.replace("\xa0", " ")]
            pieces = []
        else:
            pieces.append(shown)
        copied = at
    pieces.append(source[copied:])
    parts.append(_MD_SPACES.sub(" ", "".join(pieces)))
    return "".join(parts).strip(_MD_TRIMMED)


def _inline(
    source: str,
    start: int,
    rules: MarkdownRules,
    last: dict[str, int],
    runs: dict[int, list[int]],
) -> tuple[str | None, int]:
    """What the backslash, backtick, ``<`` or ``&`` at ``source[start]`` starts shows, and
    where it ends; ``None`` when it is text as it is."""
    char = source[start]
    if char == "\\":
        escaped = source[start + 1 : start + 2]
        if escaped and escaped in _MD_ESCAPABLE_CHARS + "\n":  # a line break: a hard break
            return escaped, start + 2
        return None, start + 1
    if char == "`":
        opener = start
        while source[opener : opener + 1] == "`":
            opener += 1
        # The code span ends at the next run of as many backticks; without one they are text.
        width = opener - start
        later = runs.get(width, [])
        index = bisect.bisect_left(later, opener)
        if index == len(later):
            return None, opener
        return _code_span_text(source[opener : later[index]]), later[index] + width
    if char == "<":
        if link := _MD_AUTOLINK.match(source, start):
            return link.group(1), link.end()
        tag = _MD_INLINE_TAGS[rules.any_case_tags]
        if (raw := _raw_html(source, start, tag, last)) is not None:
            end, shown = raw
            return shown, end
        return None, start + 1
    if entity := _MD_ENTITY.match(source, start):
        return _entity_text(entity.group(), rules), entity.end()
    return None, start + 1


def _entity_text(entity: str, rules: MarkdownRules) -> str:
    """What a character reference shows: league/commonmark decodes a named one only when
    HTML5 knows its whole name, and a numeric one as its character or U+FFFD; libxml2 then
    drops a character XML does not allow."""
    if entity[1] != "#":
        return _MD_NAMED.get(entity[1:], entity)
    digits = entity[2:-1]
    code = int(digits[1:], 16) if digits[0] in "xX" else int(digits)
    if 0xD800 <= code <= 0xDFFF:
        # Before 2.10.9 league/commonmark writes a surrogate as bytes that are no UTF-8.
        return "\ufffd" if rules.astral_references else ""
    if not 0 < code <= (0x10FFFF if rules.astral_references else 0x2FFFF):
        if code == 0 and len(digits) > 1 and digits[0] not in "xX" and not rules.astral_references:
            return " "  # NUL ("&#00;"), which libxml2 reads as a space
        return "\ufffd"
    if (code < 0x20 and code not in (0x9, 0xA, 0xD)) or code in (0xFFFE, 0xFFFF):
        return ""
    return chr(code)


def _code_span_text(content: str) -> str:
    """A code span's content as it shows: a line ending as a space, and one space off each
    end when both ends have one and it is not all spaces."""
    content = content.replace("\n", " ")
    if len(content) > 2 and content[0] == content[-1] == " " and content.strip(" "):
        return content[1:-1]
    return content


def _raw_html(
    text: str, start: int, tag: re.Pattern[str], last: dict[str, int]
) -> tuple[int, str] | None:
    """Where raw HTML starting at the "<" at ``text[start]`` ends, and the text of it a
    browser shows; ``None`` when no raw HTML starts there.

    A comment, processing instruction, declaration or CDATA section runs to its terminator.
    ``last`` keeps where each terminator last occurs, so an opener with none after it is
    turned down at once; one with a terminator after it ends there, and is passed.
    """
    if text.startswith("<!-->", start):
        return start + 5, ""
    if text.startswith("<!--->", start):
        return start + 6, ""
    if text.startswith("<!--", start):
        after, terminator = start + 4, "-->"
    elif text.startswith("<?", start):
        after, terminator = start + 2, "?>"
    elif text.startswith("<![CDATA[", start):
        after, terminator = start + 9, "]]>"
    elif text.startswith("<!", start):
        letter = text[start + 2 : start + 3]
        if not (letter.isascii() and letter.isalpha()):
            return None
        after, terminator = start + 3, ">"  # a declaration
    else:
        found = tag.match(text, start)
        return None if found is None else (found.end(), "")
    if terminator not in last:
        last[terminator] = text.rfind(terminator)
    if last[terminator] < after:
        return None
    end = text.find(terminator, after) + len(terminator)
    if terminator in ("-->", ">"):
        return end, ""
    # In HTML a browser ends a processing instruction or CDATA section at its first ">",
    # and reads the rest as HTML: its tags are not shown, its text is.
    return end, references_decoded(without_tags(text[text.find(">", start) + 1 : end]))


def _html_headings(text: str) -> list[_RawHeading]:
    found: list[_RawHeading] = []
    # Blank out comments, keeping offsets, so a commented-out heading is not matched.
    masked = mask_html_comments(text)
    for match in _HTML_HEADING.finditer(masked):
        id_match = _HTML_ID.search(match.group(2))
        anchor = next((g for g in id_match.groups() if g is not None), None) if id_match else None
        title = strip_html_comments(text[match.start(3) : match.end(3)])
        found.append(
            (int(match.group(1)), plain_text(title), anchor, match.start(), match.end(), ())
        )
    return found
