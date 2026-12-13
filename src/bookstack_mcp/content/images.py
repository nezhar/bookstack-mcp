"""The BookStack images an HTML or PDF export would embed, found in stored HTML.

`ExportFormatter::containHtml` (BookStack 26.05 and 26.09) replaces the `src` of every `<img>` in
an HTML or PDF export with the image file itself, as a data URL, whenever
`ImageStorage::urlToPath` maps the URL into `uploads/images`: a relative `uploads/images/...`, or
an absolute URL under the instance's or the storage URL's `uploads/images/`, in any letter case.
It reads the file whichever page the image belongs to, and its regular expression also takes
`<img ... src=...>` written inside attribute values or text. The PDF engine then embeds what is
left: dompdf reads files under `public/` for an `<img>` or a CSS `url()` (with CSS comments
removed, and in a `content: url()` with CSS escapes such as `\\6f ` decoded), and resolves `.`,
`..` and `//` in the path itself, so `uploads/./images/...` reaches the same file; with
untrusted server fetching on, it also fetches URLs, which the web server percent-decodes.

`find_images` therefore takes every `uploads` followed by `/`, `\\` or `%`, in any letter case, as
a reference into BookStack's storage. It looks for them in the content as stored and with
character references decoded, each also without markup, without CSS comments, with CSS escapes
decoded, without tabs and line breaks, and percent-decoded. dompdf decodes CSS escapes twice
over (`\\\\6f` becomes `o`) and drops an escape for a surrogate or past U+10FFFF, so a `url()`
that keeps a backslash once they are decoded, or has such an escape, makes the content
unreadable. Each reference must be a plain gallery or drawing path,
`uploads/images/gallery/<year>-<month>/<file>` or `.../drawio/...`, possibly in a `thumbs-` or
`scaled-` folder, followed by a quote, and before it only an `http(s)://host` and plain path
segments; it then names the image stored at that path without the folder, as BookStack's own
image access check reads it. Anything else, such as a query string, `.`, `..`, `//`, a percent
escape, a backslash or a path outside those folders, makes the content unreadable: the caller
cannot match that reference to an image and refuses.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import unquote

from bookstack_mcp.content.includes import readings

__all__ = ["Images", "find_images"]

# A reference into BookStack's storage: "uploads" as a path segment.
_STORAGE = re.compile(r"uploads(?=[/\\%])", re.IGNORECASE)
_IMAGE_PATH = re.compile(
    r"(?i:uploads/images)/(gallery|drawio)/([0-9]{4}-[0-9]{2})/(?:(?:thumbs|scaled)-[0-9]*-[0-9]*/)?"
    r"([A-Za-z0-9][A-Za-z0-9_.-]*)(?=[\"'])"
)
# What may come before `uploads` in the same URL: a scheme and host, then plain path segments.
_PREFIX = re.compile(
    r"(?:https?://[A-Za-z0-9.-]+(?::[0-9]+)?)?(?:/[A-Za-z0-9_~-][A-Za-z0-9_.~-]*)*/?",
    re.IGNORECASE,
)
# Characters that end a URL in markup or CSS, looking back from `uploads`.
_URL_DELIMITERS = frozenset("\"'()<>=,;`")
# URL parsers (WHATWG, as in WebKit) drop tabs and line breaks anywhere in a URL.
_URL_WHITESPACE = re.compile(r"[\t\n\r]")
# A CSS escape: one to six hex digits and one optional whitespace character (dompdf takes any
# `\s`), or a backslash and any other character.
_CSS_ESCAPE = re.compile(r"\\(?:([0-9a-fA-F]{1,6})(?:\r\n|[ \t\n\r\f\v])?|(.))", re.DOTALL)
# A CSS `url(` and its argument, up to the parenthesis that closes it.
_CSS_URL = re.compile(
    r"""url\((?:\\.|"(?:\\.|[^"\\])*(?:"|\Z)|'(?:\\.|[^'\\])*(?:'|\Z)|[^"'\\)])*""",
    re.IGNORECASE | re.DOTALL,
)


@dataclass(frozen=True, slots=True)
class Images:
    """The BookStack images some stored HTML refers to."""

    paths: frozenset[str]
    """Each image's stored path, such as `/uploads/images/gallery/2026-12/photo.png`."""
    unreadable: bool
    """A reference into BookStack's storage that is no plain image path."""


def find_images(content: str) -> Images:
    """The images in `uploads/images` that `content`, stored HTML, refers to."""
    paths: set[str] = set()
    texts = _texts(content)
    if any(_unsettled(text) for text in texts):
        return Images(frozenset(paths), unreadable=True)
    for view in _views(texts):
        decoded = _percent_decoded(view)
        if len(_STORAGE.findall(decoded)) > len(_STORAGE.findall(view)):
            return Images(frozenset(paths), unreadable=True)  # spelled with percent escapes
        for text in {view, decoded}:
            for found in _STORAGE.finditer(text):
                path = _image_path(text, found.start())
                if path is None:
                    return Images(frozenset(paths), unreadable=True)
                paths.add(path)
    return Images(frozenset(paths), unreadable=False)


def _texts(content: str) -> set[str]:
    """Each reading of `content`, also without markup, and each of those also without CSS
    comments."""
    texts: set[str] = set()
    for reading in readings(content):
        for text in (reading, _without_markup(reading)):
            texts.add(text)
            texts.add(_without_css_comments(text))
    return texts


def _without_markup(text: str) -> str:
    """`text` without comments (`<!--` to `-->`) and tags (`<` to `>`).

    A loop over `str.find` rather than a regular expression, which would scan to the end of
    the text again for every `<` that has no `>` after it. Once a `<` has no `>` after it, no
    later one has either, so the loop stops there.
    """
    kept: list[str] = []
    start = 0
    comments_end = True  # whether a `-->` may still come
    while (opening := text.find("<", start)) >= 0:
        end = -1
        if comments_end and text.startswith("<!--", opening):
            end = text.find("-->", opening + 4)
            comments_end = end >= 0
            end = end + 3 if comments_end else -1
        if end < 0:
            end = text.find(">", opening + 1)
            if end < 0:
                break
            end += 1
        kept.append(text[start:opening])
        start = end
    kept.append(text[start:])
    return "".join(kept)


def _without_css_comments(text: str) -> str:
    """`text` without CSS comments (`/*` to `*/`), in one pass like `_without_markup`."""
    kept: list[str] = []
    start = 0
    while (opening := text.find("/*", start)) >= 0:
        end = text.find("*/", opening + 2)
        if end < 0:
            break
        kept.append(text[start:opening])
        start = end + 2
    kept.append(text[start:])
    return "".join(kept)


def _views(texts: set[str]) -> set[str]:
    """Each of `texts`, also with CSS escapes decoded, and each of those also without tabs and
    line breaks."""
    views: set[str] = set()
    for text in texts:
        for css in (text, _css_unescaped(text)):
            views.add(css)
            views.add(_URL_WHITESPACE.sub("", css))
    return views


def _css_unescaped(text: str) -> str:
    """`text` with CSS escapes decoded once."""
    return _CSS_ESCAPE.sub(_css_character, text)


def _css_character(escape: re.Match[str]) -> str:
    """The character a CSS escape stands for, as dompdf reads it: `mb_chr` makes nothing of a
    surrogate or of a code past U+10FFFF."""
    digits, character = escape.groups()
    if digits is None:
        return str(character)
    code = int(digits, 16)
    if _beyond_unicode(code):
        return ""
    return "\ufffd" if code == 0 else chr(code)


def _beyond_unicode(code: int) -> bool:
    return code > 0x10FFFF or 0xD800 <= code <= 0xDFFF


def _unsettled(text: str) -> bool:
    """Whether a CSS `url()` in `text` reads differently in different engines: it keeps a
    backslash once its escapes are decoded, or has an escape for a surrogate or a code past
    U+10FFFF, which dompdf drops and other engines replace."""
    for found in _CSS_URL.finditer(text):
        if "\\" in _css_unescaped(found[0]):
            return True
        for escape in _CSS_ESCAPE.finditer(found[0]):
            if escape[1] is not None and _beyond_unicode(int(escape[1], 16)):
                return True
    return False


def _percent_decoded(text: str) -> str:
    """`text` with percent escapes decoded until none is left to decode (at most three times)."""
    for _ in range(3):
        decoded = unquote(text)
        if decoded == text:
            break
        text = decoded
    return text


def _image_path(text: str, start: int) -> str | None:
    """The image path at `start`, where `uploads` begins, or `None` when it is no plain one."""
    image = _IMAGE_PATH.match(text, start)
    if image is None:
        return None
    url_start = start
    while url_start > 0 and not _ends_url(text[url_start - 1]):
        url_start -= 1
    if not _PREFIX.fullmatch(text, url_start, start):
        return None
    folder, month, name = image.groups()
    return f"/uploads/images/{folder}/{month}/{name}"


def _ends_url(character: str) -> bool:
    return character in _URL_DELIMITERS or character.isspace()
