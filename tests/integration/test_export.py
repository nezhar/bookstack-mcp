"""export against a real BookStack: formats, MIME types, chunks, the PDF attachment and the scope.

The scope tests also prove what the check in tools/export.py is built for: BookStack resolves page
includes in rendered exports, the markdown export of a page or chapter keeps them as written, a
book's markdown export renders the HTML pages at its top level and shows the markdown of the
others, the page id is PHP's intval of the tag's text, text around tags can join into a new tag,
and the HTML export of a chapter or book shows the id of each page and chapter in it.
"""

from __future__ import annotations

import asyncio
import base64
import re
import struct
import uuid
import zlib
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

import httpx2
import pytest
from fastmcp import Client
from mcp_types import BlobResourceContents, EmbeddedResource

from bookstack_mcp.client import BookStackClient
from bookstack_mcp.config import Settings
from bookstack_mcp.server import build_server
from bookstack_mcp.tools.export import export

from .conftest import BookStackInstance, Credentials, _expect, api

pytestmark = pytest.mark.integration

SECRET = "Outside-only export secret"  # noqa: S105 - page text that must never leak
MISSING = 999_999_999
MARKDOWN = "Lead paragraph.\n\n## Setup\n\nInstall it."


@asynccontextmanager
async def _mcp(
    bookstack: BookStackInstance, creds: Credentials | None = None, **settings: Any
) -> AsyncIterator[Client[Any]]:
    creds = creds or bookstack.admin
    async with BookStackClient(bookstack.base_url, creds.token_id, creds.token_secret) as client:
        config = Settings(
            url=bookstack.base_url,
            token_id=creds.token_id,
            token_secret=creds.token_secret,
            toolsets="files",
            _env_file=None,
            **settings,
        )
        server = build_server(config, client, await client.system(), tools=[export])
        if "scope" in settings:
            # BookStack's change times count whole seconds, and under a scope an export is
            # refused while a page it shows changed within two seconds of the check reading it.
            await asyncio.sleep(3.1)
        async with Client(server) as mcp_client:
            yield mcp_client


async def call(mcp: Client[Any], **args: Any) -> Any:
    return await mcp.call_tool("export", args)


async def out(mcp: Client[Any], **args: Any) -> dict[str, Any]:
    result = await call(mcp, **args)
    assert result.structured_content is not None
    return dict(result.structured_content)


async def error(mcp: Client[Any], **args: Any) -> str:
    result = await mcp.call_tool("export", args, raise_on_error=False)
    assert result.is_error, "export succeeded"
    return str(result.content[0].text)  # type: ignore[union-attr]


def create(admin: httpx2.Client, path: str, **body: Any) -> dict[str, Any]:
    created: dict[str, Any] = _expect(api(admin, "POST", path, json=body), 200)
    return created


def bookstack_export(admin: httpx2.Client, path: str) -> str:
    response = api(admin, "GET", path)
    assert response.status_code == 200, response.text[:300]
    return response.content.decode()


# -- formats ---------------------------------------------------------------------------


async def test_markdown_export_of_a_page(
    bookstack: BookStackInstance, admin_client: httpx2.Client, sandbox_book: int
) -> None:
    page = create(admin_client, "/pages", book_id=sandbox_book, name="MD page", markdown=MARKDOWN)
    async with _mcp(bookstack) as mcp:
        result = await out(mcp, kind="page", id=page["id"])

    assert result["mime_type"] == "text/markdown"
    assert result["content"].startswith("# MD page\n\n")
    assert MARKDOWN in result["content"]
    assert (result["name"], result["truncated"], result["next_offset"]) == ("MD page", False, None)
    assert result["url"].endswith(f"/link/{page['id']}")


async def test_markdown_export_of_a_book_has_every_page(
    bookstack: BookStackInstance, admin_client: httpx2.Client, sandbox_book: int
) -> None:
    chapter = create(admin_client, "/chapters", book_id=sandbox_book, name="Chapter one")
    create(admin_client, "/pages", book_id=sandbox_book, name="Top", markdown="Top text.")
    create(admin_client, "/pages", chapter_id=chapter["id"], name="In MD", markdown="MD text.")
    create(
        admin_client, "/pages", chapter_id=chapter["id"], name="In HTML", html="<p>HTML text.</p>"
    )
    async with _mcp(bookstack) as mcp:
        result = await out(mcp, kind="book", id=sandbox_book, format="markdown")

    assert result["mime_type"] == "text/markdown"
    expected = ["# Chapter one", "# Top", "Top text.", "# In MD", "MD text.", "# In HTML"]
    for text in [*expected, "HTML text."]:
        assert text in result["content"]


async def test_plain_text_of_a_chapter(
    bookstack: BookStackInstance, admin_client: httpx2.Client, sandbox_book: int
) -> None:
    chapter = create(admin_client, "/chapters", book_id=sandbox_book, name="Plain chapter")
    create(admin_client, "/pages", chapter_id=chapter["id"], name="First", markdown="**One**.")
    create(admin_client, "/pages", chapter_id=chapter["id"], name="Second", html="<p>Two</p>")
    async with _mcp(bookstack) as mcp:
        result = await out(mcp, kind="chapter", id=chapter["id"], format="plaintext")

    assert result["mime_type"] == "text/plain"
    assert result["content"].startswith("Plain chapter")
    for text in ("First", "One.", "Second", "Two"):
        assert text in result["content"]
    assert "**" not in result["content"]
    assert result["url"].endswith(f"/chapter/{chapter['slug']}")


async def test_html_export_of_a_page(
    bookstack: BookStackInstance, admin_client: httpx2.Client, sandbox_book: int
) -> None:
    page = create(admin_client, "/pages", book_id=sandbox_book, name="HTML", markdown=MARKDOWN)
    async with _mcp(bookstack) as mcp:
        result = await out(mcp, kind="page", id=page["id"], format="html")
    assert result["mime_type"] == "text/html"
    assert "<html" in result["content"].lower()
    assert "Install it." in result["content"]


async def test_pdf_export_is_an_embedded_resource(
    bookstack: BookStackInstance, admin_client: httpx2.Client, sandbox_book: int
) -> None:
    page = create(admin_client, "/pages", book_id=sandbox_book, name="PDF page", markdown=MARKDOWN)
    async with _mcp(bookstack) as mcp:
        result = await call(mcp, kind="page", id=page["id"], format="pdf")

    [attachment] = [c for c in result.content if isinstance(c, EmbeddedResource)]
    assert isinstance(attachment.resource, BlobResourceContents)
    assert attachment.resource.mime_type == "application/pdf"
    pdf = base64.b64decode(attachment.resource.blob)
    assert pdf.startswith(b"%PDF")
    assert result.structured_content["size_bytes"] == len(pdf)
    assert result.structured_content["mime_type"] == "application/pdf"


async def test_pdf_over_the_size_limit_fails_with_the_link(
    bookstack: BookStackInstance, admin_client: httpx2.Client, sandbox_book: int
) -> None:
    page = create(admin_client, "/pages", book_id=sandbox_book, name="Big", markdown=MARKDOWN)
    async with _mcp(bookstack, max_binary_bytes=1000) as mcp:
        message = await error(mcp, kind="page", id=page["id"], format="pdf")
    assert message.startswith("The PDF export of this page is larger than 1000 bytes")
    assert f"{bookstack.base_url}/link/{page['id']}" in message


async def test_long_export_pages_through_with_next_offset(
    bookstack: BookStackInstance, admin_client: httpx2.Client, sandbox_book: int
) -> None:
    paragraph = "Lorem ipsum dolor sit amet, consectetur adipiscing elit. " * 3
    markdown = "\n\n".join(f"{n}. {paragraph}" for n in range(300)).strip()
    page = create(admin_client, "/pages", book_id=sandbox_book, name="Long", markdown=markdown)
    whole = bookstack_export(admin_client, f"/pages/{page['id']}/export/markdown")

    parts: list[str] = []
    offset: int | None = 0
    async with _mcp(bookstack) as mcp:
        while offset is not None:
            chunk = await out(mcp, kind="page", id=page["id"], offset=offset, max_chars=20000)
            parts.append(chunk["content"])
            offset = chunk["next_offset"]
    assert len(parts) == 3
    assert "".join(parts) == whole


async def test_later_chunks_come_from_one_export_until_a_page_changes(
    bookstack: BookStackInstance, admin_client: httpx2.Client, sandbox_book: int
) -> None:
    paragraph = "Lorem ipsum dolor sit amet, consectetur adipiscing elit. " * 3
    markdown = "\n\n".join(f"{n}. {paragraph}" for n in range(300)).strip()
    create(admin_client, "/pages", book_id=sandbox_book, name="Long", markdown=markdown)
    other = create(admin_client, "/pages", book_id=sandbox_book, name="Other", markdown="Before.")
    # An export is kept only when its pages changed more than a few seconds before it.
    await asyncio.sleep(4)
    args = {"kind": "book", "id": sandbox_book, "max_chars": 20000}
    async with _mcp(bookstack) as mcp:
        first = await out(mcp, **args)
        second = await out(mcp, **args, offset=first["next_offset"])
        # BookStack's change times count whole seconds.
        await asyncio.sleep(1.1)
        edit = {"markdown": "After."}
        _expect(api(admin_client, "PUT", f"/pages/{other['id']}", json=edit), 200)
        third = await out(mcp, **args, offset=second["next_offset"])
    whole = bookstack_export(admin_client, f"/books/{sandbox_book}/export/markdown")

    assert not [note for note in second["notes"] if "new export" in note]
    assert "changed since the export earlier chunks came from" in third["notes"][0]
    assert whole[third["offset"] :].startswith(third["content"])
    assert "After." in whole and "Before." not in whole


async def test_without_the_export_permission(
    bookstack: BookStackInstance, admin_client: httpx2.Client, sandbox_book: int
) -> None:
    # The viewer role can see pages but has no "Export content" permission.
    page = create(admin_client, "/pages", book_id=sandbox_book, name="Viewer", markdown="x")
    async with _mcp(bookstack, bookstack.viewer) as mcp:
        message = await error(mcp, kind="page", id=page["id"])
    assert message.startswith("BookStack error (HTTP 403)")
    assert '"Export content" permission' in message


# -- the scope -------------------------------------------------------------------------


@dataclass(frozen=True)
class Books:
    inside: int
    outside: int
    outside_chapter: int
    outside_page: int

    @property
    def scope(self) -> str:
        return f"book:{self.inside}=read"

    @property
    def tag(self) -> str:
        return f"{{{{@{self.outside_page}}}}}"


@pytest.fixture
def books(admin_client: httpx2.Client) -> Iterator[Books]:
    """A book inside the scope and one outside it, with a chapter and a secret page."""
    word = uuid.uuid4().hex[:12]
    created: list[int] = []
    try:
        for kind in ("inside", "outside"):
            created.append(create(admin_client, "/books", name=f"Export {word} {kind}")["id"])
        chapter = create(admin_client, "/chapters", book_id=created[1], name="Outside chapter")
        secret = create(
            admin_client, "/pages", book_id=created[1], name="Secret", html=f"<p>{SECRET}</p>"
        )
        yield Books(created[0], created[1], chapter["id"], secret["id"])
    finally:
        for book_id in created:
            api(admin_client, "DELETE", f"/books/{book_id}")


def rendered(admin: httpx2.Client, page_id: int) -> str:
    """The page's html as BookStack renders it for the API user, includes resolved."""
    html: str = _expect(api(admin, "GET", f"/pages/{page_id}"), 200)["html"]
    return html


async def test_items_outside_fail_like_missing_ones(
    bookstack: BookStackInstance, books: Books
) -> None:
    async with _mcp(bookstack) as plain:
        missing = {k: await error(plain, kind=k, id=MISSING) for k in ("page", "chapter", "book")}
    outside = {"page": books.outside_page, "chapter": books.outside_chapter, "book": books.outside}
    async with _mcp(bookstack, scope=books.scope) as mcp:
        for kind, item_id in outside.items():
            for fmt in ("markdown", "pdf") if kind == "page" else ("html",):
                message = await error(mcp, kind=kind, id=item_id, format=fmt)
                assert message == missing[kind]
                assert SECRET not in message


async def test_rendered_exports_inside_the_scope_without_includes(
    bookstack: BookStackInstance, admin_client: httpx2.Client, books: Books
) -> None:
    chapter = create(admin_client, "/chapters", book_id=books.inside, name="Clean chapter")
    page = create(admin_client, "/pages", book_id=books.inside, name="Clean", markdown="Clean.")
    create(admin_client, "/pages", chapter_id=chapter["id"], name="Deeper", html="<p>Deep.</p>")
    async with _mcp(bookstack, scope=books.scope) as mcp:
        html = await out(mcp, kind="page", id=page["id"], format="html")
        text = await out(mcp, kind="page", id=page["id"], format="plaintext")
        book = await out(mcp, kind="book", id=books.inside, format="html")
        pdf = await call(mcp, kind="page", id=page["id"], format="pdf")
    # The pages are listed again after each export and must not have changed.
    assert "Clean." in html["content"] and "Clean." in text["content"]
    assert "Clean." in book["content"] and "Deep." in book["content"]
    assert pdf.structured_content["mime_type"] == "application/pdf"


async def test_chapter_and_book_exports_without_page_ids_are_refused(
    bookstack: BookStackInstance, admin_client: httpx2.Client, books: Books
) -> None:
    # Under a scope a chapter or book is exported only as HTML, which shows the id of each page
    # in it (test_html_exports_show_the_id_of_each_page_and_chapter); the other formats do not.
    chapter = create(admin_client, "/chapters", book_id=books.inside, name="Plain chapter")
    create(admin_client, "/pages", chapter_id=chapter["id"], name="Plain", markdown="Plain.")
    items = {"chapter": chapter["id"], "book": books.inside}
    async with _mcp(bookstack, scope=books.scope) as mcp:
        refusals = {
            (kind, fmt): await error(mcp, kind=kind, id=item_id, format=fmt)
            for kind, item_id in items.items()
            for fmt in ("markdown", "plaintext", "pdf")
        }
        html = [
            await out(mcp, kind=kind, id=item_id, format="html") for kind, item_id in items.items()
        ]
    async with _mcp(bookstack) as plain:
        text = await out(plain, kind="chapter", id=chapter["id"], format="plaintext")

    for (kind, fmt), message in refusals.items():
        assert message.startswith(
            f"Export refused: while BOOKSTACK_MCP_SCOPE is set, a {kind} is exported only in "
            f'format "html". Its "{fmt}" export does not show which pages it holds'
        )
    assert all("Plain." in result["content"] for result in html)
    assert "Plain." in text["content"]


async def test_html_exports_show_the_id_of_each_page_and_chapter(
    bookstack: BookStackInstance, admin_client: httpx2.Client, books: Books
) -> None:
    # The check compares these ids with the pages and chapters it read.
    chapter = create(admin_client, "/chapters", book_id=books.inside, name="Id chapter")
    top = create(admin_client, "/pages", book_id=books.inside, name="Top", markdown="Top.")
    deeper = create(admin_client, "/pages", chapter_id=chapter["id"], name="In", html="<p>In.</p>")
    async with _mcp(bookstack, scope=books.scope) as mcp:
        book = await out(mcp, kind="book", id=books.inside, format="html")
        in_chapter = await out(mcp, kind="chapter", id=chapter["id"], format="html")

    def shown(html: str) -> set[str]:
        return set(re.findall(r'<h1 id="((?:page|chapter)-[0-9]+)">', html))

    pages = {f"page-{top['id']}", f"page-{deeper['id']}"}
    assert shown(book["content"]) == {*pages, f"chapter-{chapter['id']}"}
    assert shown(in_chapter["content"]) == {f"page-{deeper['id']}"}


async def test_include_from_outside_is_refused_in_rendered_exports(
    bookstack: BookStackInstance, admin_client: httpx2.Client, books: Books
) -> None:
    page = create(
        admin_client, "/pages", book_id=books.inside, name="Includer",
        html=f"<p>Before</p><p>{books.tag}</p>",
    )  # fmt: skip
    # BookStack resolves the include as the API user, so its rendered exports show the secret.
    assert SECRET in rendered(admin_client, page["id"])
    async with _mcp(bookstack) as plain:
        for fmt in ("html", "plaintext"):
            assert SECRET in (await out(plain, kind="page", id=page["id"], format=fmt))["content"]

    async with _mcp(bookstack, scope=books.scope) as mcp:
        refusals = [
            await error(mcp, kind="page", id=page["id"], format=fmt)
            for fmt in ("html", "plaintext", "pdf")
        ]
        markdown = await out(mcp, kind="page", id=page["id"])

    for message in refusals:
        assert message.startswith(f"Export refused: page {page['id']} may contain a page include")
        assert SECRET not in message
        assert not re.search(rf"\b{books.outside_page}\b", message)
    # The markdown export keeps the tag as written.
    assert SECRET not in markdown["content"]
    assert "Before" in markdown["content"]
    assert str(books.outside_page) in markdown["content"]


async def test_includes_inside_the_scope_are_refused_too(
    bookstack: BookStackInstance, admin_client: httpx2.Client, books: Books
) -> None:
    included = create(
        admin_client, "/pages", book_id=books.inside, name="Included", markdown="Shared snippet."
    )
    page = create(
        admin_client, "/pages", book_id=books.inside, name="Host",
        markdown=f"Host text.\n\n{{{{@{included['id']}}}}}",
    )  # fmt: skip
    async with _mcp(bookstack) as plain:
        html = await out(plain, kind="page", id=page["id"], format="html")
    async with _mcp(bookstack, scope=books.scope) as mcp:
        message = await error(mcp, kind="page", id=page["id"], format="html")

    assert "Shared snippet." in html["content"]
    assert message.startswith(f"Export refused: page {page['id']} may contain a page include")


async def test_page_id_is_read_like_php_intval(
    bookstack: BookStackInstance, admin_client: httpx2.Client, books: Books
) -> None:
    # "{{@<id * 10>e-1}}" names no page by its digits, yet BookStack reads it as the outside page.
    tag = f"{{{{@{books.outside_page * 10}e-1}}}}"
    page = create(
        admin_client, "/pages", book_id=books.inside, name="Exponent", html=f"<p>{tag}</p>"
    )
    assert SECRET in rendered(admin_client, page["id"])

    async with _mcp(bookstack, scope=books.scope) as mcp:
        message = await error(mcp, kind="page", id=page["id"], format="html")
    assert message.startswith(f"Export refused: page {page['id']} may contain a page include")
    assert SECRET not in message


async def test_book_markdown_renders_html_pages_at_the_top_level(
    bookstack: BookStackInstance, admin_client: httpx2.Client, books: Books
) -> None:
    chapter = create(admin_client, "/chapters", book_id=books.inside, name="Chapter")
    create(admin_client, "/pages", book_id=books.inside, name="Top", html=f"<p>{books.tag}</p>")
    create(
        admin_client, "/pages", chapter_id=chapter["id"], name="Deep", html=f"<p>{books.tag}</p>"
    )
    book_md = bookstack_export(admin_client, f"/books/{books.inside}/export/markdown")
    chapter_md = bookstack_export(admin_client, f"/chapters/{chapter['id']}/export/markdown")
    # Only the page at the top level is rendered; the chapter's page keeps its tag.
    assert book_md.count(SECRET) == 1
    assert SECRET not in chapter_md
    assert "# Deep" in chapter_md


async def test_book_markdown_keeps_the_include_tags_of_markdown_pages(
    bookstack: BookStackInstance, admin_client: httpx2.Client, books: Books
) -> None:
    create(
        admin_client, "/pages", book_id=books.inside, name="Notes",
        markdown=f"Our notes.\n\n{books.tag}",
    )  # fmt: skip
    # A book's markdown export shows a markdown page's stored markdown, not its rendered HTML.
    book_md = bookstack_export(admin_client, f"/books/{books.inside}/export/markdown")
    assert "Our notes." in book_md
    assert books.tag in book_md
    assert SECRET not in book_md


async def test_text_that_joins_into_an_include_is_refused(
    bookstack: BookStackInstance, admin_client: httpx2.Client, books: Books
) -> None:
    section = create(
        admin_client, "/pages", book_id=books.inside, name="Section",
        html=f'<p id="bkmrk-part">{books.outside_page}</p>',
    )  # fmt: skip
    block = create(admin_client, "/pages", book_id=books.inside, name="Block", html="<p>Block</p>")
    host = create(
        admin_client, "/pages", book_id=books.inside, name="Joiner",
        html=f"<p><b>{{{{@{{{{@{section['id']}#bkmrk-part}}}}}}}}{{{{@{block['id']}}}}}</b></p>",
    )  # fmt: skip
    # No tag in any page names the outside page, yet BookStack includes it: the section's
    # text joins the "{{@" and "}}" around its tag once the block include splits the paragraph.
    assert SECRET in rendered(admin_client, host["id"])

    async with _mcp(bookstack, scope=books.scope) as mcp:
        message = await error(mcp, kind="page", id=host["id"], format="html")
    assert message.startswith(f"Export refused: page {host['id']} may contain a page include")
    assert SECRET not in message


@pytest.mark.parametrize("between", ["</", "</b></"], ids=["lone", "beside-an-end-tag"])
async def test_markup_libxml2_drops_in_a_page_saved_elsewhere_is_refused(
    bookstack: BookStackInstance,
    admin_client: httpx2.Client,
    books: Books,
    tinker: Callable[[str], str],
    between: str,
) -> None:
    # As libxml2 2.9 saves it: one comment. libxml2 2.13 ends the comment at "<!--->", leaves
    # the end tag out of the text and drops the "</", which no name follows, so the text after
    # it reads "{{@<id>}}".
    stored = f"<p>Intro</p><p><!--->{{{between}{{@{books.outside_page}}}}}--></p>"
    host = create(admin_client, "/pages", book_id=books.inside, name="Moved", html="<p>x</p>")
    output = tinker(
        'echo "rows=" . \\Illuminate\\Support\\Facades\\DB::table("entity_page_data")'
        f'->where("page_id", {host["id"]})->update(["html" => \'{stored}\']) . PHP_EOL;'
        'echo "libxml=" . LIBXML_DOTTED_VERSION . PHP_EOL;'
    )
    assert "rows=1" in output, output
    if "libxml=2.13." in output:  # the libxml2 of the linuxserver images
        assert SECRET in rendered(admin_client, host["id"])

    async with _mcp(bookstack, scope=books.scope) as mcp:
        message = await error(mcp, kind="page", id=host["id"], format="html")
    assert message.startswith(f"Export refused: page {host['id']} may contain a page include")
    assert SECRET not in message


def png() -> bytes:
    """A valid PNG of one pixel."""

    def chunk(kind: bytes, data: bytes) -> bytes:
        checksum = zlib.crc32(kind + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", checksum)

    header = struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0)
    pixels = zlib.compress(b"\x00\xff\x00\x00")
    return (
        b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", pixels) + chunk(b"IEND", b"")
    )


def upload(admin: httpx2.Client, page_id: int) -> dict[str, Any]:
    """A gallery image uploaded to the page."""
    response = api(
        admin,
        "POST",
        "/image-gallery",
        data={"type": "gallery", "uploaded_to": str(page_id)},
        files={"image": ("dot.png", png(), "image/png")},
    )
    image: dict[str, Any] = _expect(response, 200)
    return image


async def test_image_of_a_page_outside_is_refused_in_html_and_pdf(
    bookstack: BookStackInstance, admin_client: httpx2.Client, books: Books
) -> None:
    image = upload(admin_client, books.outside_page)
    url = image["url"]
    page = create(
        admin_client, "/pages", book_id=books.inside, name="Pictured",
        html=f'<p><img src="{url}"></p>',
    )  # fmt: skip
    # BookStack embeds the image of the outside page in the HTML export of the inside one.
    async with _mcp(bookstack) as plain:
        html = (await out(plain, kind="page", id=page["id"], format="html"))["content"]
    assert "data:image/png;base64," in html and url not in html

    async with _mcp(bookstack, scope=books.scope) as mcp:
        refusals = [
            await error(mcp, kind="page", id=page["id"], format=fmt) for fmt in ("html", "pdf")
        ]
        text = await out(mcp, kind="page", id=page["id"], format="plaintext")
    for message in refusals:
        assert message.startswith(f"Export refused: page {page['id']} shows an image from ")
        assert not re.search(rf"\b{books.outside_page}\b", message)
    assert text["mime_type"] == "text/plain"


def pdf_bytes(result: Any) -> bytes:
    [attachment] = [b for b in result.content if isinstance(b, EmbeddedResource)]
    assert isinstance(attachment.resource, BlobResourceContents)
    return base64.b64decode(attachment.resource.blob)


async def test_storage_path_the_pdf_engine_resolves_is_refused(
    bookstack: BookStackInstance, admin_client: httpx2.Client, books: Books
) -> None:
    image = upload(admin_client, books.outside_page)
    path = str(image["path"]).lstrip("/")
    hidden = path.replace("uploads/images/", "uploads/./images/", 1)
    page = create(
        admin_client, "/pages", book_id=books.inside, name="Hidden picture",
        html=f'<p><img src="{hidden}"></p>',
    )  # fmt: skip
    # containHtml leaves this src alone, but dompdf resolves it to the outside page's image.
    async with _mcp(bookstack) as plain:
        pdf = pdf_bytes(await call(plain, kind="page", id=page["id"], format="pdf"))
    assert b"/Subtype /Image" in pdf

    async with _mcp(bookstack, scope=books.scope) as mcp:
        for fmt in ("html", "pdf"):
            message = await error(mcp, kind="page", id=page["id"], format=fmt)
            assert message.startswith(f"Export refused: page {page['id']} shows an image from ")


async def test_image_of_a_page_inside_is_embedded(
    bookstack: BookStackInstance, admin_client: httpx2.Client, books: Books
) -> None:
    owner = create(admin_client, "/pages", book_id=books.inside, name="Owner", html="<p>x</p>")
    image = upload(admin_client, owner["id"])
    url = image["url"]
    page = create(
        admin_client, "/pages", book_id=books.inside, name="Borrower",
        html=f'<p><img src="{url}"></p>',
    )  # fmt: skip
    async with _mcp(bookstack, scope=books.scope) as mcp:
        html = (await out(mcp, kind="page", id=page["id"], format="html"))["content"]
        pdf = await call(mcp, kind="page", id=page["id"], format="pdf")
    assert "data:image/png;base64," in html and url not in html
    assert pdf.structured_content["mime_type"] == "application/pdf"
