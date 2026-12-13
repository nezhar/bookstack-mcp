"""The BookStack images an HTML or PDF export would embed, found in stored HTML.

`ExportFormatter::containHtml` (BookStack 26.05 and 26.09) replaces the `src` of every `<img>` in
an HTML or PDF export with the image file itself, as a data URL, whenever
`ImageStorage::urlToPath` maps the URL into `uploads/images`: a relative `uploads/images/...`, or
an absolute URL under the instance's or the storage URL's `uploads/images/`, in any letter case.
It reads the file whichever page the image belongs to, and its regular expression also takes
`<img ... src=...>` written inside attribute values or text.

`find_images` therefore looks at every `uploads/images` in the content, in any letter case, as
stored and with character references decoded. Each one must be a plain gallery or drawing path,
`/gallery/<year>-<month>/<file>` or `/drawio/...`, possibly in a `thumbs-` or `scaled-` folder,
followed by a quote; it then names the image stored at that path without the folder, as
BookStack's own image access check reads it. Anything else, such as a query string, `..` or a
path outside those folders, makes the content unreadable: the caller cannot match that reference
to an image and refuses.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from bookstack_mcp.content.includes import readings

__all__ = ["Images", "find_images"]

_STORAGE = re.compile("uploads/images", re.IGNORECASE)
_IMAGE_PATH = re.compile(
    r"/(gallery|drawio)/([0-9]{4}-[0-9]{2})/(?:(?:thumbs|scaled)-[0-9]*-[0-9]*/)?"
    r"([A-Za-z0-9][A-Za-z0-9_.-]*)(?=[\"'])"
)


@dataclass(frozen=True, slots=True)
class Images:
    """The BookStack images some stored HTML refers to."""

    paths: frozenset[str]
    """Each image's stored path, such as `/uploads/images/gallery/2026-12/photo.png`."""
    unreadable: bool
    """A reference into `uploads/images` that is no plain image path."""


def find_images(content: str) -> Images:
    """The images in `uploads/images` that `content`, stored HTML, refers to."""
    paths: set[str] = set()
    for reading in readings(content):
        for found in _STORAGE.finditer(reading):
            image = _IMAGE_PATH.match(reading, found.end())
            if image is None:
                return Images(frozenset(paths), unreadable=True)
            folder, month, name = image.groups()
            paths.add(f"/uploads/images/{folder}/{month}/{name}")
    return Images(frozenset(paths), unreadable=False)
