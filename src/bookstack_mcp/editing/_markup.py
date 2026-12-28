"""HTML compared the way BookStack stores it.

BookStack saves HTML through libxml2's HTML parser (PHP's ``DOMDocument``): it gives
top-level elements, headings and elements with an id a ``bkmrk-`` id, points in-page links
at the new ids, swaps embedded ``data:image`` sources for uploaded images, and writes the
tree out again with its own quoting, character references and attribute spelling. The forms
here undo exactly those changes. Whitespace, text and markup stay what they are: ``&lt;b&gt;``
is text, ``<b>`` is a tag, and a no-break space is not a space.
"""

import bisect
import collections
import functools
import html
import html.entities
import re
import urllib.parse
from dataclasses import dataclass, field
from typing import TypeGuard

# A start or end tag. A quote opens a value only right after `=`, and that value must close;
# elsewhere it is a character. Possessive and atomic parts keep a failed match linear.
_TAG = re.compile(
    r"<(?P<end>/?)(?P<name>[A-Za-z][^\s/>]*+)"
    r"(?P<attributes>(?>[^>=\"']++|=\s*+(?>\"[^\"]*+\"|'[^']*+')|=(?!\s*[\"'])|[\"'])*+)>"
)
# What may start markup after a `<`: anything else leaves the `<` as text.
_MARKUP_START = re.compile(r"<(?:[A-Za-z]|/[A-Za-z]|!|\?)")
_ATTRIBUTE = re.compile(r"([^\s/>\"'=][^\s/>\"'=]*)(?:\s*=\s*(\"[^\"]*\"|'[^']*'|[^\s>]*))?")
# Character references as libxml2 decodes them: named ones only with their semicolon.
_REFERENCE = re.compile(r"&(?:#[0-9]+;?|#[xX][0-9a-fA-F]+;?|[A-Za-z][A-Za-z0-9]*;)")
# Those, and a `&#` or `&#x` that starts no number, with a `;` right after it, which libxml2
# up to 2.13 reads as a reference to no character.
_ANY_REFERENCE = re.compile(r"&(?:#[0-9]+;?|#[xX][0-9a-fA-F]+;?|#[xX]?;?|[A-Za-z][A-Za-z0-9]*;)")
# The named references libxml2 knows up to 2.13, HTML 4's and `apos`; it keeps others, such
# as `&AMP;` or `&check;`, as text.
_NAMED_REFERENCES = {**html.entities.name2codepoint, "apos": 39}
# A `<` that starts markup; any other `<` is text.
_MARKUP_OPEN = re.compile(r"<(?=[A-Za-z/!?])")
_SINGLE_QUOTED = re.compile(r"=\s*'([^']*)'")
_NEWLINE = re.compile(r"\r\n?")
_SPACE = re.compile(r"\s+")
# Elements whose content is not parsed for tags or references.
_RAW_TEXT = frozenset({"script", "style"})
_VOID = frozenset(
    {
        "area",
        "base",
        "basefont",
        "br",
        "col",
        "embed",
        "frame",
        "hr",
        "img",
        "input",
        "isindex",
        "link",
        "meta",
        "param",
        "source",
        "track",
        "wbr",
    }
)
# libxml2 writes these as a bare name, whatever their value.
_BOOLEAN = frozenset(
    {
        "checked",
        "compact",
        "declare",
        "defer",
        "disabled",
        "ismap",
        "multiple",
        "nohref",
        "noresize",
        "noshade",
        "nowrap",
        "readonly",
        "selected",
    }
)
# libxml2 percent-escapes these. 2.9 escapes every character but the unreserved ones and
# these reserved ones; 2.13 and 2.14 escape only space, control and non-ASCII characters, a
# subset; and up to 2.14 it drops leading whitespace. Escaping both sides as 2.9 does, the
# leading whitespace dropped, gives one form whichever version stored the page.
_URI = frozenset({"href", "src", "action"})
_URI_KEPT = "@/:=?;#%&,+<>" + "!~*'()"
_HEADINGS = frozenset({"h1", "h2", "h3", "h4", "h5", "h6"})
# libxml2's (2.9 to 2.14) rank of an end tag, ``htmlEndPriority``: one closes the elements
# open in its own only when none ranks higher, and else is left out.
_END_PRIORITY = {
    "div": 150,
    "td": 160,
    "th": 160,
    "tr": 170,
    "thead": 180,
    "tbody": 180,
    "tfoot": 180,
    "table": 190,
    "head": 200,
    "body": 200,
    "html": 220,
}
# The elements libxml2 (``htmlStartClose``, 2.13 and 2.14) closes when another starts right
# in them, each with the names of the elements that close it; it closes them as long as the
# innermost open one is such an element.
_CLOSED_BY = {
    name: frozenset(closers.split())
    for name, closers in {
        "a": "a fieldset table td th",
        "address": "dd dl dt form li ul",
        "b": "center p td th",
        "big": "p",
        "caption": "col colgroup tbody tfoot thead tr",
        "col": "col colgroup tbody tfoot thead tr",
        "colgroup": "colgroup tbody tfoot thead tr",
        "dd": "dt",
        "dir": "dd dl dt form ul",
        "dl": "form li",
        "dt": "dd dl",
        "font": "center td th",
        "form": "form",
        **dict.fromkeys(_HEADINGS, "fieldset form li p table"),
        "head": "a abbr acronym address b bdo big blockquote body br center cite code dd dfn "
        "dir div dl dt em fieldset font form frameset h1 h2 h3 h4 h5 h6 hr i iframe img kbd li "
        "listing map menu ol p pre q s samp small span strike strong sub sup table tt u ul var "
        "xmp",
        "hr": "form",
        "i": "center p td th",
        "legend": "fieldset",
        "li": "li",
        "link": "body frameset",
        "listing": "dd dl dt fieldset form li table ul",
        "menu": "dd dl dt form ul",
        "ol": "form",
        "option": "optgroup option",
        "p": "address blockquote body caption center col colgroup dd dir div dl dt fieldset "
        "form frameset h1 h2 h3 h4 h5 h6 head hr li listing menu ol p pre table tbody td tfoot "
        "th title tr ul xmp",
        "pre": "dd dl dt fieldset form li table ul",
        "s": "p",
        "script": "noscript",
        "small": "p",
        "span": "td th",
        "strike": "p",
        "style": "body frameset",
        "tbody": "tbody tfoot",
        "td": "tbody td tfoot th tr",
        "tfoot": "tbody",
        "th": "tbody td tfoot th tr",
        "thead": "tbody tfoot",
        "title": "body frameset",
        "tr": "tbody tfoot tr",
        "tt": "p",
        "u": "p td th",
        "ul": "address form menu pre",
        "xmp": "dd dl dt fieldset form li table ul",
    }.items()
}
# libxml2 2.9 closes a list where the other kind starts right in it, too.
_CLOSED_IN_2_9 = {"ol": frozenset({"ul"}), "ul": frozenset({"ol"})}
# The page's own structure: libxml2 drops these tags in a body, or ends the body at them.
_STRUCTURE = frozenset({"html", "head", "body"})
# Elements libxml2 2.14 and later read the content of as text, references kept in all but
# textarea and title; ``plaintext`` holds the rest of the page.
_TEXT_FROM_2_14 = frozenset(
    {"iframe", "noembed", "noframes", "plaintext", "textarea", "title", "xmp"}
)
# Void elements libxml2 before 2.15 does not know as such: what follows one is in it.
_VOID_FROM_2_15 = frozenset({"embed", "source", "track", "wbr"})
_URL = re.compile(r"(?:https?://|/)[^\s\"'<>()]*")
# What PHP's trim() takes off, and what PCRE's \s matches (ASCII only, without the u flag).
_TRIMMED = re.compile(r"[ \t\n\r\0\x0b]+")
_PCRE_SPACE = " \t\n\x0b\x0c\r"
_PCRE_SPACES = re.compile(r"[ \t\n\x0b\x0c\r]+")
# The number BookStack puts after an id made from text when that is taken.
_NUMBER = re.compile(r"[1-9][0-9]*")
_ASCII_LOWER = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")
_ESCAPED = re.compile(r"&(?:amp|lt);")
# Between the pieces of text ``shown_text`` reads apart.
_APART = "\x00"
_SPACES = re.compile(" {2,}")
# The blanks at which libxml2 up to 2.13 parts attributes: after any other space it drops
# what follows, up to the next blank.
_BLANK = r"[ \t\n\r]"
# A start tag written plainly: a name, then attributes with a value in quotes, one without
# or none, and maybe the slash of an empty element.
_PLAIN_TAG = re.compile(
    rf"<[A-Za-z][A-Za-z0-9]*(?:{_BLANK}+[A-Za-z_:][A-Za-z0-9_:.-]*"
    rf"(?:{_BLANK}*={_BLANK}*(?:\"[^\"<]*\"|'[^'<]*'|[^\s\"'=<>`]+))?)*{_BLANK}*/?>"
)
# One where names without a value may have quotes right after them, as a cut through a value
# leaves them (`<p gamma">`). Every libxml2 makes an attribute of such a name: up to 2.13
# without the quotes, from 2.14 with them.
_STRAY_QUOTE_TAG = re.compile(
    rf"<[A-Za-z][A-Za-z0-9]*(?:{_BLANK}+[A-Za-z_:][A-Za-z0-9_:.-]*"
    rf"(?:{_BLANK}*={_BLANK}*(?:\"[^\"<]*\"|'[^'<]*'|[^\s\"'=<>`]+)"
    rf"|[\"']+(?={_BLANK}|/?>)(?!{_BLANK}*=))?)*{_BLANK}*/?>"
)
# A start tag up to its id, where libxml2 reads that id as it is written: a name, then
# attributes parted as in ``_PLAIN_TAG``, but none an id, a quoted value may hold a `<`, and
# one without quotes runs on to a blank or the `>`, over `<`, quotes and all (not over any
# other space, which libxml2 versions or ``_tokens`` read otherwise); then the id, without
# the control characters that libxml2 up to 2.13 drops from a value. Not so after a slash,
# say: up to 2.13 libxml2 drops ``/id="…"``.
_PLAIN_ID = re.compile(
    rf"<[A-Za-z][A-Za-z0-9_:.-]*(?:{_BLANK}+(?!id(?![A-Za-z0-9_:.-]))[A-Za-z_:][A-Za-z0-9_:.-]*"
    rf"(?:{_BLANK}*={_BLANK}*(?:\"[^\"]*\"|'[^']*'|[^\s>\"'][^\s>]*(?![^ \t\n\r>])))?)*"
    rf"{_BLANK}+id{_BLANK}*={_BLANK}*"
    r"(?:\"[^\"\x00-\x08\x0b\x0c\x0e-\x1f]*\"|'[^'\x00-\x08\x0b\x0c\x0e-\x1f]*'"
    r"|[^\s\x00-\x1f>\"'][^\s\x00-\x1f>]*(?![^ \t\n\r>]))",
    re.IGNORECASE,
)


@dataclass(frozen=True, slots=True)
class _Text:
    text: str  # references decoded, then `&` and text `<` escaped again


@dataclass(frozen=True, slots=True)
class _Verbatim:
    text: str  # comments, declarations, and script or style content


@dataclass(frozen=True, slots=True)
class _Start:
    name: str
    attributes: tuple[tuple[str, str], ...]
    closed: bool = False
    href: str | None = field(default=None, compare=False)  # as the DOM reads it, unescaped


@dataclass(frozen=True, slots=True)
class _End:
    name: str


_Token = _Text | _Verbatim | _Start | _End


@functools.lru_cache(maxsize=8)
def markup(text: str, ids: frozenset[str] = frozenset()) -> str:
    """``text`` as BookStack stores it, ``bkmrk`` ids left out and whitespace collapsed; with
    ``ids``, those kept where they first occur.

    For comparing fragments: a fragment may start or end inside a tag, so what is not a
    whole tag is kept as text, and attribute quoting is evened out there too.
    """
    return _SPACE.sub(" ", _markup(text, ids)).strip()


@functools.lru_cache(maxsize=8)
def exact_markup(text: str, ids: frozenset[str] = frozenset()) -> str:
    """``markup`` with whitespace kept as it is, no-break spaces included (line breaks
    evened out), and with the ``bkmrk`` ids in ``ids`` kept where they first occur: for
    edits that change only those, which ``markup`` cannot tell apart."""
    return _markup(_NEWLINE.sub("\n", text), ids)


def bookstack_ids(text: str) -> frozenset[str]:
    """The ``bkmrk`` ids on the whole tags in ``text``."""
    return frozenset(
        value
        for token in _tokens(text)
        if isinstance(token, _Start)
        for name, value in token.attributes
        if _bookstack_id(name, value)
    )


@functools.lru_cache(maxsize=8)
def shown_text(text: str) -> str:
    """The text ``text`` shows, as the DOM reads it: none of its tags, attributes, comments,
    declarations, scripts or styles, character references decoded and whitespace collapsed.

    Each piece of text, from one tag, comment or declaration to the next, stands apart, with
    a NUL (which libxml2 reads in no text) between two: text that one piece holds is found
    in it, but not text that only reads on across a tag."""
    if "<" not in text and "&" not in text:  # text only, as it reads
        return _SPACE.sub(" ", text).strip()
    shown = _APART.join(
        _ESCAPED.sub(lambda m: "&" if m[0] == "&amp;" else "<", token.text)
        for token in _tokens(text)
        if isinstance(token, _Text)
    )
    return _SPACE.sub(" ", shown).strip()


def read_on(shown: str) -> str:
    """Text ``shown_text`` gives, read on across the tags between its pieces."""
    # Its whitespace is collapsed already: only where two pieces meet may spaces run on.
    return _SPACES.sub(" ", shown.replace(_APART, "")).strip()


def pieces_around(
    text: str, start: int, end: int, *, loose: bool = False
) -> list[tuple[str, bool]]:
    """The whole pieces of ``text`` around ``start`` to ``end`` that read the same once
    BookStack has stored ``text``: each text piece (from one tag, comment or declaration to
    the next) that reaches into or touches that span, as text that shows what it shows
    (``True``), and each start tag that reaches into it, as ``start_tags`` counts it, with
    ``loose`` too (``False``). Text libxml2 may read otherwise, text showing only whitespace,
    and start tags BookStack or libxml2 may change are left out."""
    forms, starts, ends = _pieces(text, loose)
    found: list[tuple[str, bool]] = []
    index = bisect.bisect_left(ends, start)  # the first piece ending at `start` or later
    while index < len(forms) and starts[index] <= end:
        form = forms[index]
        inside = starts[index] < max(end, start + 1) and ends[index] > start
        if form is not None and (form[1] or inside):
            found.append(form)
        index += 1
    return found


@functools.lru_cache(maxsize=2)
def _pieces(text: str, loose: bool) -> tuple[list[tuple[str, bool] | None], list[int], list[int]]:
    """``pieces_around``'s form of each token of ``text``, and where each starts and ends."""
    spans: list[tuple[int, int]] = []
    forms: list[tuple[str, bool] | None] = []
    hrefs = {} if loose else _page(text).hrefs
    place = -1  # among the start tags
    for token, (start, end) in zip(_tokens(text, spans), spans, strict=True):
        place += isinstance(token, _Start)
        raw = text[start:end]
        form: tuple[str, bool] | None = None
        if isinstance(token, _Text) and not _unsure_text(raw):
            shown = _SPACE.sub(" ", token.text).strip()
            if shown:
                form = (shown, True)
        elif isinstance(token, _Start) and _kept_tag(token, raw):
            form = (_tag_key(token, hrefs.get(place), loose=loose), False)
        forms.append(form)
    return forms, [a for a, _ in spans], [b for _, b in spans]


@functools.lru_cache(maxsize=2)
def well_formed(text: str, *, stray_quotes: bool = False) -> bool:
    """Whether libxml2 surely reads ``text`` as it is split here: its start tags are plain,
    and no text holds markup left open or a `</` that starts no end tag. With
    ``stray_quotes``, a tag may also hold names with quotes right after them, each of which
    libxml2 makes an attribute of, though its versions name it differently."""
    plain = _STRAY_QUOTE_TAG if stray_quotes else _PLAIN_TAG
    spans: list[tuple[int, int]] = []
    for token, (start, end) in zip(_tokens(text, spans), spans, strict=True):
        raw = text[start:end]
        if isinstance(token, _Start) and plain.fullmatch(raw) is None:
            return False
        if isinstance(token, _Text) and _unsure_text(raw):
            return False
    return True


def _unsure_text(raw: str) -> bool:
    """Whether libxml2 may read text written as ``raw`` otherwise: after markup left open,
    and dropping a `</` that starts no end tag."""
    return bool(_MARKUP_START.search(raw) or "</" in raw)


def _kept_tag(tag: _Start, raw: str) -> bool:
    """Whether BookStack stores ``tag``, written as ``raw``, as ``start_tags`` counts it: it
    is plain (a name, then attributes with a value in quotes, one without or none), no tag
    of the page's structure and no embedded image, whose source BookStack replaces with the
    upload's URL or empties."""
    if _PLAIN_TAG.fullmatch(raw) is None or tag.name in ("html", "head", "body"):
        return False
    return not _embedded_image(tag)


@functools.lru_cache(maxsize=4)
def start_tags(text: str, loose: bool = False) -> collections.Counter[str]:
    """How often ``text`` has each start tag, as ``markup`` writes it once BookStack has
    stored ``text``, without its id, which BookStack may change: a link BookStack points at
    an element's new id with that target, any other as written.

    ``loose`` is for pages libxml2 may build otherwise than written (``well_nested``), where
    which links BookStack points elsewhere is not known: every in-page link has the target
    ``#``."""
    hrefs = {} if loose else _page(text).hrefs
    tags = (token for token in _tokens(text) if isinstance(token, _Start))
    return collections.Counter(
        _tag_key(tag, hrefs.get(place), loose=loose) for place, tag in enumerate(tags)
    )


def _tag_key(tag: _Start, href: str | None, *, loose: bool = False) -> str:
    """``tag`` as ``start_tags`` counts it, with ``href``, unless ``None``, as its target."""
    if loose and (tag.href or "").lstrip().startswith("#"):
        href = "#"
    attributes = tuple(
        (name, href if name == "href" and href is not None else value)
        for name, value in tag.attributes
        if name != "id"
    )
    return _serialise(_Start(tag.name, attributes))


def given_ids(text: str) -> frozenset[str]:
    """The ``bkmrk`` ids BookStack gives the elements of ``text`` when it stores it."""
    return frozenset(i for i in _page(text).new_ids if i is not None and i.startswith("bkmrk"))


def well_nested(text: str) -> bool:
    """Whether libxml2, from 2.9 on, builds the elements of ``text`` as ``_page`` reads them,
    closing those it closes where another starts, such as a paragraph at a list or a list
    item at the next. Not where an end tag is left out for closing an element that ranks
    above it, such as a cell's for a ``</div>``, or a version closes other elements; nor
    with tags of the page's structure (``<body>``), content later versions read as text
    (tags in a ``textarea``) or a ``</`` in a script or style, which libxml2 up to 2.13 ends
    it at; nor where content follows an element only later versions know as void
    (``<wbr>``)."""
    return _page(text).nested


def element_ids(text: str) -> tuple[str | None, ...]:
    """The id each element of ``text`` has once BookStack has stored it, in page order
    (``None`` for none)."""
    return _page(text).new_ids


def kept_ids(text: str) -> frozenset[str]:
    """The ``bkmrk`` ids of ``text``'s elements that BookStack keeps when it stores ``text``
    and could not have made from the element's text itself: on a stored page, ids that
    were sent so."""
    return _page(text).kept


def kept_ids_around(text: str, start: int, end: int) -> frozenset[str]:
    """The ``kept_ids`` of ``text`` on the start tags that reach into ``start`` to ``end``, as
    ``pieces_around`` finds them, where libxml2 reads the id as it is written."""
    kept = kept_ids(text)
    if not kept:
        return frozenset()
    starts, ends, ids, sure = _tag_ids(text)
    found: set[str] = set()
    index = bisect.bisect_right(ends, start)  # the first tag ending after `start`
    while index < len(starts) and starts[index] < max(end, start + 1):
        if sure[index] and ids[index] in kept:
            found.add(ids[index])
        index += 1
    return frozenset(found)


def ids_around(text: str, places: list[tuple[int, int, int]]) -> frozenset[str]:
    """The ``bkmrk`` ids on the start tags of ``text`` that reach into ``places``, as
    ``pieces_around`` finds them: each place a ``<`` before it, its start and its end (in
    order, apart), and read from that ``<`` on. Where it starts no markup, as in a comment or
    an attribute, they may be no tags' ids.

    Those reads together take no more of ``text`` than its length: past that, as where a tag
    read so runs on over many places, the places left are read as ``text`` reads as a whole.
    So are they from a place on whose ``<`` can open no start tag: it may be in an
    attribute's value, with the start tag that reaches into the place before it.
    """
    found: set[str] = set()
    left = len(text)  # characters the reads may still take
    for index, (begin, start, end) in enumerate(places):
        if begin >= 0 and not text[begin + 1 : begin + 2].isalpha():
            return frozenset(found | _ids_read_around(text, places[index:]))
        begin, reach = max(begin, 0), max(end, start + 1)
        # Read as if `text` ended at `limit`, past the two characters after `reach` where
        # markup that starts before it shows.
        limit = min(begin + left, len(text))
        if limit < min(reach + 2, len(text)):
            return frozenset(found | _ids_read_around(text, places[index:]))
        spans: list[tuple[int, int]] = []
        tokens = _tokens(text, spans, begin, reach, limit)
        last = spans[-1][0]
        read = max(spans[-1][1], min(reach + 2, limit))
        if isinstance(tokens[-1], _Text) and _MARKUP_START.match(text, last):
            # Markup left open, read on to `limit`: where that is not the end of `text`, a
            # start tag (not an end tag or a declaration) may close past it.
            if limit < len(text) and text[last + 1].isalpha():
                return frozenset(found | _ids_read_around(text, places[index:]))
            read = limit
        left -= read - begin
        found.update(
            value
            for token, (_, tag_end) in zip(tokens, spans, strict=True)
            if isinstance(token, _Start) and tag_end > start
            for name, value in token.attributes
            if _bookstack_id(name, value)
        )
    return frozenset(found)


def _ids_read_around(text: str, places: list[tuple[int, int, int]]) -> set[str]:
    """The ``bkmrk`` ids on the start tags of ``text`` that reach into ``places``, as
    ``ids_around`` has them, with ``text`` read as a whole."""
    starts, ends, ids, _ = _tag_ids(text)
    found: set[str] = set()
    for _, start, end in places:
        index = bisect.bisect_right(ends, start)  # the first tag ending after `start`
        while index < len(starts) and starts[index] < max(end, start + 1):
            found.add(ids[index])
            index += 1
    return found


@functools.lru_cache(maxsize=2)
def _tag_ids(text: str) -> tuple[list[int], list[int], list[str], list[bool]]:
    """Where each start tag of ``text`` with a ``bkmrk`` id starts and ends, the id, and
    whether libxml2 reads it as it is written (``_PLAIN_ID``)."""
    spans: list[tuple[int, int]] = []
    starts: list[int] = []
    ends: list[int] = []
    ids: list[str] = []
    sure: list[bool] = []
    for token, (start, end) in zip(_tokens(text, spans), spans, strict=True):
        if isinstance(token, _Start):
            value = dict(token.attributes).get("id", "")
            if _bookstack_id("id", value):
                starts.append(start)
                ends.append(end)
                ids.append(value)
                sure.append(_PLAIN_ID.match(text, start, end) is not None)
    return starts, ends, ids, sure


def _markup(text: str, ids: frozenset[str]) -> str:
    """``text`` as BookStack stores it, with only the ``bkmrk`` ids in ``ids`` kept, each
    where it first occurs: BookStack gives any later element with it a new one."""
    parts: list[str] = []
    seen: set[str] = set()
    for token in _tokens(text):
        if isinstance(token, _Text):
            parts.append(_SINGLE_QUOTED.sub(r'="\1"', token.text))
        elif isinstance(token, _Start):
            kept: list[tuple[str, str]] = []
            for name, value in token.attributes:
                if _bookstack_id(name, value):
                    if value not in ids or value in seen:
                        continue
                    seen.add(value)
                kept.append((name, value))
            parts.append(_serialise(_Start(token.name, tuple(kept))))
        else:
            parts.append(_serialise(token))
    return "".join(parts)


def same_page(stored: str, sent: str) -> bool:
    """Whether BookStack stored ``sent`` as ``stored``, allowing only for its save-time changes.

    Each element must have the id BookStack gives it. A link BookStack points at an
    element's new id must point at that id; any other link must be as sent. An image sent
    with a ``data:image`` source must come back with the URL BookStack uploaded it to.
    """
    return compare_pages(stored, sent)[0]


def compare_pages(stored: str, sent: str) -> tuple[bool, int]:
    """``same_page``, and how many images sent with a ``data:image`` source came back with
    an empty one: BookStack empties the source when it cannot upload the image."""
    kept, wanted = _page(stored), _page(sent)
    if len(kept.tokens) != len(wanted.tokens):
        return False, 0
    same, dropped = kept.ids == wanted.new_ids, 0
    for index, (have, want) in enumerate(zip(kept.tokens, wanted.tokens, strict=True)):
        if (target := wanted.links.get(index)) is not None and isinstance(want, _Start):
            want = _with_href(want, _escape_uri("#" + (wanted.new_ids[target] or "")))
        if _embedded_image(want) and isinstance(have, _Start):
            source = dict(have.attributes).get("src", "")
            dropped += not source
            same = same and uploaded_image(source)
            have, want = _without_src(have), _without_src(want)
        same = same and have == want
    return same, dropped


def uploaded_image(url: str) -> bool:
    """Whether ``url`` is where BookStack serves an image it uploaded: ``/uploads/images/…``
    in the path, under the instance's URL or under its storage URL when images live
    elsewhere."""
    if _URL.fullmatch(url) is None:
        return False
    try:
        return "/uploads/images/" in urllib.parse.urlsplit(url).path
    except ValueError:  # such as a bracketed host that does not close
        return False


@dataclass(frozen=True, slots=True)
class _Page:
    """A page's tokens without ids; each start tag's id as it is (``None`` for none) and as
    BookStack sets it; the links BookStack points at a new id: by token index, the place
    (among the start tags) of the element whose new id the link gets; and by the link's
    place among the start tags, the target BookStack stores for it, as ``markup`` writes it."""

    tokens: tuple[_Token, ...]
    ids: tuple[str | None, ...]
    new_ids: tuple[str | None, ...]
    links: dict[int, int]
    hrefs: dict[int, str]
    kept: frozenset[str]  # ``kept_ids``
    nested: bool  # ``well_nested``


@functools.lru_cache(maxsize=4)
def _page(text: str) -> _Page:
    """``text`` as ``compare_pages`` compares it, with BookStack's id and link changes worked
    out as ``PageContent::formatHtml`` makes them.

    BookStack gives an id to each element directly in the body, each heading and each
    element with an id (one that PHP takes for true: not empty, not ``0``), in document
    order: it keeps a ``bkmrk`` id that is not taken yet and makes any other from the start
    of the element's text, numbered when taken. It remembers the element's new id under the
    old one (``""`` for none), the last such element winning. Then it points a link at the
    new id when the link, without the ``#`` it starts with, is an old id: only links nested
    in an element in the body, not those directly in it.
    """
    page: list[_Token] = []
    ids: list[str | None] = []
    named: list[tuple[int, str, int]] = []  # place, id and text start of each element named
    ends: list[int] = []  # where the text of each named element ends
    replaced: dict[str, int] = {}  # old id -> place of the last element that had it
    # Token index, place among the start tags and href of the links BookStack follows.
    linked: list[tuple[int, int, str]] = []
    open_elements: list[tuple[str, int]] = []  # name, and index in `named` or -1
    open_names: dict[str, int] = {}  # how many of each name are open, to look up at once
    texts: list[str] = []  # the text as the DOM reads it
    length = 0
    nested = True
    as_text: str | None = None  # the open element libxml2 2.14 reads the content of as text
    holding = ""  # the void element libxml2 before 2.15 holds what follows in, if any

    def close() -> None:
        closed, entry = open_elements.pop()
        open_names[closed] -= 1
        if entry >= 0:
            ends[entry] = length

    for token in _tokens(_NEWLINE.sub("\n", text).strip()):
        if as_text is not None:
            if isinstance(token, _End) and token.name == as_text != "plaintext":
                as_text = None
            elif not isinstance(token, _Text) or "&" in token.text:
                nested = False
        if holding:
            if isinstance(token, _End):
                holding = "" if token.name == holding or open_names.get(token.name) else holding
            elif not isinstance(token, _Verbatim):
                nested = False
        if isinstance(token, _End):
            nested = nested and token.name not in _STRUCTURE
            if token.name not in _VOID:
                page.append(token)
                rank = _END_PRIORITY.get(token.name, 100)
                while open_names.get(token.name):
                    closed = open_elements[-1][0]
                    close()
                    if closed == token.name:
                        break
                    if _END_PRIORITY.get(closed, 100) > rank:
                        nested = False  # libxml2 leaves the end tag out instead
            continue
        if not isinstance(token, _Start):
            page.append(token)
            if isinstance(token, _Text):
                piece = _ESCAPED.sub(lambda m: "&" if m[0] == "&amp;" else "<", token.text)
            elif open_elements and open_elements[-1][0] in _RAW_TEXT:
                piece = token.text  # script or style content; comments are not text
                # libxml2 up to 2.13 ends it at a `</` too, and reads an end tag there.
                nested = nested and "</" not in piece
            else:
                continue
            texts.append(piece)
            length += len(piece)
            continue
        nested = nested and token.name not in _STRUCTURE
        # libxml2 closes the elements the new one cannot be in, innermost first.
        while open_elements and token.name in _CLOSED_BY.get(open_elements[-1][0], ()):
            close()
        if open_elements and token.name in _CLOSED_IN_2_9.get(open_elements[-1][0], ()):
            nested = False
        attribute = dict(token.attributes).get("id")
        element_id = attribute or ""
        entry = -1
        if not open_elements or token.name in _HEADINGS or element_id not in ("", "0"):
            if not element_id.startswith("bkmrk"):
                replaced[element_id] = len(ids)
            entry = len(named)
            named.append((len(ids), element_id, length))
            ends.append(length)
        if token.href is not None and open_elements:
            linked.append((len(page), len(ids), token.href))
        ids.append(attribute)
        kept = sorted((name, value) for name, value in token.attributes if name != "id")
        page.append(_Start(token.name, tuple(kept)))
        if token.name in _VOID:
            if not holding and token.name in _VOID_FROM_2_15 and not token.closed:
                holding = token.name
            continue
        if token.closed:
            page.append(_End(token.name))
        else:
            open_elements.append((token.name, entry))
            open_names[token.name] = open_names.get(token.name, 0) + 1
            if token.name in _TEXT_FROM_2_14 and as_text is None:
                as_text = token.name
    for _, entry in open_elements:
        if entry >= 0:
            ends[entry] = length
    followed = [
        (i, place, replaced[h.lstrip("#")]) for i, place, h in linked if h.lstrip("#") in replaced
    ]
    new_ids, own = _new_ids(ids, named, ends, "".join(texts))
    links = {index: target for index, _, target in followed}
    hrefs = {place: _escape_uri("#" + (new_ids[target] or "")) for _, place, target in followed}
    return _Page(tuple(page), tuple(ids), new_ids, links, hrefs, own, nested)


@dataclass(frozen=True, slots=True)
class _Runs:
    """The runs of a pattern in a text, to find the one holding a place in logarithmic time."""

    starts: list[int]
    ends: list[int]

    def _holding(self, at: int) -> int:
        index = bisect.bisect_right(self.starts, at) - 1
        return index if index >= 0 and at < self.ends[index] else -1

    def end_of(self, at: int) -> int:
        """Where the run holding ``at`` ends; ``at`` when none holds it."""
        index = self._holding(at)
        return at if index < 0 else self.ends[index]

    def start_of(self, at: int) -> int:
        """Where the run holding ``at`` starts; ``at + 1`` when none holds it."""
        index = self._holding(at)
        return at + 1 if index < 0 else self.starts[index]


def _runs(pattern: re.Pattern[str], text: str) -> _Runs:
    matches = list(pattern.finditer(text))
    return _Runs([m.start() for m in matches], [m.end() for m in matches])


def _new_ids(
    ids: list[str | None], named: list[tuple[int, str, int]], ends: list[int], content: str
) -> tuple[tuple[str | None, ...], frozenset[str]]:
    """``ids`` with the ones ``PageContent::setUniqueId`` gives the named elements, and the
    ``bkmrk`` ids it keeps that it could not have made from the element's text.

    A ``bkmrk`` id no earlier element has stays. Any other becomes ``bkmrk-`` and the first
    20 characters of the element's text, trimmed, with each run of whitespace a ``-`` and
    ASCII letters in lower case, URL-encoded; when that is taken, with ``-1``, ``-2`` and
    so on after it.
    """
    trimmed = _runs(_TRIMMED, content)
    spaces = _runs(_PCRE_SPACES, content)
    new_ids = list(ids)
    kept: set[str] = set()
    taken: set[str] = set()
    numbered: dict[str, int] = {}  # the last number given after each id made from text
    for (place, old, start), end in zip(named, ends, strict=True):
        base = _urlencode("bkmrk-" + _id_text(content, start, end, trimmed, spaces))
        if old.startswith("bkmrk") and old not in taken:
            new = old
            if not _made_from(old, base):
                kept.add(old)
        else:
            new = base
            if new in taken:
                # Taken ids stay taken, so the search goes on from the last number given.
                number = numbered.get(base, 0)
                while new in taken:
                    number += 1
                    new = f"{base}-{number}"
                numbered[base] = number
        taken.add(new)
        new_ids[place] = new
    return tuple(new_ids), frozenset(kept)


def _made_from(id_: str, base: str) -> bool:
    """Whether BookStack may give ``id_`` to an element whose text makes the id ``base``."""
    if not id_.startswith(base):
        return False
    return id_ == base or (
        id_[len(base)] == "-" and _NUMBER.fullmatch(id_, len(base) + 1) is not None
    )


def _id_text(content: str, start: int, end: int, trimmed: _Runs, spaces: _Runs) -> str:
    """``mb_substr(strtolower(preg_replace('/\\s+/', '-', trim($text))), 0, 20)`` for the
    text from ``start`` to ``end``, reading no more of it than that takes."""
    start = min(trimmed.end_of(start), end)
    if end > start:
        end = max(trimmed.start_of(end - 1), start)
    out: list[str] = []
    at = start
    while at < end and len(out) < 20:
        if content[at] in _PCRE_SPACE:
            out.append("-")
            at = min(spaces.end_of(at), end)
        else:
            out.append(content[at])
            at += 1
    return "".join(out).translate(_ASCII_LOWER)


def _urlencode(text: str) -> str:
    """PHP's ``urlencode``: all but letters, digits and ``-_.`` escaped, space as ``+``."""
    return urllib.parse.quote_plus(text, safe="", errors="replace").replace("~", "%7E")


def _with_href(tag: _Start, href: str) -> _Start:
    attributes = tuple((n, href if n == "href" else v) for n, v in tag.attributes)
    return _Start(tag.name, attributes, tag.closed)


def _embedded_image(token: _Token) -> TypeGuard[_Start]:
    return (
        isinstance(token, _Start)
        and token.name == "img"
        and "data:image" in dict(token.attributes).get("src", "")
    )


def _without_src(tag: _Start) -> _Start:
    return _Start(tag.name, tuple((n, v) for n, v in tag.attributes if n != "src"), tag.closed)


def _tokens(
    text: str,
    spans: list[tuple[int, int]] | None = None,
    begin: int = 0,
    stop: int = -1,
    end: int = -1,
) -> list[_Token]:
    """Split ``text`` into tags, comments, declarations, raw text and text, in one pass.

    Markup left open at the end (a tag without its ``>``, a quoted value without its quote)
    turns the rest of the text into text: no later ``<`` is tried, so the pass stays linear.
    With ``spans``, where each token starts and ends in ``text`` is added to it. From
    ``begin`` on, as if ``text`` ended at ``end``; with ``stop``, only the tokens that start
    before it, and the last text token cut there: nothing past it is read but the rest of a
    token that starts before it.
    """
    spans = [] if spans is None else spans
    tokens: list[_Token] = []
    end = len(text) if end < 0 else end
    stop = end if stop < 0 else stop
    at = begin
    # Markup that starts before `stop` shows in the two characters after it.
    while at < stop and (start := _MARKUP_START.search(text, at, min(stop + 2, end))):
        lt = start.start()
        if lt >= stop:
            break
        if lt > at:
            tokens.append(_Text(_text(text[at:lt])))
            spans.append((at, lt))
        at = lt
        if text.startswith("<!--", lt):
            close = text.find("-->", lt + 4, end)
            at = end if close == -1 else close + 3
            tokens.append(_Verbatim(text[lt:at]))
            spans.append((lt, at))
            continue
        if text[lt + 1] in "!?":
            close = text.find(">", lt + 2, end)
            if close == -1:
                break
            at = close + 1
            tokens.append(_Verbatim(text[lt:at]))
            spans.append((lt, at))
            continue
        tag = _TAG.match(text, lt, end)
        if tag is None:
            break
        at = tag.end()
        spans.append((lt, at))
        name = tag["name"].lower()
        if tag["end"]:
            tokens.append(_End(name))
            continue
        attributes, closed, href = _attributes(name, tag["attributes"])
        tokens.append(_Start(name, attributes, closed, href))
        if name in _RAW_TEXT and not closed:
            close_tag = re.compile(rf"</{name}[\s/>]", re.IGNORECASE).search(text, at, end)
            content_end = end if close_tag is None else close_tag.start()
            if content_end > at:
                tokens.append(_Verbatim(text[at:content_end]))
                spans.append((at, content_end))
            at = content_end
    if at < stop:
        tokens.append(_Text(_text(text[at:stop])))
        spans.append((at, stop))
    return tokens


def _attributes(tag: str, source: str) -> tuple[tuple[tuple[str, str], ...], bool, str | None]:
    """A tag's attributes as libxml2 writes them, whether it closes itself, and its ``href``
    as the DOM reads it (references decoded, not escaped)."""
    closed = source.rstrip().endswith("/")
    attributes: dict[str, str] = {}
    href = None
    for match in _ATTRIBUTE.finditer(source):
        name = match[1].lower()
        if name in attributes:
            continue  # libxml2 keeps the first of repeated attributes
        value = match[2] or ""
        if value[:1] in ("'", '"'):
            value = value[1:-1]
        value = _value(value)
        if name == "href":
            href = value
        if name in _BOOLEAN:
            value = ""
        elif name in _URI or (name == "name" and tag == "a"):
            value = _escape_uri(value)
        attributes[name] = value
    return tuple(attributes.items()), closed, href


def _escape_uri(value: str) -> str:
    return urllib.parse.quote(value.lstrip(" \t\n\r\f"), safe=_URI_KEPT)


def _text(raw: str) -> str:
    if "&" not in raw and "<" not in raw:
        return raw
    pieces = _MARKUP_OPEN.split(raw)
    return "<".join(
        _ANY_REFERENCE.sub(_decoded, p).replace("&", "&amp;").replace("<", "&lt;") for p in pieces
    )


def _value(raw: str) -> str:
    """An attribute's value written as ``raw``, as libxml2 up to 2.13 reads it: its character
    references decoded, and ending at one that stands for no character."""
    if "&" not in raw:
        return raw
    parts: list[str] = []
    at = 0
    for reference in _ANY_REFERENCE.finditer(raw):
        decoded = _decoded(reference)
        parts.append(raw[at : reference.start()])
        if not decoded:  # only a numeric one, which libxml2 reads as NUL
            return "".join(parts)
        parts.append(decoded)
        at = reference.end()
    parts.append(raw[at:])
    return "".join(parts)


def references_decoded(text: str) -> str:
    """``text`` with its character references decoded as libxml2 decodes them."""
    return _REFERENCE.sub(_decoded, text)


def _decoded(reference: re.Match[str]) -> str:
    text = reference.group(0)
    if text[1] == "#":
        # libxml2 up to 2.13 decodes the character the reference numbers, from 128 to 159 too
        # (HTML5 maps those to others), and drops one XML does not allow, such as NUL, a
        # surrogate or one past U+10FFFF, and a reference without a number.
        digits = text[2:].rstrip(";")
        hexadecimal = digits[:1] in ("x", "X")
        digits = digits[1:] if hexadecimal else digits
        if not digits:
            return ""
        digits = digits.lstrip("0") or "0"
        if len(digits) > 7:  # past U+10FFFF
            return ""
        number = int(digits, 16 if hexadecimal else 10)
        return chr(number) if _xml_character(number) else ""
    code = _NAMED_REFERENCES.get(text[1:-1])
    return text if code is None else chr(code)


def _xml_character(code: int) -> bool:
    return (
        code in (0x9, 0xA, 0xD)
        or 0x20 <= code <= 0xD7FF
        or 0xE000 <= code <= 0xFFFD
        or 0x10000 <= code <= 0x10FFFF
    )


def _bookstack_id(name: str, value: str) -> bool:
    return name == "id" and value.startswith("bkmrk")


def _serialise(token: _Token) -> str:
    if isinstance(token, _Text | _Verbatim):
        return token.text
    if isinstance(token, _End):
        return f"</{token.name}>"
    attributes = "".join(
        f' {name}="{value.replace("&", "&amp;").replace(chr(34), "&quot;").replace("<", "&lt;")}"'
        for name, value in token.attributes
    )
    return f"<{token.name}{attributes}>"
