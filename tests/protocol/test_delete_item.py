"""delete_item through the MCP protocol: visibility, the dry run and confirm rule, the scope and
error mapping. What BookStack does on a delete is proven in
tests/integration/test_delete_item.py."""

from __future__ import annotations

import asyncio
import contextlib
import json
from typing import Any

import httpx2
import pytest
from fastmcp import Client

from bookstack_mcp.tools.delete_item import LISTED, delete_item
from bookstack_mcp.tools.update_item import update_item
from bookstack_mcp.tools.update_page import update_page

from .conftest import FakeBookStack, MakeServer, RegistryCheck

STRUCTURE = "structure"
MISSING_PAGE = {"error": {"code": 404, "message": "Page not found."}}
MODEL_NOT_FOUND = "The requested resource could not be found."
MISSING_MODEL = {"error": {"code": 404, "message": MODEL_NOT_FOUND}}
MISSING_SHELF = {"error": {"code": 404, "message": "Shelf not found."}}
SECRET = "Payroll"  # noqa: S105 - a name outside the scope that must not leak

# Book 1 is read, book 2 write, book 3 delete (book entries); books 4 and 5 are on shelf 7
# (delete), book 6 on shelf 6 (write); book 9 and shelf 8 are outside.
SCOPE = "book:1=read,book:2=write,book:3=delete,shelf:7=delete,shelf:6=write"
BOOK_NAMES = {b: f"Book {b}" for b in (1, 2, 3, 4, 5, 6)} | {9: SECRET}


def _books_list(request: httpx2.Request) -> dict[str, Any]:
    book_id = int(request.url.params["filter[id]"])
    rows = [{"id": book_id, "name": BOOK_NAMES[book_id]}] if book_id in BOOK_NAMES else []
    return {"data": rows, "total": len(rows)}


def _page(page_id: int, book_id: int, chapter_id: int = 0) -> dict[str, Any]:
    return {
        "id": page_id,
        "name": f"Page {page_id}" if book_id != 9 else SECRET,
        "slug": f"page-{page_id}",
        "book_id": book_id,
        "chapter_id": chapter_id,
        "book_slug": f"book-{book_id}",
    }


def _shelf(shelf_id: int, books: list[int]) -> dict[str, Any]:
    return {
        "id": shelf_id,
        "name": f"Shelf {shelf_id}",
        "slug": f"shelf-{shelf_id}",
        "books": [{"id": b, "name": f"Book {b}", "slug": f"book-{b}"} for b in books],
    }


@pytest.fixture
def library(fake_bookstack: FakeBookStack) -> FakeBookStack:
    """Pages 10, 20, 30, 40 and 90 in books 1, 2, 3, 4 and 9 (page 30 in chapter 31);
    chapters 11, 21, 31 and 91 likewise; shelves 6, 7 and 8."""
    fake = fake_bookstack
    fake.add("GET", "/api/books", _books_list)
    for page_id, book_id in ((10, 1), (20, 2), (40, 4), (90, 9)):
        fake.add("GET", f"/api/pages/{page_id}", _page(page_id, book_id))
    fake.add("GET", "/api/pages/30", _page(30, 3, chapter_id=31))
    fake.add("GET", "/api/pages/99", MISSING_PAGE, status=404)
    for chapter_id, book_id in ((11, 1), (21, 2), (31, 3), (91, 9)):
        fake.add(
            "GET",
            f"/api/chapters/{chapter_id}",
            {
                "id": chapter_id,
                "name": f"Chapter {chapter_id}" if book_id != 9 else SECRET,
                "slug": f"chapter-{chapter_id}",
                "book_id": book_id,
                "book_slug": f"book-{book_id}",
                "pages": [_page(30, 3, chapter_id)] if chapter_id == 31 else [],
            },
        )
    fake.add("GET", "/api/chapters/99", MISSING_MODEL, status=404)
    fake.add("GET", "/api/books/99", MISSING_MODEL, status=404)
    fake.add("GET", "/api/shelves/6", _shelf(6, [6]))
    fake.add("GET", "/api/shelves/7", _shelf(7, [4, 5]))
    fake.add("GET", "/api/shelves/8", _shelf(8, [9]))
    fake.add("GET", "/api/shelves/99", MISSING_SHELF, status=404)
    for path in ("pages/10", "pages/20", "pages/30", "pages/40", "pages/90", "chapters/31"):
        fake.add("DELETE", f"/api/{path}", None, status=204)
    for path in ("books/3", "books/4", "books/5", "books/9", "shelves/7", "shelves/8"):
        fake.add("DELETE", f"/api/{path}", None, status=204)
    return fake


def _server(make_server: MakeServer, **settings: Any) -> Any:
    return make_server(tools=[delete_item], toolsets=STRUCTURE, **settings)


async def _call(server: Any, **args: Any) -> Any:
    async with Client(server) as mcp:
        return await mcp.call_tool("delete_item", args, raise_on_error=False)


async def _ok(server: Any, **args: Any) -> dict[str, Any]:
    result = await _call(server, **args)
    assert not result.is_error, result.content
    content: dict[str, Any] = result.structured_content
    return content


async def _error(server: Any, **args: Any) -> str:
    result = await _call(server, **args)
    assert result.is_error
    return str(result.content[0].text)


def _deleted(fake: FakeBookStack) -> list[str]:
    return [r.url.path for r in fake.requests if r.method == "DELETE"]


def _requests(fake: FakeBookStack) -> list[str]:
    return [f"{r.method} {r.url.path}" for r in fake.requests]


# -- visibility ------------------------------------------------------------------------


async def test_annotations_and_tags(make_server: MakeServer) -> None:
    async with Client(_server(make_server, allow_delete=True)) as mcp:
        [tool] = await mcp.list_tools()
    assert tool.annotations is not None
    assert tool.annotations.read_only_hint is False
    assert tool.annotations.destructive_hint is True
    assert tool.annotations.idempotent_hint is False
    assert sorted(tool.meta["fastmcp"]["tags"]) == ["destructive", "structure", "write"]
    props = tool.input_schema["properties"]
    assert props["dry_run"]["type"] == props["confirm"]["type"] == "boolean"
    assert props["dry_run"]["default"] is True
    assert props["confirm"]["default"] is False


@pytest.mark.parametrize(
    "settings",
    [
        {},  # no scope, and BOOKSTACK_MCP_ALLOW_DELETE is off
        {"allow_delete": True, "read_only": True},
        {"scope": "book:1=write,shelf:7=write"},
        {"scope": "book:1=write", "allow_delete": True},  # the switch does not widen a scope
        {"scope": "book:1=delete,shelf:7=delete", "read_only": True},
        {"scope": "book:1=delete", "toolsets": "core"},
    ],
)
async def test_hidden_unless_a_delete_is_possible(
    make_server: MakeServer, settings: dict[str, Any]
) -> None:
    settings = {"toolsets": STRUCTURE} | settings
    async with Client(make_server(tools=[delete_item], **settings)) as mcp:
        assert await mcp.list_tools() == []


@pytest.mark.parametrize(
    "settings",
    [
        {"allow_delete": True},
        {"scope": "book:1=read,book:2=delete"},
        {"scope": "shelf:7=delete"},
    ],
)
async def test_listed_when_a_delete_is_possible(
    make_server: MakeServer, settings: dict[str, Any]
) -> None:
    async with Client(_server(make_server, **settings)) as mcp:
        assert [t.name for t in await mcp.list_tools()] == ["delete_item"]


# -- dry run and confirm ---------------------------------------------------------------


async def test_dry_run_is_the_default(make_server: MakeServer, library: FakeBookStack) -> None:
    server = _server(make_server, scope=SCOPE)
    out = await _ok(server, kind="page", id=30)
    assert out["deleted"] is False
    assert (out["kind"], out["id"], out["name"]) == ("page", 30, "Page 30")
    assert out["book"] == {"kind": "book", "id": 3, "name": "Book 3"}
    assert out["chapter_id"] == 31
    assert out["url"] == "https://docs.example.com/link/30"
    assert out["notes"] == [
        "Nothing was deleted: this was a dry run. To delete, call again with dry_run=false and "
        "confirm=true."
    ]
    assert _deleted(library) == []


@pytest.mark.parametrize(
    ("args", "why"),
    [
        ({"dry_run": True, "confirm": True}, "this was a dry run (confirm=true deletes only"),
        ({"dry_run": False}, "dry_run=false deletes only together with confirm=true"),
        ({"confirm": True}, "this was a dry run (confirm=true deletes only"),
        ({"dry_run": False, "confirm": False}, "dry_run=false deletes only together with"),
    ],
)
async def test_only_dry_run_false_and_confirm_delete(
    make_server: MakeServer, library: FakeBookStack, args: dict[str, Any], why: str
) -> None:
    out = await _ok(_server(make_server, scope=SCOPE), kind="page", id=30, **args)
    assert out["deleted"] is False
    assert out["notes"][-1].startswith(f"Nothing was deleted: {why}")
    assert _deleted(library) == []


@pytest.mark.parametrize(
    "args",
    [
        {"dry_run": "false", "confirm": "true"},
        {"dry_run": False, "confirm": "yes"},
        {"dry_run": "no", "confirm": True},
        {"dry_run": "False", "confirm": "TRUE"},
        {"dry_run": 0, "confirm": 1},
        {"dry_run": False, "confirm": 1},
        {"dry_run": 0.0, "confirm": True},
        {"dry_run": "0", "confirm": "1"},
    ],
)
async def test_dry_run_and_confirm_take_booleans_only(
    make_server: MakeServer, library: FakeBookStack, args: dict[str, Any]
) -> None:
    result = await _call(_server(make_server, scope=SCOPE), kind="page", id=30, **args)
    assert result.is_error
    assert "valid boolean" in result.content[0].text
    assert _deleted(library) == []


async def test_delete_a_page(make_server: MakeServer, library: FakeBookStack) -> None:
    out = await _ok(
        _server(make_server, scope=SCOPE), kind="page", id=30, dry_run=False, confirm=True
    )
    assert out["deleted"] is True
    assert out["name"] == "Page 30"
    assert out["notes"] == [
        "Sent to BookStack's recycle bin. Someone allowed to manage settings and permissions can "
        "restore it from Settings, Maintenance, Recycle Bin, until the bin is emptied or BookStack "
        "clears it (its RECYCLE_BIN_LIFETIME, 30 days by default; with 0 a delete is final at "
        "once)."
    ]
    assert _deleted(library) == ["/api/pages/30"]


async def test_delete_without_a_scope(make_server: MakeServer, library: FakeBookStack) -> None:
    server = _server(make_server, allow_delete=True)
    out = await _ok(server, kind="page", id=90, dry_run=False, confirm=True)
    assert (out["deleted"], out["book"]["name"]) == (True, SECRET)
    assert _requests(library) == ["GET /api/pages/90", "GET /api/books", "DELETE /api/pages/90"]


async def test_book_lists_what_goes_with_it(
    make_server: MakeServer, fake_bookstack: FakeBookStack
) -> None:
    contents: list[dict[str, Any]] = [
        {
            "type": "chapter",
            "id": 100,
            "name": "First",
            "pages": [{"id": 1000 + n, "name": f"In first {n}"} for n in range(30)],
        },
        {"type": "page", "id": 200, "name": "Loose"},
        {
            "type": "chapter",
            "id": 300,
            "name": "Second",
            "pages": [{"id": 3000 + n, "name": f"In second {n}"} for n in range(25)],
        },
        {"type": "chapter", "id": 400, "name": "Empty", "pages": []},
    ]
    fake_bookstack.add(
        "GET", "/api/books/3", {"id": 3, "name": "Manual", "slug": "manual", "contents": contents}
    )
    fake_bookstack.add("DELETE", "/api/books/3", None, status=204)
    server = _server(make_server, scope=SCOPE)

    out = await _ok(server, kind="book", id=3)
    assert (out["name"], out["chapters"], out["pages"]) == ("Manual", 3, 56)
    assert out["url"] == "https://docs.example.com/books/manual"
    items = [(i["kind"], i["id"]) for i in out["items"]]
    assert len(items) == LISTED == 50
    assert items[:3] == [("chapter", 100), ("page", 1000), ("page", 1001)]
    assert items[30:33] == [("page", 1029), ("page", 200), ("chapter", 300)]
    assert items[-1] == ("page", 3016)
    assert out["notes"][0].startswith("BookStack deletes everything in it, also chapters and pages")
    assert _deleted(fake_bookstack) == []

    out = await _ok(server, kind="book", id=3, dry_run=False, confirm=True)
    assert out["deleted"] is True
    assert out["notes"][-1].startswith("Sent to BookStack's recycle bin, with everything in it.")
    assert _deleted(fake_bookstack) == ["/api/books/3"]


async def test_chapter_lists_its_pages(make_server: MakeServer, library: FakeBookStack) -> None:
    out = await _ok(_server(make_server, scope=SCOPE), kind="chapter", id=31)
    assert out["book"] == {"kind": "book", "id": 3, "name": "Book 3"}
    assert (out["pages"], out["items"]) == (1, [{"kind": "page", "id": 30, "name": "Page 30"}])
    assert out["url"] == "https://docs.example.com/books/book-3/chapter/chapter-31"
    assert out["chapters"] is None and out["books"] is None
    assert _deleted(library) == []


async def test_shelf_keeps_its_books(make_server: MakeServer, library: FakeBookStack) -> None:
    out = await _ok(_server(make_server, scope=SCOPE), kind="shelf", id=7)
    assert (out["name"], out["books"]) == ("Shelf 7", 2)
    assert [i["id"] for i in out["items"]] == [4, 5]
    assert out["notes"][:2] == [
        "Only the shelf goes: its books stay, with their chapters and pages.",
        "This shelf is an entry of the server's grant: once it is deleted, the books that are "
        "in the grant only through it are out of the grant.",
    ]
    out = await _ok(_server(make_server, allow_delete=True), kind="shelf", id=8)
    assert out["notes"][0] == "Only the shelf goes: its books stay, with their chapters and pages."
    assert "scope" not in out["notes"][1]
    assert _deleted(library) == []


# -- the scope -------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("kind", "item_id", "message"),
    [
        ("page", 10, "Book 1 does not allow delete on this server: its grant gives r"),
        ("page", 20, "Book 2 does not allow delete on this server: its grant gives rcu"),
        ("chapter", 11, "Book 1 does not allow delete on this server"),
        ("chapter", 21, "Book 2 does not allow delete on this server"),
        ("book", 1, "Book 1 does not allow delete on this server"),
        ("book", 2, "Book 2 does not allow delete on this server"),
        ("shelf", 6, "Shelf 6 does not allow delete on this server: its grant gives rcu"),
    ],
)
async def test_items_without_a_delete_grant_are_refused(
    make_server: MakeServer, library: FakeBookStack, kind: str, item_id: int, message: str
) -> None:
    server = _server(make_server, scope=SCOPE)
    for args in ({}, {"dry_run": False, "confirm": True}):
        error = await _error(server, kind=kind, id=item_id, **args)
        assert error.startswith(message)
        assert "Nothing was deleted" in error
    assert _deleted(library) == []


@pytest.mark.parametrize(
    ("kind", "outside", "missing"),
    [("page", 90, 99), ("chapter", 91, 99), ("book", 9, 99), ("shelf", 8, 99)],
)
async def test_items_outside_the_scope_look_missing(
    make_server: MakeServer, library: FakeBookStack, kind: str, outside: int, missing: int
) -> None:
    server = _server(make_server, scope=SCOPE)
    for args in ({}, {"dry_run": False, "confirm": True}):
        error = await _error(server, kind=kind, id=outside, **args)
        assert error == await _error(server, kind=kind, id=missing, **args)
        assert error.startswith("BookStack error (HTTP 404)")
        assert SECRET not in error
    assert _deleted(library) == []


async def test_books_on_a_delete_shelf_can_be_deleted(
    make_server: MakeServer, library: FakeBookStack
) -> None:
    library.add("GET", "/api/books/4", {"id": 4, "name": "Book 4", "slug": "b4", "contents": []})
    server = _server(make_server, scope=SCOPE)
    assert (await _ok(server, kind="page", id=40, dry_run=False, confirm=True))["deleted"]
    assert (await _ok(server, kind="book", id=4, dry_run=False, confirm=True))["deleted"]
    assert _deleted(library) == ["/api/pages/40", "/api/books/4"]


@pytest.mark.parametrize(
    ("kind", "item_id", "missing"),
    [("book", 5, MODEL_NOT_FOUND), ("chapter", 51, MODEL_NOT_FOUND), ("page", 50, "Page not")],
)
async def test_a_real_delete_reads_the_shelves_again_first(
    make_server: MakeServer, library: FakeBookStack, kind: str, item_id: int, missing: str
) -> None:
    library.add("GET", "/api/books/5", {"id": 5, "name": "Book 5", "slug": "b5", "contents": []})
    library.add("GET", "/api/chapters/51", {"id": 51, "name": "Ch", "book_id": 5, "pages": []})
    library.add("GET", "/api/pages/50", _page(50, 5))
    server = _server(make_server, scope=SCOPE)
    assert (await _ok(server, kind=kind, id=item_id))["deleted"] is False

    # Someone takes book 5 off shelf 7 while the scope's list of it is cached.
    library.add("GET", "/api/shelves/7", _shelf(7, [4]))
    error = await _error(server, kind=kind, id=item_id, dry_run=False, confirm=True)
    assert error.startswith(f"BookStack error (HTTP 404): {missing}")
    assert _deleted(library) == []


def _shelf_reads(fake: FakeBookStack) -> list[str]:
    return [r for r in _requests(fake) if r.startswith("GET /api/shelves/")]


async def test_a_real_delete_reads_again_only_the_delete_shelves_holding_the_book(
    make_server: MakeServer, library: FakeBookStack
) -> None:
    library.add("GET", "/api/books/4", {"id": 4, "name": "Book 4", "slug": "b4", "contents": []})
    library.add("GET", "/api/shelves/9", _shelf(9, [6]))
    server = _server(make_server, scope=SCOPE + ",shelf:9=delete")
    assert (await _ok(server, kind="book", id=4))["deleted"] is False
    assert sorted(_shelf_reads(library)) == [f"GET /api/shelves/{s}" for s in (6, 7, 9)]

    # Book 4 is on delete shelf 7 only: that list decides, the others do not.
    for kind, item_id in (("page", 40), ("book", 4)):
        assert (await _ok(server, kind=kind, id=item_id, dry_run=False, confirm=True))["deleted"]
    assert _shelf_reads(library)[3:] == ["GET /api/shelves/7"] * 2


@pytest.mark.parametrize(("kind", "item_id"), [("book", 3), ("page", 30), ("chapter", 31)])
async def test_a_real_delete_reads_no_shelves_for_a_book_with_its_own_entry(
    make_server: MakeServer, library: FakeBookStack, kind: str, item_id: int
) -> None:
    library.add("GET", "/api/books/3", {"id": 3, "name": "Book 3", "slug": "b3", "contents": []})
    server = _server(make_server, scope=SCOPE)
    assert (await _ok(server, kind=kind, id=item_id, dry_run=False, confirm=True))["deleted"]
    assert _shelf_reads(library) == []


async def test_a_real_shelf_delete_reads_only_that_shelf(
    make_server: MakeServer, library: FakeBookStack
) -> None:
    server = _server(make_server, scope=SCOPE)
    assert (await _ok(server, kind="shelf", id=7, dry_run=False, confirm=True))["deleted"]
    assert _shelf_reads(library) == ["GET /api/shelves/7"]


async def test_deleting_a_shelf_entry_takes_its_books_out_of_the_scope(
    make_server: MakeServer, library: FakeBookStack
) -> None:
    library.add("GET", "/api/books/4", {"id": 4, "name": "Book 4", "slug": "b4", "contents": []})
    server = _server(make_server, scope=SCOPE)
    assert (await _ok(server, kind="book", id=4))["deleted"] is False

    out = await _ok(server, kind="shelf", id=7, dry_run=False, confirm=True)
    assert (out["deleted"], out["books"]) == (True, 2)
    assert _deleted(library) == ["/api/shelves/7"]
    reads = _requests(library).count("GET /api/shelves/7")

    # Book 4 was in the scope through shelf 7 only; the deleted shelf covers no books.
    error = await _error(server, kind="book", id=4)
    assert error.startswith("BookStack error (HTTP 404): The requested resource could not be")
    assert _requests(library).count("GET /api/shelves/7") == reads


# -- no write makes an item deletable --------------------------------------------------


async def test_a_write_book_cannot_be_put_on_a_delete_shelf_to_delete_it(
    make_server: MakeServer, library: FakeBookStack
) -> None:
    library.add("GET", "/api/books/6", {"id": 6, "name": "Book 6", "slug": "b6", "contents": []})
    library.add("PUT", "/api/shelves/7", _shelf(7, [4, 5, 6]))
    library.add("DELETE", "/api/books/6", None, status=204)
    server = make_server(tools=[delete_item, update_item], toolsets=STRUCTURE, scope=SCOPE)
    async with Client(server) as mcp:
        join = await mcp.call_tool(
            "update_item", {"kind": "shelf", "id": 7, "add_books": [6]}, raise_on_error=False
        )
        delete = await mcp.call_tool(
            "delete_item",
            {"kind": "book", "id": 6, "dry_run": False, "confirm": True},
            raise_on_error=False,
        )
    assert join.is_error
    assert join.content[0].text.startswith("Book 6 cannot join shelf 7: on it,")
    assert delete.is_error
    assert delete.content[0].text.startswith("Book 6 does not allow delete on this server")
    assert [r for r in _requests(library) if not r.startswith("GET")] == []


@pytest.mark.parametrize(
    ("tool", "args"),
    [
        ("update_item", {"kind": "chapter", "id": 21, "book_id": 3}),
        ("update_page", {"page_id": 20, "book_id": 3}),
        ("update_page", {"page_id": 20, "chapter_id": 31}),
    ],
)
async def test_content_cannot_be_moved_into_a_delete_book_to_delete_it(
    make_server: MakeServer, library: FakeBookStack, tool: str, args: dict[str, Any]
) -> None:
    library.add("PUT", "/api/chapters/21", {"id": 21, "book_id": 3})
    library.add("PUT", "/api/pages/20", _page(20, 3))
    server = make_server(
        tools=[delete_item, update_item, update_page], toolsets="core,structure", scope=SCOPE
    )
    async with Client(server) as mcp:
        move = await mcp.call_tool(tool, args, raise_on_error=False)
    assert move.is_error
    item = "Chapter 21" if tool == "update_item" else "Page 20"
    target = "chapter 31 in book 3" if "chapter_id" in args else "book 3"
    assert move.content[0].text.startswith(
        f"{item} cannot move from book 2 to {target}: the grant allows d more in {target} "
        "than in book 2."
    )
    assert [r for r in _requests(library) if not r.startswith("GET")] == []


def _movable_page(fake: FakeBookStack, page_id: int, book_id: int) -> None:
    """Page `page_id` in book `book_id`, which a `PUT` with `book_id` moves."""
    book = [book_id]

    def read(_request: httpx2.Request) -> dict[str, Any]:
        return _page(page_id, book[0])

    def move(request: httpx2.Request) -> dict[str, Any]:
        book[0] = json.loads(request.content).get("book_id", book[0])
        return _page(page_id, book[0])

    fake.add("GET", f"/api/pages/{page_id}", read)
    fake.add("PUT", f"/api/pages/{page_id}", move)
    fake.add("DELETE", f"/api/pages/{page_id}", None, status=204)


async def test_a_move_reads_the_shelves_again_when_its_book_lost_its_shelf(
    make_server: MakeServer, library: FakeBookStack
) -> None:
    _movable_page(library, 50, 5)  # book 5 is in the scope through shelf 7 only
    server = make_server(tools=[delete_item, update_page], toolsets="core,structure", scope=SCOPE)
    async with Client(server) as mcp:
        dry_run = await mcp.call_tool("delete_item", {"kind": "page", "id": 50})
        assert dry_run.structured_content["deleted"] is False
        # Someone takes book 5 off shelf 7 while the scope's list of it is cached.
        library.add("GET", "/api/shelves/7", _shelf(7, [4]))
        move = await mcp.call_tool(
            "update_page", {"page_id": 50, "book_id": 3}, raise_on_error=False
        )
        delete = await mcp.call_tool(
            "delete_item",
            {"kind": "page", "id": 50, "dry_run": False, "confirm": True},
            raise_on_error=False,
        )
    assert move.is_error
    assert move.content[0].text.startswith("BookStack error (HTTP 404): Page not found.")
    assert delete.is_error
    assert [r for r in _requests(library) if not r.startswith("GET")] == []


async def test_a_move_reads_the_shelves_again_when_its_target_joined_a_shelf(
    make_server: MakeServer, library: FakeBookStack
) -> None:
    _movable_page(library, 20, 2)
    library.add("GET", "/api/books/6", {"id": 6, "name": "Book 6", "slug": "b6", "contents": []})
    server = make_server(tools=[delete_item, update_page], toolsets="core,structure", scope=SCOPE)
    async with Client(server) as mcp:
        dry_run = await mcp.call_tool(
            "delete_item", {"kind": "book", "id": 6}, raise_on_error=False
        )
        assert dry_run.content[0].text.startswith("Book 6 does not allow delete on this server")
        # The operator puts book 6 on shelf 7 while the scope's list of it is cached.
        library.add("GET", "/api/shelves/7", _shelf(7, [4, 5, 6]))
        move = await mcp.call_tool(
            "update_page", {"page_id": 20, "book_id": 6}, raise_on_error=False
        )
    assert move.is_error
    assert move.content[0].text.startswith(
        "Page 20 cannot move from book 2 to book 6: the grant allows d more in book 6 "
        "than in book 2."
    )
    assert [r for r in _requests(library) if not r.startswith("GET")] == []


async def test_a_move_into_a_chapter_whose_book_left_the_scope_looks_missing(
    make_server: MakeServer, library: FakeBookStack
) -> None:
    _movable_page(library, 40, 4)  # books 4 and 5 are in the scope through shelf 7
    library.add("GET", "/api/chapters/51", {"id": 51, "name": "Ch", "book_id": 5, "pages": []})
    server = make_server(tools=[delete_item, update_page], toolsets="core,structure", scope=SCOPE)
    async with Client(server) as mcp:
        await mcp.call_tool("delete_item", {"kind": "page", "id": 40})
        library.add("GET", "/api/shelves/7", _shelf(7, [4]))  # book 5 leaves shelf 7
        move = await mcp.call_tool(
            "update_page", {"page_id": 40, "chapter_id": 51}, raise_on_error=False
        )
    assert move.is_error
    assert move.content[0].text.startswith(f"BookStack error (HTTP 404): {MODEL_NOT_FOUND}")
    assert [r for r in _requests(library) if not r.startswith("GET")] == []


# -- calls that wait for each other ----------------------------------------------------

HOLD_S = 0.3
"""How long a held request waits for the DELETE a missing lock would let through."""


async def test_a_page_delete_waits_for_an_update_of_the_page(
    make_server: MakeServer, library: FakeBookStack, registry_check: RegistryCheck
) -> None:
    put_sent, deleted = asyncio.Event(), asyncio.Event()

    async def hold_the_put(request: httpx2.Request) -> httpx2.Response:
        if request.method == "PUT":
            put_sent.set()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(deleted.wait(), HOLD_S)
        if request.method == "DELETE":
            deleted.set()
        return library.handler(request)

    registry_check.handler = hold_the_put
    library.add("PUT", "/api/pages/30", _page(30, 3, chapter_id=31))
    server = make_server(
        tools=[delete_item, update_page], toolsets="core,structure", scope="book:3=delete"
    )

    async def delete_once_the_update_writes() -> Any:
        await put_sent.wait()
        return await mcp.call_tool(
            "delete_item", {"kind": "page", "id": 30, "dry_run": False, "confirm": True}
        )

    async with Client(server) as mcp:
        await asyncio.gather(
            mcp.call_tool("update_page", {"page_id": 30, "name": "Renamed"}),
            delete_once_the_update_writes(),
        )
    # The update reads, writes and reads back the page before the delete reads it.
    assert [r for r in _requests(library) if r.endswith("/api/pages/30")] == [
        "GET /api/pages/30",
        "PUT /api/pages/30",
        "GET /api/pages/30",
        "GET /api/pages/30",
        "DELETE /api/pages/30",
    ]


async def test_a_shelf_delete_waits_for_an_update_of_the_shelf(
    make_server: MakeServer, library: FakeBookStack, registry_check: RegistryCheck
) -> None:
    """update_item caches the books it reads back from the shelf; deleting the shelf while it
    reads must not let that cache bring back the deleted shelf's books."""
    library.add("GET", "/api/books/4", {"id": 4, "name": "Book 4", "slug": "b4", "contents": []})
    library.add("PUT", "/api/shelves/7", {"id": 7, "name": "Renamed", "slug": "shelf-7"})
    reading_back, deleted = asyncio.Event(), asyncio.Event()

    async def hold_the_read_back(request: httpx2.Request) -> httpx2.Response:
        put = any(r.method == "PUT" for r in library.requests)
        shelf = request.method == "GET" and request.url.path == "/api/shelves/7"
        if shelf and put and not reading_back.is_set():
            reading_back.set()  # update_item's read back answers with the books on it
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(deleted.wait(), HOLD_S)
        if request.method == "DELETE":
            deleted.set()
        return library.handler(request)

    registry_check.handler = hold_the_read_back
    server = make_server(tools=[delete_item, update_item], toolsets=STRUCTURE, scope=SCOPE)

    async def delete_while_the_update_reads_back() -> Any:
        await reading_back.wait()
        return await mcp.call_tool(
            "delete_item", {"kind": "shelf", "id": 7, "dry_run": False, "confirm": True}
        )

    async with Client(server) as mcp:
        # Book 4 is deletable through shelf 7, and the shelf lists are fresh.
        dry_run = await mcp.call_tool("delete_item", {"kind": "book", "id": 4})
        assert dry_run.structured_content["deleted"] is False
        await asyncio.gather(
            mcp.call_tool("update_item", {"kind": "shelf", "id": 7, "name": "Renamed"}),
            delete_while_the_update_reads_back(),
        )
        after = await mcp.call_tool("delete_item", {"kind": "book", "id": 4}, raise_on_error=False)
    assert _deleted(library) == ["/api/shelves/7"]
    assert after.is_error
    assert after.content[0].text.startswith("BookStack error (HTTP 404): The requested resource")


async def test_bookstack_errors_are_mapped(make_server: MakeServer, library: FakeBookStack) -> None:
    library.add(
        "DELETE",
        "/api/pages/30",
        {"error": {"code": 403, "message": "You do not have permission to perform this action."}},
        status=403,
    )
    error = await _error(
        _server(make_server, scope=SCOPE), kind="page", id=30, dry_run=False, confirm=True
    )
    assert error.startswith(
        "BookStack error (HTTP 403): You do not have permission to perform this action. Hint:"
    )


async def test_shelf_dry_run_leaves_out_books_the_grant_hides(
    make_server: MakeServer, library: FakeBookStack
) -> None:
    library.add(
        "GET",
        "/api/shelves/7",
        _shelf(7, [4, 5])
        | {
            "books": [
                {"id": 4, "name": "Book 4", "slug": "book-4"},
                {"id": 5, "name": SECRET, "slug": "payroll"},
            ]
        },
    )
    server = _server(make_server, grant="shelf:7=rcud,book:5=")
    for args in ({}, {"dry_run": False, "confirm": True}):
        out = await _ok(server, kind="shelf", id=7, **args)
        assert (out["books"], [i["id"] for i in out["items"]]) == (1, [4])
        assert SECRET not in json.dumps(out)
