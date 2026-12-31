"""list_images, read_image, upload_image and update_image against a real BookStack."""

from __future__ import annotations

import base64
import struct
import uuid
import zlib
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx2
import pytest
from fastmcp import Client
from fastmcp.client.client import CallToolResult
from mcp_types import BlobResourceContents, EmbeddedResource, ImageContent

from bookstack_mcp.client import BookStackClient
from bookstack_mcp.config import Settings
from bookstack_mcp.server import build_server
from bookstack_mcp.tools import discover_tools

from .conftest import BookStackInstance, _expect, api

pytestmark = pytest.mark.integration

TOOLS = {"list_images", "read_image", "upload_image", "update_image"}
SECRET = "Outside-only org chart"  # noqa: S105 - an image name that must never leak
MISSING = 999_999_999
MISSING_IMAGE = "BookStack error (HTTP 404): The requested resource could not be found."


def png(width: int, height: int, rgb: bytes) -> bytes:
    """A valid PNG of one colour."""

    def chunk(kind: bytes, data: bytes) -> bytes:
        checksum = zlib.crc32(kind + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", checksum)

    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    pixels = zlib.compress((b"\x00" + rgb * width) * height)
    return (
        b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", pixels) + chunk(b"IEND", b"")
    )


RED = png(1, 1, b"\xff\x00\x00")
BLUE = png(2, 1, b"\x00\x00\xff")


def b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


@asynccontextmanager
async def _mcp(bookstack: BookStackInstance, **settings: Any) -> AsyncIterator[Client[Any]]:
    """A server with every tool and the `files` toolset, as the admin; `settings` override."""
    creds = bookstack.admin
    async with BookStackClient(bookstack.base_url, creds.token_id, creds.token_secret) as client:
        config = Settings(
            url=bookstack.base_url,
            token_id=creds.token_id,
            token_secret=creds.token_secret,
            toolsets="files",
            _env_file=None,
            **settings,
        )
        server = build_server(config, client, await client.system(), tools=discover_tools())
        async with Client(server) as mcp_client:
            yield mcp_client


async def call(mcp: Client[Any], tool: str, **args: Any) -> dict[str, Any]:
    result = await mcp.call_tool(tool, args)
    assert result.structured_content is not None
    return dict(result.structured_content)


async def error(mcp: Client[Any], tool: str, **args: Any) -> str:
    result = await mcp.call_tool(tool, args, raise_on_error=False)
    assert result.is_error, f"{tool} succeeded"
    return str(result.content[0].text)  # type: ignore[union-attr]


async def picture(mcp: Client[Any], image_id: int) -> bytes:
    """The file read_image returns as image content."""
    result = await mcp.call_tool("read_image", {"id": image_id})
    [block] = [b for b in result.content if isinstance(b, ImageContent)]
    assert block.mime_type == "image/png"
    return base64.b64decode(block.data)


def _page(admin: httpx2.Client, book_id: int, name: str = "Images") -> int:
    body = {"book_id": book_id, "name": name, "markdown": "A page with images."}
    return int(_expect(api(admin, "POST", "/pages", json=body), 200)["id"])


def _images(admin: httpx2.Client, page_id: int) -> list[dict[str, Any]]:
    params = {"filter[uploaded_to]": page_id, "sort": "id"}
    rows: list[dict[str, Any]] = _expect(api(admin, "GET", "/image-gallery", params=params), 200)[
        "data"
    ]
    return rows


def _upload(admin: httpx2.Client, page_id: int, name: str) -> int:
    """An image uploaded to the page through BookStack's API."""
    response = api(
        admin,
        "POST",
        "/image-gallery",
        data={"type": "gallery", "uploaded_to": str(page_id), "name": name},
        files={"image": ("dot.png", RED, "image/png")},
    )
    return int(_expect(response, 200)["id"])


@pytest.fixture
def page_id(admin_client: httpx2.Client, sandbox_book: int) -> int:
    return _page(admin_client, sandbox_book)


async def test_upload_list_read_rename_and_replace(
    bookstack: BookStackInstance, admin_client: httpx2.Client, page_id: int
) -> None:
    async with _mcp(bookstack) as mcp:
        uploaded = await call(mcp, "upload_image", page_id=page_id, source=b64(RED), name="Dot")
        listed = await call(mcp, "list_images", page_id=page_id)
        first = await picture(mcp, uploaded["id"])
        details = await call(mcp, "read_image", id=uploaded["id"], include_data=False)
        updated = await call(
            mcp, "update_image", id=uploaded["id"], name="Blue dot", source=b64(BLUE)
        )
        second = await picture(mcp, uploaded["id"])

    assert (uploaded["name"], uploaded["type"], uploaded["uploaded_to"]) == (
        "Dot",
        "gallery",
        page_id,
    )
    assert uploaded["url"].startswith(f"{bookstack.base_url}/uploads/images/gallery/")
    assert uploaded["url"].endswith("dot.png")
    assert uploaded["markdown"].startswith("![Dot](")
    assert uploaded["notes"] == []
    assert [(i["id"], i["name"]) for i in listed["images"]] == [(uploaded["id"], "Dot")]
    assert listed["total"] == 1
    assert first == RED
    assert (details["returned"], details["url"]) == ("metadata", uploaded["url"])
    # The new name proves BookStack took the POST with _method=PUT as an update.
    assert (updated["id"], updated["name"], updated["url"]) == (
        uploaded["id"],
        "Blue dot",
        uploaded["url"],
    )
    assert second == BLUE
    assert [i["name"] for i in _images(admin_client, page_id)] == ["Blue dot"]


DATA = Path(__file__).parent / "data"
"""`bookstack-*` are BookStack's own test images (tests/test-data at v26.05.5), under the MIT
License in `data/LICENSE.BookStack` (Copyright (c) 2015-2026, Dan Brown and the BookStack
project contributors); `pixel.webp` is a lossless WebP of one pixel."""


def _returned(result: CallToolResult) -> tuple[str, bytes]:
    """The type and content of the file `read_image` returned."""
    for block in result.content:
        if isinstance(block, ImageContent):
            return block.mime_type, base64.b64decode(block.data)
        if isinstance(block, EmbeddedResource) and isinstance(block.resource, BlobResourceContents):
            return str(block.resource.mime_type), base64.b64decode(block.resource.blob)
    raise AssertionError("read_image returned no file")


async def test_every_image_type_and_a_drawing(
    bookstack: BookStackInstance, admin_client: httpx2.Client, page_id: int
) -> None:
    # BookStack checks the file name's extension and the type of the content (`mimes`).
    cases = [
        ("Photo", (DATA / "bookstack-test-image.jpg").read_bytes(), "gallery", "image/jpeg"),
        ("Moving", (DATA / "bookstack-animated.gif").read_bytes(), "gallery", "image/gif"),
        ("Pixel", (DATA / "pixel.webp").read_bytes(), "gallery", "image/webp"),
        ("Sequence", (DATA / "bookstack-animated.avif").read_bytes(), "gallery", "image/avif"),
        ("Diagram", RED, "drawio", "image/png"),
    ]
    async with _mcp(bookstack) as mcp:
        uploads = [
            await call(mcp, "upload_image", page_id=page_id, source=b64(data), name=name, type=kind)
            for name, data, kind, _ in cases
        ]
        files = [_returned(await mcp.call_tool("read_image", {"id": u["id"]})) for u in uploads]
    endings = ["photo.jpg", "moving.gif", "pixel.webp", "sequence.avif", "diagram.png"]
    assert [u["url"][-len(e) :] for u, e in zip(uploads, endings, strict=True)] == endings
    assert [u["notes"] for u in uploads] == [[]] * len(cases)
    assert files == [(mime, data) for _, data, _, mime in cases]
    stored = [(i["name"], i["type"]) for i in _images(admin_client, page_id)]
    assert stored == [(name, kind) for name, _, kind, _ in cases]


async def test_data_url_and_long_names_in_other_scripts(
    bookstack: BookStackInstance, admin_client: httpx2.Client, page_id: int
) -> None:
    # BookStack spells such names in Latin letters for the stored file (Str::slug), several
    # per character: the file name sent must keep the stored URL whole.
    names = [("Схема сети " * 17).strip()[:180], "网络拓扑图" * 36, "Café " + "Ä" * 175]
    async with _mcp(bookstack) as mcp:
        uploads = [
            await call(
                mcp,
                "upload_image",
                page_id=page_id,
                source=f"data:image/png;base64,{b64(RED)}",
                name=name,
            )
            for name in names
        ]
        pictures = [await picture(mcp, u["id"]) for u in uploads]
    assert [len(name) for name in names] == [180, 180, 180]
    assert [u["notes"] for u in uploads] == [[], [], []]
    assert [u["name"] for u in uploads] == names
    assert pictures == [RED, RED, RED]
    stored = {row["id"]: row for row in _images(admin_client, page_id)}
    for upload in uploads:
        row = stored[upload["id"]]
        assert row["name"] == upload["name"]
        assert row["url"] == upload["url"]
        assert row["path"] in row["url"]
        assert len(row["url"]) < 191


async def test_url_pointing_at_a_private_address_is_refused(
    bookstack: BookStackInstance, admin_client: httpx2.Client, page_id: int
) -> None:
    async with _mcp(bookstack) as mcp:
        loopback = await error(
            mcp, "upload_image", page_id=page_id, source="http://127.0.0.1/logo.png"
        )
        metadata = await error(
            mcp, "upload_image", page_id=page_id, source="http://169.254.169.254/latest/meta-data/"
        )
        named = await error(mcp, "upload_image", page_id=page_id, source="http://localhost/a.png")
    assert loopback == (
        "Refused the URL: 127.0.0.1 is a loopback address; only public addresses can be fetched."
    )
    assert metadata.startswith("Refused the URL: 169.254.169.254 is a link-local address;")
    assert named.startswith("Refused the URL: localhost resolves to a loopback address;")
    assert _images(admin_client, page_id) == []


async def test_replacing_with_another_type_is_refused(
    bookstack: BookStackInstance, admin_client: httpx2.Client, page_id: int
) -> None:
    image_id = _upload(admin_client, page_id, "Dot")
    jpeg = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xd9"
    async with _mcp(bookstack) as mcp:
        message = await error(mcp, "update_image", id=image_id, name="New", source=b64(jpeg))
        unchanged = await picture(mcp, image_id)
    assert message.startswith(f"source is a JPEG image, but image {image_id} is a .png file;")
    assert unchanged == RED
    assert [i["name"] for i in _images(admin_client, page_id)] == ["Dot"]


async def test_missing_items(bookstack: BookStackInstance) -> None:
    async with _mcp(bookstack) as mcp:
        listed = await call(mcp, "list_images", page_id=MISSING)
        read = await error(mcp, "read_image", id=MISSING)
        update = await error(mcp, "update_image", id=MISSING, name="New")
        upload = await error(mcp, "upload_image", page_id=MISSING, source=b64(RED))
    assert (listed["images"], listed["total"]) == ([], 0)
    assert read.startswith(MISSING_IMAGE)
    assert update.startswith(MISSING_IMAGE)
    assert upload.startswith("BookStack error (HTTP 404): Page not found.")


async def test_read_only_mode_keeps_the_read_tools(
    bookstack: BookStackInstance, admin_client: httpx2.Client, page_id: int
) -> None:
    image_id = _upload(admin_client, page_id, "Dot")
    async with _mcp(bookstack, read_only=True) as mcp:
        names = {t.name for t in await mcp.list_tools()}
        listed = await call(mcp, "list_images", page_id=page_id)
        refused = await mcp.call_tool(
            "update_image", {"id": image_id, "name": "New"}, raise_on_error=False
        )
    assert names & TOOLS == {"list_images", "read_image"}
    assert [i["id"] for i in listed["images"]] == [image_id]
    assert refused.is_error
    assert [i["name"] for i in _images(admin_client, page_id)] == ["Dot"]


# -- scope -----------------------------------------------------------------------------


@dataclass(frozen=True)
class Library:
    read_book: int
    write_book: int
    read_page: int
    write_page: int
    outside_page: int
    read_image: int
    outside_image: int

    @property
    def scope(self) -> str:
        return f"book:{self.read_book}=read,book:{self.write_book}=write"


@pytest.fixture
def library(admin_client: httpx2.Client) -> Iterator[Library]:
    """Books "read", "write" and "outside" with a page each; images on the "read" and
    "outside" pages."""
    word = uuid.uuid4().hex[:12]
    books: list[int] = []
    try:
        for kind in ("read", "write", "outside"):
            book = api(admin_client, "POST", "/books", json={"name": f"Images {word} {kind}"})
            books.append(int(_expect(book, 200)["id"]))
        pages = [_page(admin_client, book) for book in books]
        yield Library(
            read_book=books[0],
            write_book=books[1],
            read_page=pages[0],
            write_page=pages[1],
            outside_page=pages[2],
            read_image=_upload(admin_client, pages[0], "Inside dot"),
            outside_image=_upload(admin_client, pages[2], SECRET),
        )
    finally:
        for book_id in books:
            api(admin_client, "DELETE", f"/books/{book_id}")


async def test_scope_reads(bookstack: BookStackInstance, library: Library) -> None:
    async with _mcp(bookstack) as plain:
        missing = await error(plain, "read_image", id=MISSING)
        missing_list = await call(plain, "list_images", page_id=MISSING)
        everything = await call(plain, "list_images", count=100)
    async with _mcp(bookstack, scope=library.scope) as mcp:
        outside = await error(mcp, "read_image", id=library.outside_image)
        outside_details = await error(
            mcp, "read_image", id=library.outside_image, include_data=False
        )
        outside_list = await call(mcp, "list_images", page_id=library.outside_page)
        scoped = await call(mcp, "list_images", count=100)
        named = await call(mcp, "list_images", name_contains="dot")
        inside = await picture(mcp, library.read_image)

    assert library.outside_image in {i["id"] for i in everything["images"]}  # BookStack lists it
    assert outside == outside_details == missing
    assert outside_list == missing_list
    assert [i["id"] for i in scoped["images"]] == [library.read_image]
    assert scoped["total"] == 1
    assert [i["id"] for i in named["images"]] == [library.read_image]
    for answer in (outside, outside_list, scoped, named):
        assert SECRET not in str(answer)
    assert inside == RED


async def test_images_on_another_users_draft_are_left_out(
    bookstack: BookStackInstance, library: Library, tinker: Callable[[str], str]
) -> None:
    # BookStack shows a draft page only to the user who made it, and its images to nobody else.
    output = tinker(
        f"$page = \\BookStack\\Entities\\Models\\Page::query()->findOrFail({library.read_page});"
        "$page->draft = true; $page->created_by = \\BookStack\\Users\\Models\\User::query()"
        "->where('email', '=', 'viewer@example.test')->firstOrFail()->id;"
        "$page->owned_by = $page->created_by; $page->save(); echo 'drafted';"
    )
    assert "drafted" in output
    async with _mcp(bookstack) as plain:
        everything = await call(plain, "list_images", count=100)
    async with _mcp(bookstack, scope=library.scope) as mcp:
        scoped = await call(mcp, "list_images", count=100)
    assert library.read_image not in {i["id"] for i in everything["images"]}
    assert (scoped["images"], scoped["total"]) == ([], 0)


async def test_scope_writes(
    bookstack: BookStackInstance, admin_client: httpx2.Client, library: Library
) -> None:
    async with _mcp(bookstack) as plain:
        missing_page = await error(plain, "upload_image", page_id=MISSING, source=b64(RED))
        missing_image = await error(plain, "update_image", id=MISSING, name="New")
    async with _mcp(bookstack, scope=library.scope) as mcp:
        read_only = await error(mcp, "upload_image", page_id=library.read_page, source=b64(RED))
        outside = await error(mcp, "upload_image", page_id=library.outside_page, source=b64(RED))
        rename_read = await error(mcp, "update_image", id=library.read_image, name="New")
        rename_outside = await error(mcp, "update_image", id=library.outside_image, name="New")
        written = await call(mcp, "upload_image", page_id=library.write_page, source=b64(BLUE))
    async with _mcp(bookstack, scope=f"book:{library.read_book}=read") as mcp:
        names = {t.name for t in await mcp.list_tools()}

    assert read_only.startswith(f"Book {library.read_book} does not allow update on this server")
    assert rename_read.startswith(f"Book {library.read_book} does not allow update on this server")
    assert outside == missing_page
    assert rename_outside == missing_image
    assert SECRET not in rename_outside
    assert [(i["id"], i["name"]) for i in _images(admin_client, library.read_page)] == [
        (library.read_image, "Inside dot")
    ]
    assert [(i["id"], i["name"]) for i in _images(admin_client, library.outside_page)] == [
        (library.outside_image, SECRET)
    ]
    assert [i["id"] for i in _images(admin_client, library.write_page)] == [written["id"]]
    assert names & TOOLS == {"list_images", "read_image"}
