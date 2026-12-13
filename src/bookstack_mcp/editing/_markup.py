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
from dataclasses import dataclass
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
_LINK_TARGET = "\x00"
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
    parts: list[str] = []
    for token in _tokens(text):
        if isinstance(token, _Text):
            parts.append(_SINGLE_QUOTED.sub(r'="\1"', token.text))
        elif isinstance(token, _Start):
            kept = tuple((n, v) for n, v in token.attributes if not _bookstack_id(n, v))
            parts.append(_serialise(_Start(token.name, kept)))
        else:
            parts.append(_serialise(token))
    return _SPACE.sub(" ", "".join(parts)).strip()


def same_page(stored: str, sent: str) -> bool:
    """Whether BookStack stored ``sent`` as ``stored``, allowing only for its save-time changes.

    Ids are left out; a link to an element on the page is compared by the element it points
    at. An image sent with a ``data:image`` source must come back with the URL BookStack
    uploaded it to.
    """
    return compare_pages(stored, sent)[0]


def compare_pages(stored: str, sent: str) -> tuple[bool, int]:
    """``same_page``, and how many images sent with a ``data:image`` source came back with
    an empty one: BookStack empties the source when it cannot upload the image."""
    kept, wanted = _page(stored), _page(sent)
    if len(kept) != len(wanted):
        return False, 0
    same, dropped = True, 0
    for have, want in zip(kept, wanted, strict=True):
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


@functools.lru_cache(maxsize=4)
def _page(text: str) -> tuple[_Token, ...]:
    tokens = _tokens(_NEWLINE.sub("\n", text).strip())
    targets: dict[str, int] = {}
    starts = [t for t in tokens if isinstance(t, _Start)]
    for ordinal, start in enumerate(starts):
        for name, value in start.attributes:
            if name == "id" and value:
                # An id as a link names it: escaped like the link (BookStack's own ids are
                # escaped already, `bkmrk-caf%C3%A9`).
                targets.setdefault(_escape_uri(value), ordinal)
    page: list[_Token] = []
    for token in tokens:
        if isinstance(token, _End) and token.name in _VOID:
            continue
        if not isinstance(token, _Start):
            page.append(token)
            continue
        attributes = sorted(
            (name, _link(value, targets) if name == "href" else value)
            for name, value in token.attributes
            if name != "id"
        )
        page.append(_Start(token.name, tuple(attributes)))
        if token.closed and token.name not in _VOID:
            page.append(_End(token.name))
    return tuple(page)


def _link(value: str, targets: dict[str, int]) -> str:
    """Point an in-page link at its target's position, which BookStack keeps.

    ``#`` and an id link to that element. BookStack also points a link at an element whose
    id it replaces (one not starting with ``bkmrk``) when the link is the id after any
    number of ``#``, such as ``intro`` or ``##intro``; other links stay as they are.
    """
    target = targets.get(value[1:]) if value.startswith("#") else None
    if target is None and not (replaced := value.lstrip("#")).startswith("bkmrk"):
        target = targets.get(replaced)
    return value if target is None else f"{_LINK_TARGET}{target}"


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
        attributes, closed = _attributes(name, tag["attributes"])
        tokens.append(_Start(name, attributes, closed))
        if name in _RAW_TEXT and not closed:
            close_tag = re.compile(rf"</{name}[\s/>]", re.IGNORECASE).search(text, at)
            content_end = len(text) if close_tag is None else close_tag.start()
            if content_end > at:
                tokens.append(_Verbatim(text[at:content_end]))
            at = content_end
    if at < len(text):
        tokens.append(_Text(_text(text[at:])))
    return tokens


def _attributes(tag: str, source: str) -> tuple[tuple[tuple[str, str], ...], bool]:
    closed = source.rstrip().endswith("/")
    attributes: dict[str, str] = {}
    for match in _ATTRIBUTE.finditer(source):
        name = match[1].lower()
        if name in attributes:
            continue  # libxml2 keeps the first of repeated attributes
        value = match[2] or ""
        if value[:1] in ("'", '"'):
            value = value[1:-1]
        value = _decode(value)
        if name in _BOOLEAN:
            value = ""
        elif name in _URI or (name == "name" and tag == "a"):
            value = _escape_uri(value)
        attributes[name] = value
    return tuple(attributes.items()), closed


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
