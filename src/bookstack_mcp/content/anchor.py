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


@dataclass(frozen=True)
class Element:
    """An element with an id: its text content is `PageText.text[start:end]`.

    `before_include` is false for an element that holds the page's first include tag or comes
    after it in the document.
    """

    id: str
    start: int
    end: int
    depth: int
    before_include: bool = True


class _Builder(HTMLParser):
    """Collects the text content of an HTML fragment and the span of each element with an id."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.length = 0
        # [id, start, end, depth, before_include]; ends are filled in on close
        self.elements: list[list[Any]] = []
        self._stack: list[tuple[str, int | None]] = []  # tag, index in elements
        self._skip_newline = False
        self._inert = 0  # depth inside <template>, whose content is not part of the text
        self.include_at: int | None = None  # text offset of the first include tag
        self._tail = ""  # the text's last characters, for a tag split between data chunks
        self._inert_tail = ""

    def add_text(self, text: str) -> None:
        self.parts.append(text)
        self.length += len(text)

    def _pop(self) -> None:
        tag, index = self._stack.pop()
        if tag == "template":
            self._inert -= 1
        if index is not None:
            self.elements[index][2] = self.length

    def _pop_to(self, tags: frozenset[str], stop: frozenset[str]) -> None:
        """Close the innermost open element named in `tags`, unless one in `stop` comes first."""
        for position in range(len(self._stack) - 1, -1, -1):
            name = self._stack[position][0]
            if name in tags:
                while len(self._stack) > position:
                    self._pop()
                return
            if name in stop:
                return

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._skip_newline = False
        if tag in _GROUPS:
            self._pop_to(*_GROUPS[tag])
        if tag in _CLOSES_P:
            self._pop_to(frozenset({"p"}), _BUTTON_SCOPE)
        if tag in _HEADINGS and self._stack and self._stack[-1][0] in _HEADINGS:
            self._pop()
        element_id = next((value for name, value in attrs if name == "id"), None)
        index = None
        if element_id is not None and not self._inert:
            index = len(self.elements)
            before = self.include_at is None
            self.elements.append([element_id, self.length, self.length, len(self._stack), before])
        if tag in _VOID:
            return
        self._stack.append((tag, index))
        if tag == "template":
            if not self._inert:
                self._inert_tail = ""
            self._inert += 1
        self._skip_newline = tag in _SKIP_FIRST_NEWLINE

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.handle_starttag(tag, attrs)
        if tag not in _VOID:
            self.handle_endtag(tag)

    def handle_endtag(self, tag: str) -> None:
        self._skip_newline = False
        self._pop_to(frozenset({tag}), frozenset())

    def handle_data(self, data: str) -> None:
        if self._skip_newline and data.startswith("\n"):
            data = data[1:]
        self._skip_newline = False
        if self._inert:
            window = self._inert_tail + data
            if INCLUDE_MARK in window:
                self._include_found(self.length)
            self._inert_tail = window[-2:]
        else:
            window = self._tail + data
            if INCLUDE_MARK in window:
                self._include_found(self.length - len(self._tail) + window.index(INCLUDE_MARK))
            self._tail = window[-2:]
            self.add_text(data)

    def _include_found(self, at: int) -> None:
        """The first include tag, at text offset `at` (a template's, for one inside it)."""
        if self.include_at is not None:
            return
        self.include_at = at
        for _, index in self._stack:  # the elements around it hold it
            if index is not None:
                self.elements[index][4] = False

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
    which BookStack resolves all the same) where the template is. `limit`, when set, is where
    anchors must end: only elements that end there at the latest and close before the first
    include tag (`Element.before_include`) can be anchored to.

    `rendered`, set for a page read from its stored source, is the page as rendered. An element
    above `limit` counts only if the rendered element with its id holds the same text:
    BookStack's content filters remove some elements (buttons, form fields, scripts,
    `javascript:` links) and repair invalid HTML, which changes the text the page view hashes.
    That rendered element is always the page's own: content an include adds comes after it, and
    BookStack renames an included element whose id an earlier element has.
    """

    text: str
    elements: tuple[Element, ...]
    content_start: int
    limit: int | None = None
    first_include: int | None = None
    rendered: PageText | None = None

    @classmethod
    def parse(cls, html: str, *, title: str = "") -> PageText:
        builder = _Builder()
        builder.elements.append([TITLE_ID, 0, len(title), 0, True])
        builder.add_text(title + "\n")
        content_start = builder.length
        # The HTML parser reads every CR LF and lone CR as LF before anything else.
        builder.feed(html.replace("\r\n", "\n").replace("\r", "\n"))
        builder.finish()
        elements = tuple(Element(*e) for e in builder.elements)
        text = "".join(builder.parts)
        return cls(text, elements, content_start, first_include=builder.include_at)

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

    @cached_property
    def _rendered_as_stored(self) -> dict[Element, bool]:
        return {}

    def renders_as_stored(self, element: Element) -> bool:
        """For an element above `limit`: whether the rendered page shows its text unchanged.

        Never compares an element below `limit`, whose id may be on included content.
        """
        if self.rendered is None:
            return True
        if not self.above_limit(element):
            return False
        if element not in self._rendered_as_stored:
            shown = self.rendered.by_id(element.id)
            self._rendered_as_stored[element] = shown is not None and self.rendered.element_text(
                shown
            ) == self.element_text(element)
        return self._rendered_as_stored[element]

    def anchorable(self, element: Element) -> bool:
        """Whether a new anchor may lead to `element`."""
        return (
            self.refers_to(element)
            and self.above_limit(element)
            and self.renders_as_stored(element)
        )


def anchor_text(page: Mapping[str, Any], *, scoped: bool) -> PageText:
    """The text to anchor quotes in, and resolve anchors against, for a page from the API.

    Without a scope: the rendered `html`, as the page view shows it.

    With a scope, the rendered `html` may hold pages outside the scope, which BookStack pulls
    in through page includes (`{{@id}}`) as the API user. A page whose stored source
    (`raw_html`, and `markdown` for a markdown page) has no include tag anywhere, entities
    decoded, renders nothing but its own content, so its rendered `html` is used. Otherwise only
    the stored source is used, which holds include tags as written, never the included content:
    quotes are found in, and anchors resolved against, the page's own text only, and new
    anchors must end before the first include tag. Content up to there renders unchanged, while
    anything after it can move or change ids with the included content. A tag the parse does
    not place (one in a comment or an attribute) puts the limit at the content's start.
    """
    title = str(page.get("name") or "")
    if scoped:
        raw = page.get("raw_html")
        if not isinstance(raw, str) or _has_include_tag(raw, page.get("markdown")):
            stored = PageText.parse(raw if isinstance(raw, str) else "", title=title)
            first = stored.first_include
            limit = stored.content_start if first is None else max(first, stored.content_start)
            rendered = page.get("html") if isinstance(raw, str) else None
            shown = PageText.parse(rendered, title=title) if isinstance(rendered, str) else None
            return replace(stored, limit=limit, rendered=shown)
    rendered = page.get("html")
    return PageText.parse(rendered if isinstance(rendered, str) else "", title=title)


def _has_include_tag(raw_html: str, markdown: object) -> bool:
    """Whether the stored source holds `{{@` anywhere, entities decoded and NULs dropped.

    Wider than what BookStack resolves (it looks in text nodes only), so it errs towards
    treating a page as one with includes.
    """
    sources = [raw_html, markdown] if isinstance(markdown, str) else [raw_html]
    return any(INCLUDE_MARK in unescape(source).replace("\0", "") for source in sources)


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
    around = [e for e in containing if page.anchorable(e)]
    if not around:
        if any(
            page.refers_to(e) and page.above_limit(e) and not page.renders_as_stored(e)
            for e in containing
        ):
            raise AnchorError(
                "The quote is in a part of the page that BookStack shows differently from its "
                "stored source: it removes buttons, form fields, scripts and javascript: links "
                "and repairs invalid HTML. With BOOKSTACK_MCP_SCOPE set, a page with includes "
                "is anchored by its stored source, so an anchor there would show as outdated at "
                "once; quote another passage, or leave out quote."
            )
        if not all(page.above_limit(e) for e in containing):
            raise AnchorError(
                "The quote is not above the page's first page include ({{@...}}). With "
                "BOOKSTACK_MCP_SCOPE set, a comment on a page with includes can only be anchored "
                "to text above the include, outside the paragraph holding it; quote a passage "
                "from there, or leave out quote."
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
      it is shown differently from its stored source (see `PageText.rendered`).
    - `resolved`: the quote is the text in the ref's range, or the whole element's text when the
      ref has no range; whitespace runs become single spaces, and long quotes are cut.
    """
    element_id, _, rest = content_ref.partition(":")
    ref_hash, _, spec = rest.partition(":")
    spec = spec.partition(":")[0]
    element = page.by_id(element_id)
    if element is None:
        return Resolved("missing")
    if page.element_hash(element) != ref_hash or (
        page.above_limit(element) and not page.renders_as_stored(element)
    ):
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
