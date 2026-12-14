"""HTML compared the way BookStack stores it.

BookStack saves HTML through libxml2's HTML parser (PHP's ``DOMDocument``): it gives
top-level elements, headings and elements with an id a ``bkmrk-`` id, points in-page links
at the new ids, swaps embedded ``data:image`` sources for uploaded images, and writes the
tree out again with its own quoting, character references and attribute spelling. The forms
here undo exactly those changes. Whitespace, text and markup stay what they are: ``&lt;b&gt;``
is text, ``<b>`` is a tag, and a no-break space is not a space.
"""

import functools
import html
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
_URL = re.compile(r"(?:https?://|/)[^\s\"'<>()]*")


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
def markup(text: str) -> str:
    """``text`` as BookStack stores it, ``bkmrk`` ids left out and whitespace collapsed.

    For comparing fragments: a fragment may start or end inside a tag, so what is not a
    whole tag is kept as text, and attribute quoting is evened out there too.
    """
    return _SPACE.sub(" ", _markup(text, frozenset())).strip()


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

    Ids are left out. A link BookStack points at an element's new id must point at the id
    the element at that place has in ``stored``; any other link must be as sent. An image
    sent with a ``data:image`` source must come back with the URL BookStack uploaded it to.
    """
    return compare_pages(stored, sent)[0]


def compare_pages(stored: str, sent: str) -> tuple[bool, int]:
    """``same_page``, and how many images sent with a ``data:image`` source came back with
    an empty one: BookStack empties the source when it cannot upload the image."""
    kept, wanted = _page(stored), _page(sent)
    if len(kept.tokens) != len(wanted.tokens):
        return False, 0
    same, dropped = True, 0
    for index, (have, want) in enumerate(zip(kept.tokens, wanted.tokens, strict=True)):
        if (target := wanted.links.get(index)) is not None and isinstance(want, _Start):
            new_id = kept.ids[target] if target < len(kept.ids) else ""
            same = same and bool(new_id)
            want = _with_href(want, _escape_uri("#" + new_id))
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
    """A page's tokens without ids, each start tag's id in order, and the links BookStack
    points at a new id: by token index, the place (among the start tags) of the element
    whose new id the link gets."""

    tokens: tuple[_Token, ...]
    ids: tuple[str, ...]
    links: dict[int, int]


@functools.lru_cache(maxsize=4)
def _page(text: str) -> _Page:
    """``text`` as ``compare_pages`` compares it, with BookStack's id and link changes worked
    out as ``PageContent::formatHtml`` makes them.

    BookStack gives an id to each element directly in the body, each heading and each
    element with an id (one that PHP takes for true: not empty, not ``0``). It keeps a
    ``bkmrk`` id that is not taken yet and replaces any other, remembering the element's new
    id under the old one (``""`` for none), the last such element winning. Then it points a
    link at the new id when the link, without the ``#`` it starts with, is an old id: only
    links nested in an element in the body, not those directly in it.
    """
    page: list[_Token] = []
    ids: list[str] = []
    replaced: dict[str, int] = {}  # old id -> place of the last element that had it
    linked: list[tuple[int, str]] = []  # token index and href of the links BookStack follows
    open_elements: list[str] = []
    open_names: dict[str, int] = {}  # how many of each name are open, to look up at once
    for token in _tokens(_NEWLINE.sub("\n", text).strip()):
        if isinstance(token, _End):
            if token.name not in _VOID:
                page.append(token)
                while open_names.get(token.name):
                    closed = open_elements.pop()
                    open_names[closed] -= 1
                    if closed == token.name:
                        break
            continue
        if not isinstance(token, _Start):
            page.append(token)
            continue
        element_id = dict(token.attributes).get("id", "")
        given = not open_elements or token.name in _HEADINGS or element_id not in ("", "0")
        if given and not element_id.startswith("bkmrk"):
            replaced[element_id] = len(ids)
        ids.append(element_id)
        if token.href is not None and open_elements:
            linked.append((len(page), token.href))
        kept = sorted((name, value) for name, value in token.attributes if name != "id")
        page.append(_Start(token.name, tuple(kept)))
        if token.name in _VOID:
            continue
        if token.closed:
            page.append(_End(token.name))
        else:
            open_elements.append(token.name)
            open_names[token.name] = open_names.get(token.name, 0) + 1
    links = {
        index: replaced[href.lstrip("#")] for index, href in linked if href.lstrip("#") in replaced
    }
    return _Page(tuple(page), tuple(ids), links)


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


def _tokens(text: str) -> list[_Token]:
    """Split ``text`` into tags, comments, declarations, raw text and text, in one pass.

    Markup left open at the end (a tag without its ``>``, a quoted value without its quote)
    turns the rest of the text into text: no later ``<`` is tried, so the pass stays linear.
    """
    tokens: list[_Token] = []
    at = 0
    while (start := _MARKUP_START.search(text, at)) is not None:
        lt = start.start()
        if lt > at:
            tokens.append(_Text(_text(text[at:lt])))
        at = lt
        if text.startswith("<!--", lt):
            close = text.find("-->", lt + 4)
            at = len(text) if close == -1 else close + 3
            tokens.append(_Verbatim(text[lt:at]))
            continue
        if text[lt + 1] in "!?":
            close = text.find(">", lt + 2)
            if close == -1:
                break
            at = close + 1
            tokens.append(_Verbatim(text[lt:at]))
            continue
        tag = _TAG.match(text, lt)
        if tag is None:
            break
        at = tag.end()
        name = tag["name"].lower()
        if tag["end"]:
            tokens.append(_End(name))
            continue
        attributes, closed, href = _attributes(name, tag["attributes"])
        tokens.append(_Start(name, attributes, closed, href))
        if name in _RAW_TEXT and not closed:
            close_tag = re.compile(rf"</{name}[\s/>]", re.IGNORECASE).search(text, at)
            content_end = len(text) if close_tag is None else close_tag.start()
            if content_end > at:
                tokens.append(_Verbatim(text[at:content_end]))
            at = content_end
    if at < len(text):
        tokens.append(_Text(_text(text[at:])))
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
        value = _decode(value)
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
    return "<".join(_decode(p).replace("&", "&amp;").replace("<", "&lt;") for p in pieces)


def _decode(text: str) -> str:
    return _REFERENCE.sub(lambda m: html.unescape(m.group(0)), text)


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
