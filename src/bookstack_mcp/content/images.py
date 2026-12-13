"""The BookStack images an HTML or PDF export would embed, found in stored HTML.

`ExportFormatter::containHtml` (BookStack 26.05 and 26.09) replaces the `src` of every `<img>` in
an HTML or PDF export with the image file itself, as a data URL, whenever
`ImageStorage::urlToPath` maps the URL into `uploads/images`: a relative `uploads/images/...`, or
an absolute URL under the instance's or the storage URL's `uploads/images/`, in any letter case.
It reads the file whichever page the image belongs to, and its regular expression also takes
`<img ... src=...>` written inside attribute values or text. The PDF engine then embeds what is
left: dompdf reads files under `public/` for an `<img>` or a CSS `url()` (with CSS comments
removed), and resolves `.`, `..` and `//` in the path itself, so `uploads/./images/...` reaches
the same file; with untrusted server fetching on, it also fetches URLs, which the web server
percent-decodes.

`find_images` therefore takes every `uploads` followed by `/`, `\\` or `%`, in any letter case, as
a reference into BookStack's storage. It looks for them in the content as stored and with
character references decoded, each also without markup, without CSS comments, without tabs and
line breaks, and percent-decoded. Each one must be a plain gallery or drawing path,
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
_MARKUP = re.compile(r"<!--.*?-->|<[^>]*>", re.DOTALL)
_CSS_COMMENT = re.compile(r"/\*.*?\*/", re.DOTALL)
# URL parsers (WHATWG, as in WebKit) drop tabs and line breaks anywhere in a URL.
_URL_WHITESPACE = re.compile(r"[\t\n\r]")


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
    for view in _views(content):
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


def _views(content: str) -> set[str]:
    """Each reading of `content`, also without markup, each of those also without CSS comments,
    and each of those also without tabs and line breaks."""
    views: set[str] = set()
    for reading in readings(content):
        for text in (reading, _MARKUP.sub("", reading)):
            for css in (text, _CSS_COMMENT.sub("", text)):
                views.add(css)
                views.add(_URL_WHITESPACE.sub("", css))
    return views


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
