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

_TOKEN = re.compile(
    r"(?P<comment><!--.*?(?:-->|\Z))"
    r"|(?P<declaration><[!?][^>]*>)"
    r"|<(?P<end>/?)(?P<name>[A-Za-z][^\s/>]*)(?P<attributes>(?:\"[^\"]*\"|'[^']*'|[^>\"'])*)>",
    re.DOTALL,
)
_ATTRIBUTE = re.compile(r"([^\s/>\"'=][^\s/>\"'=]*)(?:\s*=\s*(\"[^\"]*\"|'[^']*'|[^\s>]*))?")
# Character references as libxml2 decodes them: named ones only with their semicolon.
_REFERENCE = re.compile(r"&(?:#[0-9]+;?|#[xX][0-9a-fA-F]+;?|[A-Za-z][A-Za-z0-9]*;)")
# A `<` that starts markup; any other `<` is text.
_MARKUP_OPEN = re.compile(r"<(?=[A-Za-z/!?])")
_SINGLE_QUOTED = re.compile(r"=\s*'([^']*)'")
_SPACE = re.compile(r"\s+")
# Elements whose content is not parsed for tags or references.
_RAW_TEXT = frozenset({"script", "style"})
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
# libxml2 percent-escapes these and drops their leading whitespace.
_URI = frozenset({"href", "src", "action"})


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


def _tokens(text: str) -> list[_Token]:
    tokens: list[_Token] = []
    at = 0
    while at < len(text):
        match = _TOKEN.search(text, at)
        end = len(text) if match is None else match.start()
        if end > at:
            tokens.append(_Text(_text(text[at:end])))
        if match is None:
            break
        at = match.end()
        if match["name"] is None:
            tokens.append(_Verbatim(match.group(0)))
            continue
        name = match["name"].lower()
        if match["end"]:
            tokens.append(_End(name))
            continue
        attributes, closed = _attributes(name, match["attributes"])
        tokens.append(_Start(name, attributes, closed))
        if name in _RAW_TEXT and not closed:
            close = re.compile(rf"</{name}[\s/>]", re.IGNORECASE).search(text, at)
            content_end = len(text) if close is None else close.start()
            if content_end > at:
                tokens.append(_Verbatim(text[at:content_end]))
            at = content_end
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
            value = urllib.parse.unquote(value.lstrip(" \t\n\r"))
        attributes[name] = value
    return tuple(attributes.items()), closed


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
