"""delete_item against a real BookStack, through MCP.

Covers when the tool is listed, the dry run and confirm rule, the recycle bin, a shelf's books
staying, the scope's `delete` mode and the viewer's permission error.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

import httpx2
import pytest
from fastmcp import Client

from bookstack_mcp.client import BookStackClient
from bookstack_mcp.config import Settings
from bookstack_mcp.server import build_server
from bookstack_mcp.tools import discover_tools

from .conftest import BookStackInstance, Credentials, _expect, api

pytestmark = pytest.mark.integration

MISSING = 999_999_999
SECRET = "Outside-only budget"  # noqa: S105 - a name outside the scope that must not leak


@dataclass(frozen=True)
class Library:
    """Book "delete" holds a chapter with one page and a page of its own; book "write" and book
    "outside" one page each. Shelf "delete" holds book "shelved", shelf "read" holds nothing."""

    word: str
    delete_book: int
    chapter: int
    chapter_page: int
    book_page: int
    write_book: int
    write_page: int
    outside_book: int
    outside_page: int
    delete_shelf: int
    shelved_book: int
    read_shelf: int

    @property
    def scope(self) -> str:
        return (
            f"book:{self.delete_book}=delete,book:{self.write_book}=write,"
            f"shelf:{self.delete_shelf}=delete,shelf:{self.read_shelf}=read"
        )


def _create(admin: httpx2.Client, path: str, **body: Any) -> int:
    return int(_expect(api(admin, "POST", path, json=body), 200)["id"])


@pytest.fixture
def library(admin_client: httpx2.Client) -> Iterator[Library]:
    word = f"zd{uuid.uuid4().hex[:12]}"
    books: list[int] = []
    shelves: list[int] = []
    try:
        for kind in ("delete", "write", "outside", "shelved"):
            name = f"{SECRET} {word}" if kind == "outside" else f"Delete {word} {kind}"
            books.append(_create(admin_client, "/books", name=name))
        delete_book, write_book, outside_book, shelved_book = books
        chapter = _create(admin_client, "/chapters", book_id=delete_book, name=f"Chapter {word}")
        chapter_page = _create(
            admin_client, "/pages", chapter_id=chapter, name=f"In chapter {word}", markdown="a"
        )
        book_page = _create(
            admin_client, "/pages", book_id=delete_book, name=f"In book {word}", markdown="b"
        )
        write_page = _create(
            admin_client, "/pages", book_id=write_book, name=f"Write {word}", markdown="c"
        )
        outside_page = _create(
            admin_client, "/pages", book_id=outside_book, name=f"{SECRET} {word}", markdown="d"
        )
        shelves.append(
            _create(admin_client, "/shelves", name=f"Delete {word} shelf", books=[shelved_book])
        )
        shelves.append(_create(admin_client, "/shelves", name=f"Delete {word} read shelf"))
        yield Library(
            word=word,
            delete_book=delete_book,
            chapter=chapter,
            chapter_page=chapter_page,
            book_page=book_page,
            write_book=write_book,
            write_page=write_page,
            outside_book=outside_book,
            outside_page=outside_page,
            delete_shelf=shelves[0],
            shelved_book=shelved_book,
            read_shelf=shelves[1],
        )
    finally:
        for shelf_id in shelves:
            api(admin_client, "DELETE", f"/shelves/{shelf_id}")
        for book_id in books:
            api(admin_client, "DELETE", f"/books/{book_id}")


@asynccontextmanager
async def _mcp(
    bookstack: BookStackInstance,
    scope: str | None = None,
    *,
    credentials: Credentials | None = None,
    **settings: Any,
) -> AsyncIterator[Client[Any]]:
    """A server with every tool and the `structure` toolset, `scope` and other `settings`."""
    creds = credentials or bookstack.admin
    async with BookStackClient(bookstack.base_url, creds.token_id, creds.token_secret) as client:
        config = Settings(
            url=bookstack.base_url,
            token_id=creds.token_id,
            token_secret=creds.token_secret,
            scope=scope,
            _env_file=None,
            **({"toolsets": "structure"} | settings),
        )
        server = build_server(config, client, await client.system(), tools=discover_tools())
        async with Client(server) as mcp:
            yield mcp


async def call(mcp: Client[Any], **args: Any) -> dict[str, Any]:
    result = await mcp.call_tool("delete_item", args, raise_on_error=False)
    assert not result.is_error, result.content
    assert result.structured_content is not None
    return dict(result.structured_content)


async def error(mcp: Client[Any], **args: Any) -> str:
    result = await mcp.call_tool("delete_item", args, raise_on_error=False)
    assert result.is_error, "delete_item succeeded"
    return str(result.content[0].text)  # type: ignore[union-attr]


async def names(mcp: Client[Any]) -> set[str]:
    return {t.name for t in await mcp.list_tools()}


def status(admin: httpx2.Client, path: str) -> int:
    return api(admin, "GET", path).status_code


def in_recycle_bin(admin: httpx2.Client, kind: str, item_id: int) -> bool:
    """Whether `GET /api/recycle-bin` (admin only) lists a deletion of this item."""
    found = _expect(
        api(admin, "GET", "/recycle-bin", params={"filter[deletable_id]": item_id}), 200
    )
    return any(
        (row.get("deletable_type"), row.get("deletable_id")) == (kind, item_id)
        for row in found["data"]
    )


DELETE = {"dry_run": False, "confirm": True}


# -- visibility ------------------------------------------------------------------------


async def test_listed_only_when_a_delete_is_possible(
    bookstack: BookStackInstance, library: Library
) -> None:
    write_only = f"book:{library.write_book}=write"
    async with _mcp(bookstack) as mcp:
        unscoped = await names(mcp)
    async with _mcp(bookstack, allow_delete=True) as mcp:
        switched_on = await names(mcp)
    async with _mcp(bookstack, write_only, allow_delete=True) as mcp:
        scoped_write = await names(mcp)
    async with _mcp(bookstack, library.scope) as mcp:
        scoped_delete = await names(mcp)
    async with _mcp(bookstack, library.scope, read_only=True) as mcp:
        read_only = await names(mcp)

    assert "update_item" in unscoped and "delete_item" not in unscoped
    assert "delete_item" in switched_on
    assert "update_item" in scoped_write and "delete_item" not in scoped_write
    assert "delete_item" in scoped_delete
    assert "delete_item" not in read_only


# -- dry run, confirm and the recycle bin ----------------------------------------------


async def test_dry_run_on_a_book_lists_its_contents_and_deletes_nothing(
    bookstack: BookStackInstance, admin_client: httpx2.Client, library: Library
) -> None:
    async with _mcp(bookstack, library.scope) as mcp:
        out = await call(mcp, kind="book", id=library.delete_book)

    assert out["deleted"] is False
    assert out["name"] == f"Delete {library.word} delete"
    assert (out["chapters"], out["pages"]) == (1, 2)
    items = [(i["kind"], i["id"]) for i in out["items"]]
    assert sorted(items) == sorted(
        [("chapter", library.chapter), ("page", library.chapter_page), ("page", library.book_page)]
    )
    # A chapter's pages follow it.
    assert (
        items.index(("page", library.chapter_page)) == items.index(("chapter", library.chapter)) + 1
    )
    assert out["notes"][-1].startswith("Nothing was deleted: this was a dry run.")
    for path in (
        f"/books/{library.delete_book}",
        f"/chapters/{library.chapter}",
        f"/pages/{library.chapter_page}",
        f"/pages/{library.book_page}",
    ):
        assert status(admin_client, path) == 200
    assert not in_recycle_bin(admin_client, "book", library.delete_book)


async def test_dry_runs_of_a_chapter_and_a_page(
    bookstack: BookStackInstance, library: Library
) -> None:
    async with _mcp(bookstack, library.scope) as mcp:
        chapter = await call(mcp, kind="chapter", id=library.chapter)
        page = await call(mcp, kind="page", id=library.chapter_page)

    assert chapter["book"]["id"] == library.delete_book
    assert chapter["book"]["name"] == f"Delete {library.word} delete"
    assert chapter["pages"] == 1
    assert [i["id"] for i in chapter["items"]] == [library.chapter_page]
    assert (page["name"], page["chapter_id"]) == (f"In chapter {library.word}", library.chapter)
    assert page["book"]["id"] == library.delete_book


async def test_only_dry_run_false_with_confirm_deletes(
    bookstack: BookStackInstance, admin_client: httpx2.Client, library: Library
) -> None:
    page_id = library.book_page
    async with _mcp(bookstack, library.scope) as mcp:
        for args in ({"confirm": True}, {"dry_run": False}, {"dry_run": True, "confirm": True}):
            out = await call(mcp, kind="page", id=page_id, **args)
            assert out["deleted"] is False
            assert out["notes"][-1].startswith("Nothing was deleted")
            assert status(admin_client, f"/pages/{page_id}") == 200
        assert not in_recycle_bin(admin_client, "page", page_id)

        out = await call(mcp, kind="page", id=page_id, **DELETE)

    assert out["deleted"] is True
    assert "Recycle Bin" in out["notes"][-1]
    assert status(admin_client, f"/pages/{page_id}") == 404
    assert in_recycle_bin(admin_client, "page", page_id)


async def test_deleting_a_book_takes_its_chapters_and_pages(
    bookstack: BookStackInstance, admin_client: httpx2.Client, library: Library
) -> None:
    async with _mcp(bookstack, library.scope) as mcp:
        out = await call(mcp, kind="book", id=library.delete_book, **DELETE)

    assert (out["deleted"], out["chapters"], out["pages"]) == (True, 1, 2)
    for path in (
        f"/books/{library.delete_book}",
        f"/chapters/{library.chapter}",
        f"/pages/{library.chapter_page}",
        f"/pages/{library.book_page}",
    ):
        assert status(admin_client, path) == 404
    assert in_recycle_bin(admin_client, "book", library.delete_book)


async def test_deleting_a_shelf_keeps_its_books(
    bookstack: BookStackInstance, admin_client: httpx2.Client, library: Library
) -> None:
    async with _mcp(bookstack, library.scope) as mcp:
        dry = await call(mcp, kind="shelf", id=library.delete_shelf)
        assert (dry["books"], [i["id"] for i in dry["items"]]) == (1, [library.shelved_book])
        # Book "shelved" is in the scope through the shelf, with its mode.
        assert (await call(mcp, kind="book", id=library.shelved_book))["deleted"] is False

        out = await call(mcp, kind="shelf", id=library.delete_shelf, **DELETE)
        # Once the shelf is gone, it covers no books.
        outside = await error(mcp, kind="book", id=library.shelved_book)

    assert out["deleted"] is True
    assert out["notes"][0] == "Only the shelf goes: its books stay, with their chapters and pages."
    assert status(admin_client, f"/shelves/{library.delete_shelf}") == 404
    assert status(admin_client, f"/books/{library.shelved_book}") == 200
    assert in_recycle_bin(admin_client, "bookshelf", library.delete_shelf)
    assert outside.startswith("BookStack error (HTTP 404)")


# -- the scope -------------------------------------------------------------------------


async def test_scope_refuses_deletes_it_does_not_grant(
    bookstack: BookStackInstance, admin_client: httpx2.Client, library: Library
) -> None:
    async with _mcp(bookstack, library.scope) as mcp:
        write_page = await error(mcp, kind="page", id=library.write_page, **DELETE)
        write_book = await error(mcp, kind="book", id=library.write_book, **DELETE)
        read_shelf = await error(mcp, kind="shelf", id=library.read_shelf, **DELETE)

    assert write_page.startswith(
        f"Book {library.write_book} allows no deletes on this server: BOOKSTACK_MCP_SCOPE grants "
        "write, not delete. Nothing was deleted"
    )
    assert write_book.startswith(f"Book {library.write_book} allows no deletes on this server")
    assert read_shelf.startswith(f"Shelf {library.read_shelf} allows no deletes on this server")
    assert status(admin_client, f"/pages/{library.write_page}") == 200
    assert status(admin_client, f"/books/{library.write_book}") == 200
    assert status(admin_client, f"/shelves/{library.read_shelf}") == 200


async def test_items_outside_the_scope_look_missing(
    bookstack: BookStackInstance, admin_client: httpx2.Client, library: Library
) -> None:
    outside_shelf = _create(admin_client, "/shelves", name=f"{SECRET} {library.word} shelf")
    outside = {"page": library.outside_page, "book": library.outside_book, "shelf": outside_shelf}
    try:
        async with _mcp(bookstack, allow_delete=True) as mcp:
            # Without a scope, the errors for missing items are BookStack's own.
            missing = {kind: await error(mcp, kind=kind, id=MISSING) for kind in outside}
        async with _mcp(bookstack, library.scope) as mcp:
            for kind, item_id in outside.items():
                for args in ({}, DELETE):
                    message = await error(mcp, kind=kind, id=item_id, **args)
                    assert message == missing[kind]
                    assert message == await error(mcp, kind=kind, id=MISSING, **args)
                    assert SECRET not in message
        assert status(admin_client, f"/pages/{library.outside_page}") == 200
        assert status(admin_client, f"/books/{library.outside_book}") == 200
        assert status(admin_client, f"/shelves/{outside_shelf}") == 200
    finally:
        api(admin_client, "DELETE", f"/shelves/{outside_shelf}")


async def test_viewer_gets_a_permission_error(
    bookstack: BookStackInstance, admin_client: httpx2.Client, library: Library
) -> None:
    async with _mcp(bookstack, credentials=bookstack.viewer, allow_delete=True) as mcp:
        dry = await call(mcp, kind="page", id=library.write_page)
        refused = await error(mcp, kind="page", id=library.write_page, **DELETE)

    assert dry["deleted"] is False
    assert refused.startswith("BookStack error (HTTP 403)")
    assert status(admin_client, f"/pages/{library.write_page}") == 200
