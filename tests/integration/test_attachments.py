"""list_attachments, read_attachment and add_attachment against a real BookStack."""

from __future__ import annotations

import base64
import uuid
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

import httpx2
import mcp_types
import pytest
from fastmcp import Client

from bookstack_mcp.client import BookStackClient
from bookstack_mcp.config import Settings
from bookstack_mcp.server import build_server
from bookstack_mcp.tools import discover_tools

from .conftest import BookStackInstance, _expect, api

pytestmark = pytest.mark.integration

TOOLS = {"list_attachments", "read_attachment", "add_attachment"}
TEXT = "# Notes\n\nÜber alles.\n"
PNG = base64.b64decode(  # a 1x1 pixel
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9a"
    "wAAAABJRU5ErkJggg=="
)
SECRET = "Outside-only salary table"  # noqa: S105 - attachment text that must never leak
MISSING = 999_999_999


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


def _page(admin: httpx2.Client, book_id: int, name: str = "Attachments") -> int:
    body = {"book_id": book_id, "name": name, "markdown": "A page with attachments."}
    return int(_expect(api(admin, "POST", "/pages", json=body), 200)["id"])


def _attachments(admin: httpx2.Client, page_id: int) -> list[dict[str, Any]]:
    params = {"filter[uploaded_to]": page_id, "sort": "order"}
    rows: list[dict[str, Any]] = _expect(api(admin, "GET", "/attachments", params=params), 200)[
        "data"
    ]
    return rows


def _stored(admin: httpx2.Client, attachment_id: int) -> dict[str, Any]:
    stored: dict[str, Any] = _expect(api(admin, "GET", f"/attachments/{attachment_id}"), 200)
    return stored


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


@pytest.fixture
def page_id(admin_client: httpx2.Client, sandbox_book: int) -> int:
    return _page(admin_client, sandbox_book)


# -- adding, listing and reading -------------------------------------------------------


async def test_add_list_and_read_a_link_and_a_text_file(
    bookstack: BookStackInstance, admin_client: httpx2.Client, page_id: int
) -> None:
    async with _mcp(bookstack) as mcp:
        link = await call(
            mcp, "add_attachment", page_id=page_id, name=" Docs ", link="HTTPS://example.com/Docs"
        )
        text = await call(
            mcp,
            "add_attachment",
            page_id=page_id,
            name="Meeting notes",
            file_base64=_b64(TEXT.encode()),
            filename="notes.md",
        )
        listed = await call(mcp, "list_attachments", page_id=page_id)
        read_link = await call(mcp, "read_attachment", attachment_id=link["id"])
        read_text = await call(mcp, "read_attachment", attachment_id=text["id"])

    assert (link["name"], link["external"], link["page_id"]) == ("Docs", True, page_id)
    assert (text["name"], text["external"]) == ("Meeting notes", False)
    # The markdown links are BookStack's own.
    assert link["markdown_link"] == _stored(admin_client, link["id"])["links"]["markdown"]
    assert text["markdown_link"] == _stored(admin_client, text["id"])["links"]["markdown"]

    assert [(a["id"], a["name"], a["extension"], a["external"]) for a in listed["attachments"]] == [
        (link["id"], "Docs", "", True),
        (text["id"], "Meeting notes", "md", False),
    ]
    assert listed["total"] == 2
    assert [a["id"] for a in _attachments(admin_client, page_id)] == [link["id"], text["id"]]

    assert read_link["returned"] == "link"
    assert read_link["link"] == "https://example.com/Docs"
    assert read_link["markdown_link"] == link["markdown_link"]
    assert read_text["returned"] == "text"
    assert read_text["text"] == TEXT
    assert (read_text["mime_type"], read_text["size_bytes"]) == (
        "text/markdown",
        len(TEXT.encode()),
    )
    assert read_text["page_id"] == page_id


async def test_binary_file_comes_back_as_a_resource(
    bookstack: BookStackInstance, page_id: int
) -> None:
    async with _mcp(bookstack) as mcp:
        added = await call(
            mcp,
            "add_attachment",
            page_id=page_id,
            name="Pixel",
            file_base64=_b64(PNG),
            filename="pixel.png",
        )
        result = await mcp.call_tool("read_attachment", {"attachment_id": added["id"]})
        small = await call(mcp, "read_attachment", attachment_id=added["id"], max_bytes=10)

    _, resource = result.content
    assert isinstance(resource, mcp_types.EmbeddedResource)
    assert isinstance(resource.resource, mcp_types.BlobResourceContents)
    assert base64.b64decode(resource.resource.blob) == PNG
    assert resource.resource.mime_type == "image/png"
    assert resource.resource.uri == f"{bookstack.base_url}/attachments/{added['id']}"
    assert result.structured_content is not None
    assert result.structured_content["returned"] == "resource"
    assert result.structured_content["extension"] == "png"

    assert (small["returned"], small["size_bytes"]) == ("metadata", len(PNG))
    assert small["url"] == f"{bookstack.base_url}/attachments/{added['id']}"


async def test_file_larger_than_the_read_returns_its_details(
    bookstack: BookStackInstance, page_id: int
) -> None:
    data = bytes(range(256)) * 400  # 100 KiB: its JSON is past what max_bytes=10 reads
    async with _mcp(bookstack) as mcp:
        added = await call(
            mcp,
            "add_attachment",
            page_id=page_id,
            name="Dump",
            file_base64=_b64(data),
            filename="dump.bin",
        )
        out = await call(mcp, "read_attachment", attachment_id=added["id"], max_bytes=10)
        full = await mcp.call_tool("read_attachment", {"attachment_id": added["id"]})

    assert (out["returned"], out["name"], out["extension"]) == ("metadata", "Dump", "bin")
    assert (out["page_id"], out["size_bytes"]) == (page_id, None)
    assert out["markdown_link"] == added["markdown_link"]
    assert base64.b64decode(full.content[1].resource.blob) == data  # type: ignore[union-attr]


async def test_oversized_upload_is_refused_before_sending(
    bookstack: BookStackInstance, admin_client: httpx2.Client, page_id: int
) -> None:
    async with _mcp(bookstack, max_upload_bytes=10) as mcp:
        message = await error(
            mcp,
            "add_attachment",
            page_id=page_id,
            name="Too big",
            file_base64=_b64(b"x" * 11),
            filename="big.txt",
        )
        fits = await call(
            mcp,
            "add_attachment",
            page_id=page_id,
            name="Fits",
            file_base64=_b64(b"x" * 10),
            filename="fits.txt",
        )
    assert "upload limit of 10 bytes" in message
    assert [a["id"] for a in _attachments(admin_client, page_id)] == [fits["id"]]


async def test_missing_items(bookstack: BookStackInstance) -> None:
    async with _mcp(bookstack) as mcp:
        listed = await call(mcp, "list_attachments", page_id=MISSING)
        read = await error(mcp, "read_attachment", attachment_id=MISSING)
        add = await error(
            mcp, "add_attachment", page_id=MISSING, name="A", link="https://example.com"
        )
    assert (listed["attachments"], listed["total"]) == ([], 0)
    assert read.startswith("BookStack error (HTTP 404): The requested resource could not be found.")
    assert add.startswith("BookStack error (HTTP 404): Page not found.")


async def test_read_only_mode_keeps_the_read_tools(
    bookstack: BookStackInstance, admin_client: httpx2.Client, page_id: int
) -> None:
    link = {"name": "Docs", "uploaded_to": page_id, "link": "https://example.com/docs"}
    created = _expect(api(admin_client, "POST", "/attachments", json=link), 200)
    async with _mcp(bookstack, read_only=True) as mcp:
        names = {t.name for t in await mcp.list_tools()}
        listed = await call(mcp, "list_attachments", page_id=page_id)
        read = await call(mcp, "read_attachment", attachment_id=created["id"])
        refused = await mcp.call_tool(
            "add_attachment",
            {"page_id": page_id, "name": "New", "link": "https://example.com"},
            raise_on_error=False,
        )
    assert names & TOOLS == {"list_attachments", "read_attachment"}
    assert [a["id"] for a in listed["attachments"]] == [created["id"]]
    assert read["link"] == "https://example.com/docs"
    assert refused.is_error
    assert len(_attachments(admin_client, page_id)) == 1


# -- scope -----------------------------------------------------------------------------


@dataclass(frozen=True)
class Library:
    read_book: int
    write_book: int
    read_page: int
    write_page: int
    outside_page: int
    read_attachment: int
    outside_attachment: int

    @property
    def scope(self) -> str:
        return f"book:{self.read_book}=read,book:{self.write_book}=write"


@pytest.fixture
def library(admin_client: httpx2.Client) -> Iterator[Library]:
    """Books "read", "write" and "outside" with a page each; text files on the "read" and
    "outside" pages."""
    word = uuid.uuid4().hex[:12]
    books: list[int] = []
    try:
        for kind in ("read", "write", "outside"):
            book = api(admin_client, "POST", "/books", json={"name": f"Files {word} {kind}"})
            books.append(int(_expect(book, 200)["id"]))
        pages = [_page(admin_client, book) for book in books]
        files = [
            _expect(
                api(
                    admin_client,
                    "POST",
                    "/attachments",
                    data={"name": name, "uploaded_to": str(page)},
                    files={"file": (f"{name}.txt", content.encode(), "text/plain")},
                ),
                200,
            )["id"]
            for name, page, content in (
                ("inside", pages[0], "Readable text."),
                (SECRET, pages[2], f"{SECRET}: 4711"),
            )
        ]
        yield Library(
            read_book=books[0],
            write_book=books[1],
            read_page=pages[0],
            write_page=pages[1],
            outside_page=pages[2],
            read_attachment=files[0],
            outside_attachment=files[1],
        )
    finally:
        for book_id in books:
            api(admin_client, "DELETE", f"/books/{book_id}")


async def test_scope_reads(bookstack: BookStackInstance, library: Library) -> None:
    async with _mcp(bookstack) as plain:
        missing = await error(plain, "read_attachment", attachment_id=MISSING)
        missing_list = await call(plain, "list_attachments", page_id=MISSING)
    async with _mcp(bookstack, scope=library.scope) as mcp:
        outside = await error(mcp, "read_attachment", attachment_id=library.outside_attachment)
        outside_small = await error(
            mcp, "read_attachment", attachment_id=library.outside_attachment, max_bytes=1
        )
        outside_list = await call(mcp, "list_attachments", page_id=library.outside_page)
        inside = await call(mcp, "read_attachment", attachment_id=library.read_attachment)
        inside_list = await call(mcp, "list_attachments", page_id=library.read_page)

    assert outside == outside_small == missing
    assert SECRET not in outside
    assert outside_list == {**missing_list, "page_id": library.outside_page}
    assert SECRET not in str(outside_list)
    assert inside["text"] == "Readable text."
    assert [a["id"] for a in inside_list["attachments"]] == [library.read_attachment]


async def test_scope_writes(
    bookstack: BookStackInstance, admin_client: httpx2.Client, library: Library
) -> None:
    link = {"name": "New", "link": "https://example.com"}
    async with _mcp(bookstack) as plain:
        missing = await error(plain, "add_attachment", page_id=MISSING, **link)
    async with _mcp(bookstack, scope=library.scope) as mcp:
        read_only = await error(mcp, "add_attachment", page_id=library.read_page, **link)
        outside = await error(
            mcp,
            "add_attachment",
            page_id=library.outside_page,
            name="New",
            file_base64=_b64(b"data"),
            filename="new.txt",
        )
        written = await call(mcp, "add_attachment", page_id=library.write_page, **link)
    async with _mcp(bookstack, scope=f"book:{library.read_book}=read") as mcp:
        names = {t.name for t in await mcp.list_tools()}

    assert read_only.startswith(f"Book {library.read_book} does not allow update on this server")
    assert outside == missing
    assert [a["id"] for a in _attachments(admin_client, library.read_page)] == [
        library.read_attachment
    ]
    assert [a["id"] for a in _attachments(admin_client, library.outside_page)] == [
        library.outside_attachment
    ]
    assert [a["id"] for a in _attachments(admin_client, library.write_page)] == [written["id"]]
    assert names & TOOLS == {"list_attachments", "read_attachment"}
