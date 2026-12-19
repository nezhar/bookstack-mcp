"""BOOKSTACK_MCP_SCOPE against a real BookStack.

Three books: one `read` (through a shelf entry), one `write` (a book entry) and one outside
the scope. Nothing from the outside book may leak through a tool, writes to the `read` book fail
before anything is written, and writes to the `write` book work.
"""

from __future__ import annotations

import time
import uuid
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx2
import pytest
from fastmcp import Client

from bookstack_mcp.client import BookStackClient
from bookstack_mcp.config import Settings
from bookstack_mcp.scope import SHELF_REFRESH_S, Scope
from bookstack_mcp.server import build_server
from bookstack_mcp.tools import discover_tools

from .conftest import BookStackInstance, _expect, api

pytestmark = pytest.mark.integration

SECRET = "Outside-only salary table"  # noqa: S105 - page text that must never leak
WRITE_TOOLS = {"append_to_page", "create_page", "edit_page", "update_page"}
READ_TOOLS = {"browse", "read_page", "recent_changes", "search"}
MISSING = 999_999_999


@dataclass(frozen=True)
class Library:
    word: str
    shelf: int
    outside_shelf: int
    read_book: int
    write_book: int
    outside_book: int
    read_chapter: int
    write_chapter: int
    outside_chapter: int
    read_page: int
    write_page: int
    outside_page: int

    @property
    def scope(self) -> str:
        return f"shelf:{self.shelf}=read,book:{self.write_book}=write"


def _create(admin: httpx2.Client, path: str, **body: Any) -> int:
    return int(_expect(api(admin, "POST", path, json=body), 200)["id"])


@pytest.fixture
def library(admin_client: httpx2.Client) -> Iterator[Library]:
    """Books "read", "write" and "outside", each with a chapter and a page sharing a word.

    The "read" book is on a shelf in the scope; the "outside" book on a shelf outside it.
    """
    word = f"zq{uuid.uuid4().hex[:12]}"
    books: list[int] = []
    shelves: list[int] = []
    try:
        for kind in ("read", "write", "outside"):
            books.append(_create(admin_client, "/books", name=f"Scope {word} {kind}"))
        read_book, write_book, outside_book = books
        chapters = [
            _create(admin_client, "/chapters", book_id=b, name=f"Chapter {word} {k}")
            for b, k in zip(books, ("read", "write", "outside"), strict=True)
        ]
        pages = [
            _create(
                admin_client,
                "/pages",
                book_id=b,
                name=f"Page {word} {k}",
                markdown=f"Text of the {k} page about {word}.",
            )
            for b, k in zip(books[:2], ("read", "write"), strict=True)
        ]
        outside_page = _create(
            admin_client,
            "/pages",
            book_id=outside_book,
            name=f"{SECRET} {word}",
            html=f"<p>{SECRET}: {word} 4711</p>",
        )
        shelves.append(
            _create(admin_client, "/shelves", name=f"Scope {word} shelf", books=[read_book])
        )
        shelves.append(
            _create(admin_client, "/shelves", name=f"Scope {word} outside", books=[outside_book])
        )
        yield Library(
            word=word,
            shelf=shelves[0],
            outside_shelf=shelves[1],
            read_book=read_book,
            write_book=write_book,
            outside_book=outside_book,
            read_chapter=chapters[0],
            write_chapter=chapters[1],
            outside_chapter=chapters[2],
            read_page=pages[0],
            write_page=pages[1],
            outside_page=outside_page,
        )
    finally:
        for shelf_id in shelves:
            api(admin_client, "DELETE", f"/shelves/{shelf_id}")
        for book_id in books:
            api(admin_client, "DELETE", f"/books/{book_id}")


class FakeClock:
    def __init__(self) -> None:
        self.now = time.monotonic()

    def __call__(self) -> float:
        return self.now


@asynccontextmanager
async def _mcp(
    bookstack: BookStackInstance,
    scope: str | None,
    *,
    clock: Callable[[], float] = time.monotonic,
) -> AsyncIterator[Client[Any]]:
    """A server with every tool and `scope`; `None` for a server without one, whose answers
    for missing items are BookStack's own."""
    creds = bookstack.admin
    async with BookStackClient(bookstack.base_url, creds.token_id, creds.token_secret) as client:
        settings = Settings(
            url=bookstack.base_url,
            token_id=creds.token_id,
            token_secret=creds.token_secret,
            scope=scope,
            _env_file=None,
        )
        server = build_server(
            settings,
            client,
            await client.system(),
            tools=discover_tools(),
            scope=Scope.from_settings(settings, client, clock=clock),
        )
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


def stored(admin: httpx2.Client, page_id: int) -> dict[str, Any]:
    page: dict[str, Any] = _expect(api(admin, "GET", f"/pages/{page_id}"), 200)
    return page


def scoped_search(admin: httpx2.Client) -> bool:
    version = api(admin, "GET", "/system").json()["version"]
    major, minor = (int(p) for p in version.lstrip("v").split(".")[:2])
    return (major, minor) >= (26, 9)


# -- reads -----------------------------------------------------------------------------


async def test_search_shows_only_the_scope(bookstack: BookStackInstance, library: Library) -> None:
    async with _mcp(bookstack, library.scope) as mcp:
        out = await call(mcp, "search", query=library.word, count=50)
        one = await call(mcp, "search", query=library.word, count=1)

    found = {(r["type"], r["id"]) for r in out["results"]}
    assert found >= {
        ("bookshelf", library.shelf),
        ("book", library.read_book),
        ("book", library.write_book),
        ("chapter", library.read_chapter),
        ("chapter", library.write_chapter),
        ("page", library.read_page),
        ("page", library.write_page),
    }
    assert not found & {
        ("bookshelf", library.outside_shelf),
        ("book", library.outside_book),
        ("chapter", library.outside_chapter),
        ("page", library.outside_page),
    }
    assert out["total"] == len(out["results"]) == 7
    assert out["has_more"] is False
    assert SECRET not in str(out)
    assert one["count"] == 1
    assert one["has_more"] is True


async def test_search_in_a_book_or_chapter(
    bookstack: BookStackInstance, admin_client: httpx2.Client, library: Library
) -> None:
    if not scoped_search(admin_client):
        pytest.skip("searching inside a book or chapter needs BookStack 26.09")
    second = {"query": library.word, "book_id": library.write_book, "page": 2, "count": 1}
    async with _mcp(bookstack, None) as plain:
        missing = await error(plain, "search", query=library.word, book_id=MISSING)
        missing_chapter = await error(plain, "search", query=library.word, chapter_id=MISSING)
        plain_second = await call(plain, "search", **second)
    async with _mcp(bookstack, library.scope) as mcp:
        outside = await error(mcp, "search", query=library.word, book_id=library.outside_book)
        outside_chapter = await error(
            mcp, "search", query=library.word, chapter_id=library.outside_chapter
        )
        inside = await call(mcp, "search", query=library.word, book_id=library.write_book)
        inside_second = await call(mcp, "search", **second)
    # A book or chapter outside the scope fails exactly like a missing one.
    assert outside == missing
    assert outside_chapter == missing_chapter
    assert missing.startswith("BookStack error (HTTP 404): ")
    assert SECRET not in outside + outside_chapter
    # Inside the scope, BookStack's own paging and total apply.
    assert inside_second == plain_second
    assert (inside_second["count"], inside_second["total"]) == (1, 2)
    assert {(r["type"], r["id"]) for r in inside["results"]} == {
        ("chapter", library.write_chapter),
        ("page", library.write_page),
    }


async def test_browse_shows_only_the_scope(bookstack: BookStackInstance, library: Library) -> None:
    outside_ids = {
        "shelf_id": library.outside_shelf,
        "book_id": library.outside_book,
        "chapter_id": library.outside_chapter,
    }
    async with _mcp(bookstack, None) as plain:
        missing = {kind: await error(plain, "browse", **{kind: MISSING}) for kind in outside_ids}
    async with _mcp(bookstack, library.scope) as mcp:
        top = await call(mcp, "browse", name_contains=library.word)
        shelf = await call(mcp, "browse", shelf_id=library.shelf)
        book = await call(mcp, "browse", book_id=library.write_book)
        chapter = await call(mcp, "browse", chapter_id=library.read_chapter)
        outside = {
            kind: await error(mcp, "browse", **{kind: value}) for kind, value in outside_ids.items()
        }

    assert [s["id"] for s in top["shelves"]["items"]] == [library.shelf]
    assert [b["id"] for b in top["books"]["items"]] == [library.read_book, library.write_book]
    assert (top["shelves"]["total"], top["books"]["total"]) == (1, 2)
    assert [b["id"] for b in shelf["books"]["items"]] == [library.read_book]
    assert {(n["type"], n["id"]) for n in book["contents"]} == {
        ("chapter", library.write_chapter),
        ("page", library.write_page),
    }
    assert chapter["book_id"] == library.read_book
    assert outside == missing
    for message in outside.values():
        assert message.startswith("BookStack error (HTTP 404): ")
        assert SECRET not in message and library.word not in message


async def test_recent_changes_filters_by_book(
    bookstack: BookStackInstance, library: Library
) -> None:
    since = (datetime.now(UTC) - timedelta(days=1)).strftime("%Y-%m-%d")
    async with _mcp(bookstack, None) as plain:
        missing = await call(plain, "recent_changes", since=since, book_id=MISSING)
    async with _mcp(bookstack, library.scope) as mcp:
        out = await call(mcp, "recent_changes", since=since, count=100)
        outside = await call(mcp, "recent_changes", since=since, book_id=library.outside_book)
        inside = await call(mcp, "recent_changes", since=since, book_id=library.read_book)

    ids = [p["page_id"] for p in out["pages"]]
    assert {library.read_page, library.write_page} <= set(ids)
    assert library.outside_page not in ids
    assert {p["book_id"] for p in out["pages"]} <= {library.read_book, library.write_book}
    assert out["total"] == len(ids)
    assert outside == missing
    assert (outside["pages"], outside["total"]) == ([], 0)
    assert [p["page_id"] for p in inside["pages"]] == [library.read_page]


async def test_read_page_outside_fails_like_a_missing_page(
    bookstack: BookStackInstance, library: Library
) -> None:
    async with _mcp(bookstack, None) as plain:
        missing = await error(plain, "read_page", page_id=MISSING)
    async with _mcp(bookstack, library.scope) as mcp:
        outside = await error(mcp, "read_page", page_id=library.outside_page)
        assert await error(mcp, "read_page", page_id=MISSING) == missing
        for fmt in ("outline", "source"):
            assert await error(mcp, "read_page", page_id=library.outside_page, format=fmt) == (
                missing
            )
        read = await call(mcp, "read_page", page_id=library.read_page)
        write = await call(mcp, "read_page", page_id=library.write_page)

    assert outside == missing
    assert outside.startswith("BookStack error (HTTP 404): ")
    assert SECRET not in outside and library.word not in outside
    assert library.word in read["content"]
    assert write["book_id"] == library.write_book


async def test_includes_of_pages_outside_are_not_resolved(
    bookstack: BookStackInstance, admin_client: httpx2.Client, library: Library
) -> None:
    tag = f"{{{{@{library.outside_page}}}}}"
    html_page = _create(
        admin_client,
        "/pages",
        book_id=library.write_book,
        name="HTML includer",
        html=f"<p>Before</p><p>{tag}</p>",
    )
    md_page = _create(
        admin_client,
        "/pages",
        book_id=library.write_book,
        name="MD includer",
        markdown=f"Before\n\n{tag}\n",
    )
    # BookStack itself resolves the include as the API user, scope or not: the page's
    # rendered html holds the outside page's text.
    assert SECRET in stored(admin_client, html_page)["html"]
    assert SECRET in stored(admin_client, md_page)["html"]

    async with _mcp(bookstack, library.scope) as mcp:
        reads = [
            await call(mcp, "read_page", page_id=page_id, **args)
            for page_id in (html_page, md_page)
            for args in ({}, {"format": "source"}, {"grep": "Before"})
        ]
        found = await call(mcp, "search", query="Before", count=100)
    assert {html_page, md_page} <= {r["id"] for r in found["results"]}
    for out in [*reads, found]:
        assert SECRET not in str(out)
    assert "Before" in reads[0]["content"]
    for out in (reads[1], reads[3], reads[4]):
        assert tag in out["content"]


# -- writes ----------------------------------------------------------------------------


async def test_writes_to_the_read_book_fail_clearly(
    bookstack: BookStackInstance, admin_client: httpx2.Client, library: Library
) -> None:
    before = stored(admin_client, library.read_page)
    async with _mcp(bookstack, library.scope) as mcp:
        messages = [
            await error(
                mcp,
                "edit_page",
                page_id=library.read_page,
                edits=[{"old_string": "Text", "new_string": "Changed"}],
            ),
            await error(mcp, "append_to_page", page_id=library.read_page, content="More."),
            await error(mcp, "update_page", page_id=library.read_page, name="Renamed"),
            await error(
                mcp, "update_page", page_id=library.read_page, markdown="Replaced content here."
            ),
            await error(mcp, "update_page", page_id=library.read_page, book_id=library.write_book),
            await error(mcp, "update_page", page_id=library.write_page, book_id=library.read_book),
            await error(
                mcp, "update_page", page_id=library.write_page, chapter_id=library.read_chapter
            ),
            await error(mcp, "create_page", name="New", book_id=library.read_book, markdown="x"),
            await error(
                mcp, "create_page", name="New", chapter_id=library.read_chapter, markdown="x"
            ),
        ]
    for message in messages[:5]:
        assert message.startswith(f"Book {library.read_book} does not allow update on this server")
        assert "Nothing was written" in message
    for message in messages[5:]:
        assert message.startswith(f"Book {library.read_book} does not allow create on this server")
        assert "Nothing was created" in message

    after = stored(admin_client, library.read_page)
    assert (after["markdown"], after["name"], after["revision_count"]) == (
        before["markdown"],
        before["name"],
        before["revision_count"],
    )
    assert stored(admin_client, library.write_page)["book_id"] == library.write_book
    listed = _expect(
        api(admin_client, "GET", "/pages", params={"filter[book_id]": library.read_book}), 200
    )
    assert [p["id"] for p in listed["data"]] == [library.read_page]


async def test_writes_outside_the_scope_fail(
    bookstack: BookStackInstance, admin_client: httpx2.Client, library: Library
) -> None:
    edit = {"edits": [{"old_string": "4711", "new_string": "0"}]}
    async with _mcp(bookstack, None) as plain:
        missing = await error(plain, "edit_page", page_id=MISSING, **edit)
        missing_chapter = await error(
            plain, "create_page", name="New", chapter_id=MISSING, markdown="x"
        )
    async with _mcp(bookstack, library.scope) as mcp:
        outside = await error(mcp, "edit_page", page_id=library.outside_page, **edit)
        named = await error(
            mcp, "create_page", name="New", book_id=library.outside_book, markdown="x"
        )
        moved = await error(
            mcp, "update_page", page_id=library.write_page, book_id=library.outside_book
        )
        into_chapter = await error(
            mcp, "create_page", name="New", chapter_id=library.outside_chapter, markdown="x"
        )
    assert outside == missing
    assert SECRET not in outside
    assert named.startswith(f"Book {library.outside_book} is not in this server's grant")
    assert moved.startswith(f"Book {library.outside_book} is not in this server's grant")
    assert into_chapter == missing_chapter
    assert "4711" in stored(admin_client, library.outside_page)["raw_html"]
    assert stored(admin_client, library.write_page)["book_id"] == library.write_book


async def test_writes_to_the_write_book_work(
    bookstack: BookStackInstance, admin_client: httpx2.Client, library: Library
) -> None:
    async with _mcp(bookstack, library.scope) as mcp:
        created = await call(
            mcp, "create_page", name="Created", book_id=library.write_book, markdown="Fresh page."
        )
        in_chapter = await call(
            mcp,
            "create_page",
            name="In chapter",
            chapter_id=library.write_chapter,
            markdown="In the chapter.",
        )
        edited = await call(
            mcp,
            "edit_page",
            page_id=library.write_page,
            edits=[{"old_string": "Text of", "new_string": "Edited text of"}],
        )
        appended = await call(
            mcp, "append_to_page", page_id=library.write_page, content="Appended line."
        )
        renamed = await call(mcp, "update_page", page_id=created["page_id"], name="Renamed")

    assert created["book_id"] == library.write_book
    assert in_chapter["chapter_id"] == library.write_chapter
    for result in (edited, appended, renamed):
        assert (result["written"], result["verified"]) == (True, True)
    page = stored(admin_client, library.write_page)
    assert page["markdown"].startswith("Edited text of the write page")
    assert page["markdown"].endswith("Appended line.")
    assert stored(admin_client, created["page_id"])["name"] == "Renamed"
    assert stored(admin_client, in_chapter["page_id"])["markdown"] == "In the chapter."


async def test_move_between_two_writable_books(
    bookstack: BookStackInstance, admin_client: httpx2.Client, library: Library
) -> None:
    scope = f"book:{library.write_book}=write,book:{library.outside_book}=write"
    async with _mcp(bookstack, scope) as mcp:
        moved = await call(
            mcp, "update_page", page_id=library.write_page, book_id=library.outside_book
        )
    assert (moved["written"], moved["verified"]) == (True, True)
    assert moved["location"]["book_id"] == library.outside_book
    assert stored(admin_client, library.write_page)["book_id"] == library.outside_book


# -- shelves and hidden tools ----------------------------------------------------------


async def test_book_added_to_a_shelf_is_reachable_after_the_refresh(
    bookstack: BookStackInstance, admin_client: httpx2.Client, library: Library
) -> None:
    new_book = _create(admin_client, "/books", name=f"Scope {library.word} new")
    try:
        new_page = _create(
            admin_client, "/pages", book_id=new_book, name="New page", markdown="On the shelf."
        )
        clock = FakeClock()
        async with _mcp(bookstack, f"shelf:{library.shelf}=read", clock=clock) as mcp:
            missing = await error(mcp, "read_page", page_id=MISSING)
            assert await error(mcp, "read_page", page_id=new_page) == missing

            _expect(
                api(
                    admin_client,
                    "PUT",
                    f"/shelves/{library.shelf}",
                    json={"books": [library.read_book, new_book]},
                ),
                200,
            )
            # The shelf was read moments ago: the new book waits for the refresh.
            assert await error(mcp, "read_page", page_id=new_page) == missing
            before = await call(mcp, "browse", shelf_id=library.shelf)

            clock.now += SHELF_REFRESH_S
            page = await call(mcp, "read_page", page_id=new_page)
            after = await call(mcp, "browse", shelf_id=library.shelf)
            top = await call(mcp, "browse", name_contains=library.word)
    finally:
        api(admin_client, "DELETE", f"/books/{new_book}")

    assert page["content"] == "On the shelf."
    assert [b["id"] for b in before["books"]["items"]] == [library.read_book]
    assert {b["id"] for b in after["books"]["items"]} == {library.read_book, new_book}
    assert {b["id"] for b in top["books"]["items"]} == {library.read_book, new_book}


async def test_tools_hidden_by_the_scope(bookstack: BookStackInstance, library: Library) -> None:
    all_read = f"shelf:{library.shelf}=read,book:{library.write_book}=read"
    async with _mcp(bookstack, all_read) as mcp:
        read_only = {t.name for t in await mcp.list_tools()}
    async with _mcp(bookstack, library.scope) as mcp:
        writable = {t.name for t in await mcp.list_tools()}

    assert read_only >= READ_TOOLS
    assert not read_only & WRITE_TOOLS
    assert writable >= READ_TOOLS | WRITE_TOOLS
    assert "list_tags" not in read_only | writable
