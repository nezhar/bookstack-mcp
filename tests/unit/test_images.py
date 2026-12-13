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
        # BookStack in a subfolder, or on another port.
        f'<img src="https://docs.example.com/wiki{PHOTO}">',
        f'<img src="http://localhost:6875{PHOTO}">',
        # dompdf removes CSS comments before it reads url().
        "<div style=\"background:url('upl/**/oads/images/gallery/2026-12/photo.png')\"></div>",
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


HIDDEN = "gallery/2026-12/secret.jpg"


@pytest.mark.parametrize(
    "src",
    [
        # dompdf resolves these paths under public/ to uploads/images/gallery/2026-12/secret.jpg,
        # which containHtml leaves alone: they do not start with "uploads/images".
        f"uploads/./images/{HIDDEN}",
        f"uploads//images/{HIDDEN}",
        f"/uploads/./images/{HIDDEN}",
        f" uploads/./images/{HIDDEN}",
        f"dist/../uploads/images/{HIDDEN}",
        f"./uploads/images/{HIDDEN}",
        "/uploads/images/gallery/./2026-12/secret.jpg",
        f"file:///var/www/bookstack/public/uploads/images/{HIDDEN}",
        f"//docs.example.com/uploads/images/{HIDDEN}",
        # With untrusted server fetching on, the web server decodes percent escapes.
        f"https://docs.example.com/uploads/%69mages/{HIDDEN}",
        f"https://docs.example.com/uploads%2Fimages/{HIDDEN}",
        f"https://docs.example.com/upl%6Fads/images/{HIDDEN}",
        f"https://docs.example.com/%2e%2e/uploads/images/{HIDDEN}",
        f"https://docs.example.com/upl%256Fads/images/{HIDDEN}",
        # Backslashes, and the word spelled with references or split by markup.
        "uploads\\images\\gallery\\2026-12\\secret.jpg",
        f"x\\uploads/images/{HIDDEN}",
        f"upl&#111;ads/./images/{HIDDEN}",
        # URL parsers drop tabs and line breaks.
        f"https://docs.example.com/upl&#9;oads/./images/{HIDDEN}",
        f"https://docs.example.com/uploads/.\n/images/{HIDDEN}",
    ],
)
def test_paths_the_pdf_engine_resolves_into_storage_are_unreadable(src: str) -> None:
    assert find_images(f'<img src="{src}">').unreadable
    assert find_images(f"<div style=\"background-image:url('{src}')\"></div>").unreadable


@pytest.mark.parametrize(
    "content",
    [
        f"<div style=\"background:url('upl/**/oads/./images/{HIDDEN}')\"></div>",
        f"<style>p {{ background: url('up/* x */loads//images/{HIDDEN}') }}</style>",
        f"<p>upl<b></b>oads/./images/{HIDDEN}</p>",
        f"<p>upl<!-- x -->oads/./images/{HIDDEN}</p>",
        f"<p>upl<!-- x >oads/./images/{HIDDEN}</p>",
        "<p>Upload them to uploads/ first.</p>",
    ],
)
def test_storage_paths_hidden_from_the_plain_text_are_unreadable(content: str) -> None:
    assert find_images(content).unreadable


@pytest.mark.parametrize(
    "url",
    [
        # dompdf decodes CSS escapes in a `content: url()`, and embeds the image.
        f"upl\\6f ads/images/{HIDDEN}",
        f"upl\\6F ads/images/{HIDDEN}",
        f"upl\\00006fads/images/{HIDDEN}",
        f"\\75 ploads/images/{HIDDEN}",
        f"upl\\oads/images/{HIDDEN}",
        f"upl\\6f\tads/images/{HIDDEN}",
        f"upl\\6f\nads/images/{HIDDEN}",
        f"upl\\6f\r\nads/images/{HIDDEN}",
        f"upl\\6f\x0bads/images/{HIDDEN}",
        f"upl\\6/**/f ads/images/{HIDDEN}",
        f"/upl\\6f ads/images/{HIDDEN}",
        f"https://docs.example.com/upl\\6f ads/images/{HIDDEN}",
        # A line break escaped: dompdf keeps it, other engines drop it.
        f"upl\\\noads/images/{HIDDEN}",
    ],
)
def test_css_escapes_are_decoded(url: str) -> None:
    found = find_images(f'<style>p::before{{content:url("{url}")}}</style><p>x</p>')
    assert (found.paths, found.unreadable) == ({f"/uploads/images/{HIDDEN}"}, False)


@pytest.mark.parametrize(
    "content",
    [
        # dompdf decodes escapes twice over: "\\\\6f " becomes "o".
        f'<style>p::before{{content:url("upl\\\\6f ads/images/{HIDDEN}")}}</style>',
        f"<style>p::before{{content:url('upl\\\\6f ads/images/{HIDDEN}')}}</style>",
        f"<style>p::before{{content:url(upl\\\\6f ads/images/{HIDDEN})}}</style>",
        f'<style>p::before{{content:url("upl\\/**/\\6f ads/images/{HIDDEN}")}}</style>',
        f'<style>p::before{{content:URL("upl\\\\6f ads/images/{HIDDEN}")}}</style>',
        f'<p style="background:url(&quot;upl\\\\6f ads/images/{HIDDEN}&quot;)">x</p>',
        # A path escaped into storage, then a dot segment or no quote.
        f'<style>p::before{{content:url("upl\\6f ads/./images/{HIDDEN}")}}</style>',
        f"<style>p::before{{content:url(upl\\6f ads/images/{HIDDEN})}}</style>",
        # A path the escapes leave unclear is unreadable, even outside storage.
        '<style>p{background:url("C:\\\\images\\\\x.png")}</style>',
        # dompdf drops an escape for a surrogate or past U+10FFFF; other engines replace it.
        f'<style>p::before{{content:url("upl\\110000 oads/images/{HIDDEN}")}}</style>',
        f'<style>p::before{{content:url("upl\\FFFFFFoads/images/{HIDDEN}")}}</style>',
        f'<style>p::before{{content:url("upl\\D800 oads/images/{HIDDEN}")}}</style>',
        f"<style>p::before{{content:url(upl\\dfff oads/images/{HIDDEN})}}</style>",
    ],
)
def test_css_escapes_engines_read_differently_are_unreadable(content: str) -> None:
    assert find_images(content).unreadable


def test_css_escapes_dompdf_drops_are_dropped() -> None:
    # dompdf does not take u\72l( for url(, but it reads every escape this way.
    content = f'<style>p::before{{content:u\\72l("upl\\D800 oads/images/{HIDDEN}")}}</style>'
    assert find_images(content).paths == {f"/uploads/images/{HIDDEN}"}


@pytest.mark.parametrize(
    "content",
    [
        "",
        "<p>No images.</p>",
        # Backslashes outside a url(), and escapes a url() settles.
        '<pre>C:\\Users\\me\\uploads.txt and printf("\\\\n")</pre>',
        '<style>p{background:url("a\\2e png")}</style>',
        '<img src="https://other.example.com/logo.png">',
        "<img src=x>",
        # The word alone, not followed by a path, reaches no file.
        "<p>Large uploads are slow. Check your uploads, then retry the uploads.</p>",
        "<p>uploads</p>",
    ],
)
def test_content_without_stored_images(content: str) -> None:
    found = find_images(content)
    assert (found.paths, found.unreadable) == (frozenset(), False)
