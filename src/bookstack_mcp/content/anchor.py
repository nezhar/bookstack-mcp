"""Comment anchors: the `content_ref` BookStack's page view makes for a quoted passage.

In BookStack's page view a reader selects text and comments on it
(`resources/js/components/pointer.ts`). The comment's `content_ref` is
`<element id>:<hash>:<start>-<end>`:

- the element is the innermost one around the selection whose id starts with `bkmrk`;
- `hash` is `cyrb53` (`resources/js/services/util.ts`) of the element's text content with every
  run of two or more whitespace characters deleted (`hashElement`, `resources/js/services/dom.ts`);
- `start` and `end` are the selection's offsets in the element's text content, counted in
  UTF-16 code units as JavaScript counts them (`normalizeNodeTextOffsetToParent`).

BookStack stores a ref only if it matches `^bkmrk-(.*?):\\d+:(\\d*-\\d*)?$` (`CommentRepo::create`),
in a 255-character column. The page view finds the element with `document.getElementById`, so the
first element with an id wins, and marks the comment outdated when the hash no longer matches
(`page-comment-reference.ts`). Above the content it shows the page name as
`<h1 id="bkmrk-page-title">` (`pages/parts/page-display.blade.php`), so the name can be quoted too.

`PageText.parse` reads HTML into its text content and the span of every element with an id,
following the HTML parsing rules that change which text an element holds (void elements, a block
closing an open paragraph, the newline after `<pre>`).
"""

from __future__ import annotations

import re
import sys
from array import array
from bisect import bisect_right
from collections.abc import Mapping
from dataclasses import dataclass, replace
from functools import cached_property
from html import unescape
from html.parser import HTMLParser
from typing import Any, Literal

from bookstack_mcp.content.includes import may_hold_include_tag

__all__ = [
    "JS_WHITESPACE",
    "MAX_REF_LENGTH",
    "TITLE_ID",
    "Anchor",
    "AnchorError",
    "Element",
    "PageText",
    "QuoteStatus",
    "Resolved",
    "anchor_text",
    "cyrb53",
    "find_anchor",
    "hash_text",
    "resolve",
    "utf16_len",
]

JS_WHITESPACE = "\t\n\v\f\r \u00a0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000\ufeff"
"""The characters JavaScript's `\\s` matches, as a regex character class body. Python's `\\s`
differs (it adds U+001C to U+001F and U+0085 and lacks U+FEFF)."""

TITLE_ID = "bkmrk-page-title"
"""The id of the page name's heading above the content in BookStack's page view."""

MAX_REF_LENGTH = 255
"""BookStack stores `content_ref` in a `varchar(255)` column."""

RESOLVED_QUOTE_MAX_CHARS = 500
"""Longest quote `resolve` returns; a longer anchored text is cut with an ellipsis."""

_WS_RUNS = re.compile(f"[{JS_WHITESPACE}]{{2,}}")
_WS_ANY = re.compile(f"[{JS_WHITESPACE}]+")
_STORED_REF = re.compile(r"bkmrk-(.*?):\d+:(\d*-\d*)?", re.ASCII)
_RANGE = re.compile(r"(\d+)-(\d+)", re.ASCII)
_M32 = 0xFFFFFFFF
INCLUDE_MARK = "{{@"
"""How every page include tag (`{{@id}}`, `{{@id#section}}`) starts."""


class AnchorError(Exception):
    """A quote that cannot become an anchor. The message says why and what to try instead."""


# -- hashing ---------------------------------------------------------------------------


def _imul(a: int, b: int) -> int:
    """JavaScript's `Math.imul` on unsigned 32-bit values: the product modulo 2**32."""
    return (a * b) & _M32


def _utf16_units(text: str) -> array[int]:
    units = array("H", text.encode("utf-16-le"))
    if sys.byteorder == "big":
        units.byteswap()
    return units


def cyrb53(text: str) -> str:
    """BookStack's `cyrb53(text)` (by bryc, public domain): a 53-bit hash as a decimal string.

    Runs over UTF-16 code units, as JavaScript's `charCodeAt` does, with 32-bit arithmetic.
    """
    h1, h2 = 0xDEADBEEF, 0x41C6CE57
    for unit in _utf16_units(text):  # _imul inlined: this loop is the hot path
        h1 = ((h1 ^ unit) * 2654435761) & _M32
        h2 = ((h2 ^ unit) * 1597334677) & _M32
    h1 = _imul(h1 ^ (h1 >> 16), 2246822507)
    h1 ^= _imul(h2 ^ (h2 >> 13), 3266489909)
    h2 = _imul(h2 ^ (h2 >> 16), 2246822507)
    h2 ^= _imul(h1 ^ (h1 >> 13), 3266489909)
    return str(4294967296 * (2097151 & h2) + h1)


def hash_text(text: str) -> str:
    """`hashElement` for an element with text content `text`: runs of two or more whitespace
    characters are deleted (not collapsed), then hashed with `cyrb53`."""
    return cyrb53(_WS_RUNS.sub("", text))


def utf16_len(text: str) -> int:
    """The length of `text` in UTF-16 code units, JavaScript's `text.length`."""
    return len(text.encode("utf-16-le")) // 2


# -- parsing ---------------------------------------------------------------------------

_VOID = frozenset(
    {"area", "base", "basefont", "bgsound", "br", "col", "embed", "frame", "hr", "img", "input"}
    | {"keygen", "link", "meta", "param", "source", "track", "wbr"}
)
_HEADINGS = frozenset({"h1", "h2", "h3", "h4", "h5", "h6"})
# Start tags that close an open <p> (HTML's "close a p element" in button scope).
_CLOSES_P = _HEADINGS | frozenset(
    {"address", "article", "aside", "blockquote", "center", "dd", "details", "dialog", "dir"}
    | {"div", "dl", "dt", "fieldset", "figcaption", "figure", "footer", "form", "header"}
    | {"hgroup", "hr", "li", "listing", "main", "menu", "nav", "ol", "p", "plaintext", "pre"}
    | {"search", "section", "summary", "table", "ul", "xmp"}
)
_BUTTON_SCOPE = frozenset(
    {"applet", "button", "caption", "html", "marquee", "object", "table", "td", "template", "th"}
)
# Start tags that close an open element of their group, up to the group's container.
_GROUPS: dict[str, tuple[frozenset[str], frozenset[str]]] = {
    "li": (frozenset({"li"}), frozenset({"ul", "ol", "menu"}) | _BUTTON_SCOPE),
    "dd": (frozenset({"dd", "dt"}), frozenset({"dl"}) | _BUTTON_SCOPE),
    "dt": (frozenset({"dd", "dt"}), frozenset({"dl"}) | _BUTTON_SCOPE),
}
# Their first newline is dropped by the HTML parser.
_SKIP_FIRST_NEWLINE = frozenset({"pre", "listing", "textarea"})

# What a page's stored source must keep to, under a scope, for the page view to show it as
# stored. BookStack renders a page by parsing it with libxml2, resolving its includes, running
# its content filters (APP_CONTENT_FILTERING) and HTMLPurifier, and the browser parses the
# result again. Content made of the elements below, nested as HTML allows, with no attribute
# that names a `javascript:`, `vbscript:` or `data:` URL, comes out of all of that unchanged.
_PHRASING = frozenset(
    {"a", "abbr", "b", "br", "cite", "code", "del", "dfn", "em", "i", "img", "input", "ins"}
    | {"kbd", "mark", "q", "s", "samp", "small", "span", "strong", "sub", "sup", "u", "var"}
    | {"wbr"}
)
_FLOW = (
    _PHRASING
    | _HEADINGS
    | frozenset({"blockquote", "div", "dl", "hr", "ol", "p", "pre", "table", "ul"})
)
_ROWS = frozenset({"tr"})
_CHILDREN: dict[str, frozenset[str]] = {
    **dict.fromkeys(_PHRASING | _HEADINGS | {"p", "pre", "dt"}, _PHRASING),
    **dict.fromkeys(("blockquote", "caption", "dd", "div", "li", "td", "th"), _FLOW),
    "ul": frozenset({"li"}),
    "ol": frozenset({"li"}),
    "dl": frozenset({"dt", "dd"}),
    "table": frozenset({"caption", "colgroup", "thead", "tfoot", "tbody", "tr"}),
    "colgroup": frozenset({"col"}),
    "thead": _ROWS,
    "tbody": _ROWS,
    "tfoot": _ROWS,
    "tr": frozenset({"td", "th"}),
}
# HTMLPurifier drops these when they hold none of the listed children, whitespace and all.
_REQUIRED: dict[str, frozenset[str]] = {
    "ul": frozenset({"li"}),
    "ol": frozenset({"li"}),
    "dl": frozenset({"dt", "dd"}),
    "thead": _ROWS,
    "tbody": _ROWS,
    "tfoot": _ROWS,
    "tr": frozenset({"td", "th"}),
}
# HTMLPurifier puts a table's parts in this order and drops a second caption.
_TABLE_ORDER = {"caption": 0, "colgroup": 1, "thead": 2, "tfoot": 3, "tbody": 4, "tr": 4}
_ONCE_IN_TABLE = frozenset({"caption", "thead", "tfoot"})
# Elements that hold no text but whitespace between their children.
_NO_TEXT = frozenset(_REQUIRED) | {"colgroup", "table"}
_BAD_URL = re.compile("javascript:|vbscript:|data:", re.IGNORECASE)
# Text HTMLPurifier or the browser changes: control characters (a CR becomes a LF),
# characters XML does not allow, and byte order marks, which HTMLPurifier drops when the
# page holds any of the others.
_ODD_TEXT = re.compile("[\x00-\x08\x0b-\x1f\x7f-\x9f\ud800-\udfff\ufdd0-\ufdef\ufeff\ufffe\uffff]")
_HTML_SPACE = re.compile("[ \t\n\r\x0c]*")
# Elements whose content parsers read differently (as text, or not at all).
_RAW_TEXT = frozenset(
    {"iframe", "noembed", "noframes", "noscript", "plaintext", "script", "style", "textarea"}
    | {"title", "xmp"}
)


class _Open:
    """An open element while parsing."""

    __slots__ = ("first", "index", "plain", "pres", "seen", "stage", "start", "tag", "valid")

    def __init__(
        self, tag: str, index: int | None, start: int, first: int, valid: bool, pres: int
    ) -> None:
        self.tag = tag
        self.index = index  # in _Builder.elements, for an element with an id
        self.start = start  # text offset
        self.first = first  # the number of elements recorded before it
        self.pres = pres  # the number of <pre> elements opened before it
        self.valid = valid  # allowed where it is, inside elements that are
        self.plain = valid  # ...and so far everything inside it is as well
        self.seen: set[str] = set()  # the tags of its children
        self.stage = 0  # for a table: the latest of its parts so far


@dataclass(frozen=True)
class Element:
    """An element with an id: its text content is `PageText.text[start:end]`.

    `before_include` is false for an element that holds the page's first include tag or comes
    after it in the document, and for every element in a paragraph that holds it. `plain` is
    true for an element that BookStack shows as stored (see `_PHRASING`): allowed where it is,
    holding only such elements, and closed by its own end tag. `code` is true for a `<pre>`, an
    element inside one and an element holding one: once the page view has loaded, it replaces
    every `<pre>` in the content with a code viewer (`highlight` in `resources/js/code`), which
    removes the elements inside and changes the text of those around it.
    """

    id: str
    start: int
    end: int
    depth: int
    before_include: bool = True
    plain: bool = True
    code: bool = False


class _Builder(HTMLParser):
    """Collects the text content of an HTML fragment and the span of each element with an id.

    With `stored`, for a page's stored source, it also tracks what the page view may show
    differently (`Element.plain`) and where the first include tag is (`include_at`); for
    rendered HTML it leaves that out, as nothing reads it there.
    """

    def __init__(self, *, stored: bool) -> None:
        super().__init__(convert_charrefs=True)
        self._stored = stored
        self.parts: list[str] = []
        self.length = 0
        # [id, start, end, depth, before_include, plain, code]; end, plain and code (for an
        # element holding a <pre>) are set on close
        self.elements: list[list[Any]] = []
        self._stack: list[_Open] = []
        # The stack positions of the open elements, by tag name, innermost last: finding the
        # one an end tag closes must not walk the stack, which can be thousands deep.
        self._open: dict[str, list[int]] = {}
        self._skip_newline = False
        self._inert = 0  # depth inside <template>, whose content is not part of the text
        self._pres = 0  # <pre> elements opened so far, outside templates
        self._in_pre = 0  # <pre> elements open now
        self.include_at: int | None = None  # text offset of the first include tag
        # Whether, before the first include tag, the parse had to repair the HTML or met
        # something parsers read differently, so that libxml2 may place the tag elsewhere.
        self.irregular = False
        self._tail = ""  # the text's last characters, for a tag split between data chunks
        self._inert_tail = ""
        self._links = 0  # open <a> elements
        self._captions = 0  # open <caption> elements, in which HTMLPurifier deletes tables
        # How many open elements, from the outermost, HTMLPurifier may close early.
        self._closed_early = 0
        self._names: set[str] = set()  # name attributes, and ids inside templates

    def add_text(self, text: str) -> None:
        self.parts.append(text)
        self.length += len(text)

    def _irregularity(self) -> None:
        if self._stored and self.include_at is None:
            self.irregular = True

    def _spoil(self) -> None:
        """The open element holds something BookStack does not show as stored."""
        if self._stack:
            self._stack[-1].plain = False

    def _push(self, node: _Open) -> None:
        self._open.setdefault(node.tag, []).append(len(self._stack))
        self._stack.append(node)

    def _pop(self, *, by_end_tag: bool = False) -> None:
        node = self._stack.pop()
        self._open[node.tag].pop()
        self._closed_early = min(self._closed_early, len(self._stack))
        if node.index is not None and self._pres > node.pres:
            self.elements[node.index][6] = True  # it holds a <pre>
        if node.tag == "template":
            self._inert -= 1
        elif node.tag == "pre" and not self._inert:
            self._in_pre -= 1
        elif node.tag == "a":
            self._links -= 1
        elif node.tag == "caption":
            self._captions -= 1
        if not self._stored:
            if node.index is not None:
                self.elements[node.index][2] = self.length
            return
        required = _REQUIRED.get(node.tag)
        plain = node.plain and by_end_tag and (required is None or bool(required & node.seen))
        if node.index is not None:
            self.elements[node.index][2] = self.length
            self.elements[node.index][5] = plain
        if not plain:
            self._spoil()

    def _innermost(self, tags: frozenset[str]) -> int:
        """The stack position of the innermost open element named in `tags`, or -1."""
        positions = [self._open[tag][-1] for tag in tags if self._open.get(tag)]
        return max(positions, default=-1)

    def _pop_to(self, tags: frozenset[str], stop: frozenset[str]) -> None:
        """Close the innermost open element named in `tags`, unless one in `stop` comes first."""
        position = self._innermost(tags)
        if position < 0 or self._innermost(stop) > position:
            return
        while len(self._stack) > position:
            self._pop()

    def _valid(self, tag: str, attrs: list[tuple[str, str | None]], element_id: str | None) -> bool:
        """Whether an element starting here, with these attributes, is shown as stored."""
        parent = self._stack[-1] if self._stack else None
        allowed = _FLOW if parent is None else _CHILDREN.get(parent.tag, frozenset())
        if tag not in allowed and parent is not None:
            # HTMLPurifier closes the open elements up to one that allows the tag: what
            # follows in them moves out (MakeWellFormed).
            self._closed_early = len(self._stack)
        if self._inert or self._closed_early or (parent is not None and not parent.valid):
            return False
        if (
            tag not in allowed
            or (tag == "a" and self._links)
            or (tag == "table" and self._captions)
        ):
            return False
        if parent is not None:
            again = tag in parent.seen
            parent.seen.add(tag)
            if parent.tag == "table":
                stage = _TABLE_ORDER[tag]
                if stage < parent.stage or (again and tag in _ONCE_IN_TABLE):
                    parent.plain = False
                    return False
                parent.stage = stage
        if tag in _VOID:
            return True  # without text, so what filters remove of it does not matter
        if element_id is not None and _ODD_TEXT.search(element_id):
            return False  # HTMLPurifier strips those characters from the id too
        return element_id not in self._names and not any(
            name == "srcdoc" or (value and _BAD_URL.search(value)) for name, value in attrs
        )

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._skip_newline = False
        depth = len(self._stack)
        if tag in _GROUPS:
            self._pop_to(*_GROUPS[tag])
        if tag in _CLOSES_P:
            self._pop_to(frozenset({"p"}), _BUTTON_SCOPE)
        if tag in _HEADINGS and self._stack and self._stack[-1].tag in _HEADINGS:
            self._pop()
        element_id = next((value for name, value in attrs if name == "id"), None)
        valid = True
        if self._stored:
            # A <meta> may name a charset, which libxml2 2.9 reads the rest of the page in.
            if len(self._stack) < depth or tag in _RAW_TEXT or tag == "meta":
                self._irregularity()
            valid = self._valid(tag, attrs, element_id)
            if self._inert and element_id is not None:
                self._names.add(element_id)
            self._names.update(value for name, value in attrs if name == "name" and value)
        index = None
        if element_id is not None and not self._inert:
            index = len(self.elements)
            before = self.include_at is None
            code = self._in_pre > 0 or tag == "pre"
            self.elements.append(
                [element_id, self.length, self.length, len(self._stack), before, valid, code]
            )
        if tag in _VOID:
            if not valid:
                self._spoil()
            return
        first = len(self.elements) if index is None else index
        self._push(_Open(tag, index, self.length, first, valid, self._pres))
        if tag == "template":
            if not self._inert:
                self._inert_tail = ""
            self._inert += 1
        elif tag == "pre" and not self._inert:
            self._pres += 1
            self._in_pre += 1
        elif tag == "a":
            self._links += 1
        elif tag == "caption":
            self._captions += 1
        self._skip_newline = tag in _SKIP_FIRST_NEWLINE

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.handle_starttag(tag, attrs)
        if tag not in _VOID:
            self.handle_endtag(tag)

    def handle_endtag(self, tag: str) -> None:
        self._skip_newline = False
        positions = self._open.get(tag)
        if not positions:
            self._irregularity()  # an end tag without its element
            return
        position = positions[-1]
        if position < len(self._stack) - 1:
            self._irregularity()  # it closes elements inside it too
        while len(self._stack) > position + 1:
            self._pop()
        self._pop(by_end_tag=True)

    def _not_text(self) -> None:
        """A comment, declaration or processing instruction: parsers differ on odd ones."""
        if self._stored:
            self._irregularity()
            self._spoil()

    def handle_comment(self, data: str) -> None:
        self._not_text()

    def handle_decl(self, decl: str) -> None:
        self._not_text()

    def handle_pi(self, data: str) -> None:
        self._not_text()

    def unknown_decl(self, data: str) -> None:
        self._not_text()

    def handle_data(self, data: str) -> None:
        if self._skip_newline and data.startswith("\n"):
            data = data[1:]
        self._skip_newline = False
        if self._stored:
            self._check_data(data)
        if not self._inert:
            self.add_text(data)

    def _check_data(self, data: str) -> None:
        """Look for the first include tag in text, and spoil the element holding odd text."""
        if self._inert:
            window = self._inert_tail + data
            if INCLUDE_MARK in window:
                self._include_found(self.length)
            self._inert_tail = window[-2:]
            return
        window = self._tail + data
        if INCLUDE_MARK in window:
            self._include_found(self.length - len(self._tail) + window.index(INCLUDE_MARK))
        self._tail = window[-2:]
        if self._stack and (
            _ODD_TEXT.search(data)
            or (self._stack[-1].tag in _NO_TEXT and not _HTML_SPACE.fullmatch(data))
        ):
            self._spoil()

    def _include_found(self, at: int) -> None:
        """The first include tag, at text offset `at` (a template's, for one inside it)."""
        if self.include_at is not None:
            return
        self.include_at = at
        for node in self._stack:  # the elements around it hold it
            if node.index is not None:
                self.elements[node.index][4] = False
        # PageIncludeParser moves a tag nested deeper inside a <p> to before or after it
        # (moveTagNodeToBesideParent): nothing in the <p> is above the include. A <p> can hold
        # another (through a <template> or <button>), and a later tag in the outer one moves
        # before that: the outermost <p> counts.
        for node in self._stack:
            if node.tag == "p":
                self.include_at = min(at, node.start)
                for element in self.elements[node.first :]:
                    element[4] = False
                break

    def finish(self) -> None:
        self.close()
        while self._stack:
            self._pop()


@dataclass(frozen=True)
class PageText:
    """A page's text content as BookStack's page view shows it, with its elements' spans.

    `text` starts with the page name (the `bkmrk-page-title` heading), then a newline, then the
    content from `content_start` on. `first_include` is where the first page include tag is:
    its offset in `text`, or for a tag inside a `<template>` (whose content is not text, but
    which BookStack resolves all the same) where the template is, or for a tag inside a `<p>`
    where the `<p>` starts. It is `content_start` when the HTML before the tag is irregular
    (see `_Builder.irregular`), as libxml2 may then put the tag elsewhere.

    `limit` is set for a page read from its stored source. Anchors must then end there at the
    latest, in elements that close before the first include tag (`Element.before_include`) and
    that BookStack shows as stored (`Element.plain`). `parse` works both out only with `stored`
    (the default); for rendered HTML (`stored=False`) every element is plain and before any
    include, and `first_include` is None.
    """

    text: str
    elements: tuple[Element, ...]
    content_start: int
    limit: int | None = None
    first_include: int | None = None

    @classmethod
    def parse(cls, html: str, *, title: str = "", stored: bool = True) -> PageText:
        builder = _Builder(stored=stored)
        builder.elements.append([TITLE_ID, 0, len(title), 0, True, True, False])
        builder.add_text(title + "\n")
        content_start = builder.length
        # The HTML parser reads every CR LF and lone CR as LF before anything else.
        builder.feed(html.replace("\r\n", "\n").replace("\r", "\n"))
        builder.finish()
        first_include = builder.include_at
        if builder.irregular and first_include is not None:
            first_include = content_start
            for element in builder.elements[1:]:
                element[4] = False
        elements = tuple(Element(*e) for e in builder.elements)
        text = "".join(builder.parts)
        return cls(text, elements, content_start, first_include=first_include)

    def element_text(self, element: Element) -> str:
        return self.text[element.start : element.end]

    @cached_property
    def _first_by_id(self) -> dict[str, Element]:
        first: dict[str, Element] = {}
        for element in self.elements:
            first.setdefault(element.id, element)
        return first

    def by_id(self, element_id: str) -> Element | None:
        """The first element with this id, as `document.getElementById` finds it."""
        return self._first_by_id.get(element_id)

    @cached_property
    def _hashes(self) -> dict[Element, str]:
        return {}

    def element_hash(self, element: Element) -> str:
        """`hash_text` of the element's text, worked out once per element."""
        if element not in self._hashes:
            self._hashes[element] = hash_text(self.element_text(element))
        return self._hashes[element]

    @cached_property
    def _folded(self) -> tuple[str, list[int], list[int]]:
        """`text` with every whitespace run as one space, and how to map offsets back: from
        folded offset `cuts[i]` on, the original offset is `shifts[i]` larger."""
        cuts: list[int] = []
        shifts: list[int] = []
        removed = 0
        for run in _WS_RUNS.finditer(self.text):
            removed += run.end() - run.start() - 1
            cuts.append(run.end() - removed)
            shifts.append(removed)
        return _WS_ANY.sub(" ", self.text), cuts, shifts

    def find_all(self, quote: str, most: int) -> list[tuple[int, int]]:
        """Up to `most` spans of `text` that read as `quote`, where each whitespace run in the
        quote matches any whitespace run, overlapping ones included. Linear in the text."""
        needle = " ".join(word for word in _WS_ANY.split(quote) if word)
        if not needle:
            return []
        folded, cuts, shifts = self._folded

        def original(offset: int) -> int:
            at = bisect_right(cuts, offset) - 1
            return offset + (shifts[at] if at >= 0 else 0)

        spans: list[tuple[int, int]] = []
        at = folded.find(needle)
        while at >= 0 and len(spans) < most:
            spans.append((original(at), original(at + len(needle) - 1) + 1))
            at = folded.find(needle, at + 1)
        return spans

    def refers_to(self, element: Element) -> bool:
        """Whether a ref with `element`'s id would be stored by BookStack and lead back to it."""
        return (
            element.id.startswith("bkmrk-")
            and ":" not in element.id
            and _WS_ANY.search(element.id) is None
            and self.by_id(element.id) is element
        )

    def above_limit(self, element: Element) -> bool:
        return self.limit is None or (element.end <= self.limit and element.before_include)

    def shown_as_stored(self, element: Element) -> bool:
        """Whether the page view shows `element`'s text as this page text has it: always for
        rendered html; for a stored source (`limit` set), when the element is plain."""
        return self.limit is None or element.plain

    def anchorable(self, element: Element) -> bool:
        """Whether a new anchor may lead to `element`."""
        return (
            self.refers_to(element) and self.above_limit(element) and self.shown_as_stored(element)
        )


def anchor_text(page: Mapping[str, Any], *, scoped: bool) -> PageText:
    """The text to anchor quotes in, and resolve anchors against, for a page from the API.

    Without a scope: the rendered `html`, as the page view shows it.

    With a scope, the rendered `html` may hold pages outside the scope, which BookStack pulls
    in through page includes (`{{@id}}`) as the API user. A page whose stored source
    (`raw_html`, and `markdown` for a markdown page) cannot hold an include renders nothing but
    its own content, so its rendered `html` is used. Otherwise only the stored source is used,
    which holds include tags as written, never the included content: quotes are found in, and
    anchors resolved against, the page's own text only, and nothing depends on the rendered
    `html`. New anchors must end before the first include tag, outside the outermost
    paragraph holding it, in content BookStack shows as stored (`Element.plain`): content
    there renders unchanged, while anything after it can move or change ids with the included
    content. A tag the parse does not place (one in a comment or an attribute), or a page that
    may hold an include the parse cannot see, puts the limit at the content's start.
    """
    title = str(page.get("name") or "")
    if scoped:
        raw = page.get("raw_html")
        if not isinstance(raw, str) or _has_include_tag(raw, page.get("markdown")):
            stored = PageText.parse(raw if isinstance(raw, str) else "", title=title)
            first = stored.first_include
            limit = stored.content_start if first is None else max(first, stored.content_start)
            return replace(stored, limit=limit)
    rendered = page.get("html")
    return PageText.parse(rendered if isinstance(rendered, str) else "", title=title, stored=False)


def _has_include_tag(raw_html: str, markdown: object) -> bool:
    """Whether the stored source may hold an include: `{{@` anywhere, entities decoded and NULs
    dropped, or what `may_hold_include_tag` cannot rule out, such as `{{` and `@` with markup
    between them, or a `<meta>` naming a charset (libxml2 2.9 reads the rest of the page in that
    charset when BookStack renders it, where `+AHsAewBA-` is `{{@` in UTF-7, while 2.13 saves
    such a page as written). Braces without an `@` after them, as in `{{ name }}`, do not count.

    Wider than what BookStack resolves (it looks in text nodes only), so it errs towards
    treating a page as one with includes.
    """
    sources = [raw_html, markdown] if isinstance(markdown, str) else [raw_html]
    return any(
        INCLUDE_MARK in unescape(source).replace("\0", "") or may_hold_include_tag(source)
        for source in sources
    )


# -- anchoring -------------------------------------------------------------------------


@dataclass(frozen=True)
class Anchor:
    """Where a quote was found: the element, the ref to store and the exact page text."""

    element_id: str
    content_ref: str
    text: str


def find_anchor(page: PageText, quote: str) -> Anchor:
    """The anchor for the one place `quote` appears in `page`.

    Whitespace in the quote matches any run of whitespace in the page. The quote must appear
    exactly once; the anchor is the innermost element around it that a ref can lead to.
    """
    if _WS_ANY.fullmatch(quote) or not quote:
        raise AnchorError("The quote is empty: give a passage of the page's text.")
    matches = page.find_all(quote, 100)
    if not matches:
        raise AnchorError(
            "The quote does not appear in the page. Quote the page's text exactly as it reads, "
            "without markdown formatting, from within one paragraph, heading, list item or "
            "table cell; read_page shows the text."
        )
    if len(matches) > 1:
        times = f"{len(matches)}" if len(matches) < 100 else "100 or more"
        raise AnchorError(
            f"The quote appears {times} times in the page. Give a longer quote that appears "
            "only once."
        )
    start, end = matches[0]
    containing = [e for e in page.elements if e.start <= start and end <= e.end]
    anchorable = [e for e in containing if page.anchorable(e)]
    around = [e for e in anchorable if not e.code]
    if anchorable and not around:
        raise AnchorError(
            "The quote is in a code block (<pre>), or in a part of the page that holds one: "
            "BookStack's page view replaces code blocks with a code viewer once it has loaded, "
            "so an anchor there would show as outdated. Quote a passage outside code blocks, "
            "or leave out quote."
        )
    if not around:
        if any(
            page.refers_to(e) and page.above_limit(e) and not page.shown_as_stored(e)
            for e in containing
        ):
            raise AnchorError(
                "The quote is in a part of the page that BookStack shows differently from its "
                "stored source, or may: it removes buttons, form fields, scripts and javascript: "
                "links, and rearranges HTML it does not allow. While this server has a grant, "
                "a page with includes is anchored by its stored source, and only in paragraphs, "
                "headings, lists, tables and the like that BookStack shows as stored; quote "
                "another passage, or leave out quote."
            )
        if not all(page.above_limit(e) for e in containing):
            if page.first_include is None:
                raise AnchorError(
                    "While this server has a grant, only the title of this page can be quoted: "
                    "its stored source may include another page where this server cannot tell, "
                    "as it shows {{@ (how an include tag starts) outside the page's text or in "
                    "another form, or has a <meta> naming a charset, in which BookStack may read "
                    "one. Quote the title, or leave out quote."
                )
            raise AnchorError(
                "The quote is not above the page's first page include ({{@...}}). While "
                "this server has a grant, a comment on a page with includes can only be anchored "
                "to text above the include, outside the paragraph holding it, and only when the "
                "HTML up to the include is regular: no comments, scripts or <meta> tags, and "
                "every element closed by its own end tag. Quote a passage from there, or leave "
                "out quote."
            )
        raise AnchorError(
            "The quote is not inside one paragraph, heading, list item or table cell that a "
            "comment can be anchored to. Quote a passage from within one of them, or leave out "
            "quote."
        )
    element = max(around, key=lambda e: e.depth)
    offset = utf16_len(page.text[element.start : start])
    ref = (
        f"{element.id}:{page.element_hash(element)}:"
        f"{offset}-{offset + utf16_len(page.text[start:end])}"
    )
    if len(ref) > MAX_REF_LENGTH or _STORED_REF.fullmatch(ref) is None:
        raise AnchorError(
            "The quote is in an element whose id is too long for BookStack to store an anchor. "
            "Quote a passage elsewhere, or leave out quote."
        )
    return Anchor(element.id, ref, page.text[start:end])


# -- resolving -------------------------------------------------------------------------

QuoteStatus = Literal["resolved", "outdated", "missing"]


@dataclass(frozen=True)
class Resolved:
    status: QuoteStatus
    quote: str | None = None


def _range(spec: str, length: int) -> tuple[int, int] | None:
    """`start-end` as the page view reads it; None (the whole element) without a usable range."""
    match = _RANGE.fullmatch(spec)
    if match is None:
        return None
    start, end = int(match[1]), int(match[2])
    return (start, end) if start < end <= length else None


def resolve(page: PageText, content_ref: str) -> Resolved:
    """The text a stored `content_ref` points at, as the page view finds it.

    - `missing`: no element has the ref's id.
    - `outdated`: the element's text changed since the comment was made (its hash differs), or
      for a stored source, the page view may show it differently (`PageText.shown_as_stored`).
    - `resolved`: the quote is the text in the ref's range, or the whole element's text when the
      ref has no range; whitespace runs become single spaces, and long quotes are cut.
    """
    element_id, _, rest = content_ref.partition(":")
    ref_hash, _, spec = rest.partition(":")
    spec = spec.partition(":")[0]
    element = page.by_id(element_id)
    if element is None:
        return Resolved("missing")
    if page.element_hash(element) != ref_hash or not page.shown_as_stored(element):
        return Resolved("outdated")
    text = page.element_text(element)
    units = text.encode("utf-16-le")
    span = _range(spec, len(units) // 2)
    if span is not None:
        text = units[span[0] * 2 : span[1] * 2].decode("utf-16-le", errors="replace")
    return Resolved("resolved", _quoted(text))


def _quoted(text: str) -> str:
    """`text` with whitespace runs as single spaces, trimmed and cut to
    `RESOLVED_QUOTE_MAX_CHARS`. Reads only as much of a long text as the cut keeps."""
    size = RESOLVED_QUOTE_MAX_CHARS * 4
    while True:
        quote = _WS_ANY.sub(" ", text[:size]).strip()
        if len(quote) > RESOLVED_QUOTE_MAX_CHARS:
            return quote[: RESOLVED_QUOTE_MAX_CHARS - 1].rstrip() + "…"
        if size >= len(text):
            return quote
        size *= 4
