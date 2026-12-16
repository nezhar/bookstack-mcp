"""The file name upload_image sends: one `Str::slug` leaves as it is, short enough for the URL."""

from __future__ import annotations

import re

import pytest

from bookstack_mcp.fetch.guarded import ImageType, sniff_image
from bookstack_mcp.tools.images import MAX_FILE_STEM, URL_COLUMN_CHARS, upload_filename

BASE = "https://docs.example.com"


def kind(head: bytes) -> ImageType:
    found = sniff_image(head + bytes(16))
    assert found is not None
    return found


PNG = kind(b"\x89PNG\r\n\x1a\n")
JPEG = kind(b"\xff\xd8\xff\xe0")
SLUG = re.compile(r"[a-z0-9]+(-[a-z0-9]+)*\.(png|jpg|gif|webp|avif)")
"""What `Str::slug` (and so `ImageStorage::cleanImageFileName`) gives back unchanged."""


@pytest.mark.parametrize(
    ("name", "image", "filename"),
    [
        ("Diagram.png", PNG, "diagram.png"),
        ("Network map v2.PNG", JPEG, "network-map-v2.jpg"),  # the type's own extension
        ("photo.jpeg", JPEG, "photo.jpg"),
        ("report.final", PNG, "report-final.png"),  # not an image extension: part of the stem
        ("Übersicht \u2013 café_01", PNG, "ubersicht-cafe-01.png"),
        ("Схема сети", PNG, "image.png"),
        ("Схема сети 2026", PNG, "2026.png"),
        ("网络图" * 60, PNG, "image.png"),
        ("...", PNG, "image.png"),
        ("a" * 200, PNG, "a" * MAX_FILE_STEM + ".png"),
        (f"{'a' * 59} b", PNG, "a" * 59 + ".png"),  # no hyphen left at the cut
    ],
)
def test_upload_filename(name: str, image: ImageType, filename: str) -> None:
    assert upload_filename(name, image, BASE) == filename


def test_a_long_base_url_shortens_the_stem() -> None:
    base = "https://" + "d" * 100 + ".example"  # 116 characters
    filename = upload_filename("a" * 200, PNG, base + "/")
    # The URL: base, /uploads/images/gallery/YYYY-MM/, 17 random characters with secure images
    # and 6 for name clashes, then the file name.
    assert len(base) + 32 + 17 + 6 + len(filename) == URL_COLUMN_CHARS
    assert upload_filename("a" * 200, PNG, "https://" + "d" * 200) == "image.png"


@pytest.mark.parametrize(
    "name",
    [
        "Straße & Brücke (2026).png",
        "ⓐⓑⓒ ﬁle ①②",
        "emoji 🎉 party.gif",
        "tab\there\nnewline",
        "--a--b--",
        "İstanbul ǅ ß",
        "カタカナ_ひらがな-漢字.webp",
        "a.b.c.d.png",
        "  spaced   out  ",
        "́́́",
    ],
)
def test_the_name_is_one_str_slug_keeps(name: str) -> None:
    filename = upload_filename(name, PNG, BASE)
    assert SLUG.fullmatch(filename), filename
    assert len(filename) <= MAX_FILE_STEM + len(".png")
