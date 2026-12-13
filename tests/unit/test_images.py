"""find_images: the BookStack images an HTML or PDF export would embed, or unreadable."""

from __future__ import annotations

import pytest

from bookstack_mcp.content.images import find_images

PHOTO = "/uploads/images/gallery/2026-12/photo.png"


@pytest.mark.parametrize(
    "content",
    [
        f'<img src="{PHOTO}">',
        f"<img src='{PHOTO}'>",
        f'<img src="https://docs.example.com{PHOTO}">',
        '<img src="uploads/images/gallery/2026-12/photo.png">',
        # BookStack's own markup: the full image linked, a scaled copy shown.
        f'<a href="https://docs.example.com{PHOTO}"><img '
        'src="https://docs.example.com/uploads/images/gallery/2026-12/scaled-1680-/photo.png"></a>',
        '<img src="/uploads/images/gallery/2026-12/thumbs-150-150/photo.png">',
        # urlToPath compares the start in any letter case.
        '<img src="HTTPS://DOCS.EXAMPLE.COM/UPLOADS/IMAGES/gallery/2026-12/photo.png">',
        # libxml2 decodes references in attribute values.
        '<img src="/uploads&#47;images/gallery/2026-12/photo.png">',
        # containHtml's regular expression also finds an <img> written as text.
        f'<p>&lt;img src="{PHOTO}"&gt;</p>',
    ],
)
def test_image_paths(content: str) -> None:
    found = find_images(content)
    assert (found.paths, found.unreadable) == ({PHOTO}, False)


def test_drawings_and_several_images() -> None:
    drawing = "/uploads/images/drawio/2026-11/drawing-1.png"
    content = f'<div drawio-diagram="4"><img src="{drawing}"></div><img src="{PHOTO}">'
    assert find_images(content).paths == {drawing, PHOTO}


@pytest.mark.parametrize(
    "content",
    [
        f'<img src="{PHOTO}?v=2">',
        '<img src="/uploads/images/gallery/2026-12/../2026-11/photo.png">',
        '<img src="/uploads/images/gallery/2026-12/thumbs-150-150/../../2026-11/photo.png">',
        f"<img src={PHOTO}>",
        f'<img src="{PHOTO} /x.png">',
        '<img src="/uploads/images/user/2026-12/avatar.png">',
        '<img src="/uploads/images/cover_book/2026-12/cover.png">',
        '<img src="/uploads/imagesX/gallery/2026-12/photo.png">',
        '<img src="/uploads/images/Gallery/2026-12/photo.png">',
        '<img src="/uploads/images/gallery/2026-12/%2e%2e/photo.png">',
        '<img src="/uploads/images/gallery\\2026-12\\photo.png">',
        "<p>Files are kept in uploads/images on the server.</p>",
        f"<p>src=&quot;{PHOTO}&quot;</p>",
    ],
)
def test_references_that_are_no_plain_image_path_are_unreadable(content: str) -> None:
    assert find_images(content).unreadable


@pytest.mark.parametrize(
    "content",
    ["", "<p>No images.</p>", '<img src="https://other.example.com/logo.png">', "<img src=x>"],
)
def test_content_without_stored_images(content: str) -> None:
    found = find_images(content)
    assert (found.paths, found.unreadable) == (frozenset(), False)
