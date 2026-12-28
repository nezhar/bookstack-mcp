"""update_item through the MCP protocol: arguments, request bodies, the shelf book list,
verification notes, visibility, the scope and error mapping. What BookStack does with them is
proven in tests/integration/test_structure.py."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import httpx2
import pytest
from fastmcp import Client

from bookstack_mcp.client import BookStackClient
from bookstack_mcp.server import build_server
from bookstack_mcp.tools.update_item import update_item

from .conftest import (
    BASE_URL,
    FakeBookStack,
    MakeServer,
    RegistryCheck,
    make_settings,
    system_info,
)

STRUCTURE = "structure"
MISSING_CHAPTER = {"error": {"code": 404, "message": "The requested resource could not be found."}}
MISSING_SHELF = {"error": {"code": 404, "message": "Shelf not found."}}
SECRET = "Payroll"  # noqa: S105 - a chapter name that must not leak


def _book(**overrides: Any) -> dict[str, Any]:
    book: dict[str, Any] = {"id": 2, "name": "Ops", "slug": "ops", "description": "", "tags": []}
    book.update(overrides)
    return book


def _chapter(**overrides: Any) -> dict[str, Any]:
    chapter: dict[str, Any] = {
        "id": 8,
        "book_id": 2,
        "book_slug": "ops",
        "name": "Setup",
        "slug": "setup",
        "description": "",
        "tags": [],
    }
    chapter.update(overrides)
    return chapter


def _shelf(books: list[int], **overrides: Any) -> dict[str, Any]:
    shelf: dict[str, Any] = {
        "id": 7,
        "name": "Teams",
        "slug": "teams",
        "description": "",
        "tags": [],
        "books": [{"id": b, "name": f"Book {b}", "slug": f"b{b}"} for b in books],
    }
    shelf.update(overrides)
    return shelf


class ShelfStore:
    """A fake shelf 7 whose book list a `PUT /api/shelves/7` replaces, as BookStack does for
    books it can see (ids it cannot find are dropped)."""

    def __init__(self, fake: FakeBookStack, books: list[int], known: set[int] | None = None):
        self.books = books
        self.known = known
        fake.add("GET", "/api/shelves/7", lambda _r: _shelf(self.books))
        fake.add("PUT", "/api/shelves/7", self.put)

    def put(self, request: httpx2.Request) -> dict[str, Any]:
        body = json.loads(request.content)
        if "books" in body:
            self.books = [b for b in body["books"] if self.known is None or b in self.known]
        fields = {k: v for k, v in body.items() if k in ("name", "description", "tags")}
        shelf = _shelf([], **fields)
        del shelf["books"]
        return shelf


def _sent(fake: FakeBookStack, method: str) -> list[dict[str, Any]]:
    return [json.loads(r.content) for r in fake.requests if r.method == method]


def _paths(fake: FakeBookStack, method: str) -> list[str]:
    return [r.url.path for r in fake.requests if r.method == method]


async def _call(server: Any, **args: Any) -> Any:
    async with Client(server) as mcp:
        return await mcp.call_tool("update_item", args, raise_on_error=False)


async def _ok(server: Any, **args: Any) -> dict[str, Any]:
    result = await _call(server, **args)
    assert not result.is_error, result.content
    content: dict[str, Any] = result.structured_content
    return content


async def _error(server: Any, **args: Any) -> str:
    result = await _call(server, **args)
    assert result.is_error
    return str(result.content[0].text)


def _server(make_server: MakeServer, **settings: Any) -> Any:
    return make_server(tools=[update_item], toolsets=STRUCTURE, **settings)


# -- visibility and arguments ----------------------------------------------------------


async def test_annotations_and_visibility(make_server: MakeServer) -> None:
    async with Client(_server(make_server)) as mcp:
        [tool] = await mcp.list_tools()
    assert tool.annotations is not None
    assert tool.annotations.read_only_hint is False
    assert tool.annotations.destructive_hint is False
    assert tool.annotations.idempotent_hint is True
    for hidden in (
        make_server(tools=[update_item]),
        _server(make_server, read_only=True),
        _server(make_server, scope="shelf:7=read,book:1=read"),
    ):
        async with Client(hidden) as mcp:
            assert await mcp.list_tools() == []


async def test_argument_errors(make_server: MakeServer, fake_bookstack: FakeBookStack) -> None:
    server = _server(make_server)
    cases = [
        ({"kind": "book", "id": 2}, "Nothing to update"),
        ({"kind": "book", "id": 2, "book_id": 3}, "book_id moves a chapter; leave it out"),
        ({"kind": "shelf", "id": 7, "book_id": 3}, "book_id moves a chapter"),
        ({"kind": "chapter", "id": 8, "books": [1]}, "change a shelf's books; leave them out"),
        ({"kind": "book", "id": 2, "add_books": [1]}, "change a shelf's books"),
        ({"kind": "shelf", "id": 7, "books": [1], "add_books": [2]}, "not both"),
        ({"kind": "shelf", "id": 7, "books": [], "remove_books": [2]}, "not both"),
        (
            {"kind": "shelf", "id": 7, "add_books": [1, 2], "remove_books": [2, 3]},
            "Books 2 are in both add_books and remove_books",
        ),
        ({"kind": "book", "id": 2, "name": "   "}, "name must not be blank"),
        ({"kind": "shelf", "id": 7, "name": "\u200b\ufeff"}, "name must not be blank"),
        # BookStack keeps 191 characters of a trimmed name and cuts the rest without an error.
        ({"kind": "book", "id": 2, "name": "n" * 192}, "191"),
        ({"kind": "chapter", "id": 8, "name": "\u200b" + "n" * 192}, "191"),
        ({"kind": "shelf", "id": 7, "name": "n" * 255}, "191"),
    ]
    for args, message in cases:
        assert message in await _error(server, **args)
    assert fake_bookstack.requests == []


# -- books and chapters ----------------------------------------------------------------


async def test_name_is_compared_as_bookstack_trims_it(
    make_server: MakeServer, fake_bookstack: FakeBookStack
) -> None:
    # BookStack strips whitespace and invisible characters such as U+200B from both ends.
    fake_bookstack.add("PUT", "/api/books/2", _book(name="Operations", slug="operations"))
    out = await _ok(_server(make_server), kind="book", id=2, name="\u3000Operations\u200b")
    assert (out["verified"], out["notes"]) == (True, [])


async def test_update_book(make_server: MakeServer, fake_bookstack: FakeBookStack) -> None:
    tags = [{"name": "team", "value": "ops"}, {"name": "reviewed", "value": ""}]
    fake_bookstack.add(
        "PUT",
        "/api/books/2",
        _book(name="Operations", slug="operations", description="Runbooks.", tags=tags),
    )
    out = await _ok(
        _server(make_server),
        kind="book",
        id=2,
        name="Operations",
        description="Runbooks.",
        tags=[{"name": "team", "value": "ops"}, {"name": "reviewed"}],
    )
    assert _sent(fake_bookstack, "PUT") == [
        {"name": "Operations", "description": "Runbooks.", "tags": tags}
    ]
    assert out == {
        "kind": "book",
        "id": 2,
        "name": "Operations",
        "url": f"{BASE_URL}/books/operations",
        "changed": ["name", "description", "tags"],
        "book_id": None,
        "books": None,
        "tags": tags,
        "verified": True,
        "notes": [],
    }


async def test_empty_tags_are_sent(make_server: MakeServer, fake_bookstack: FakeBookStack) -> None:
    fake_bookstack.add("PUT", "/api/books/2", _book())
    out = await _ok(_server(make_server), kind="book", id=2, tags=[])
    assert _sent(fake_bookstack, "PUT") == [{"tags": []}]
    assert (out["tags"], out["verified"]) == ([], True)


async def test_mismatches_are_noted(make_server: MakeServer, fake_bookstack: FakeBookStack) -> None:
    fake_bookstack.add("PUT", "/api/books/2", _book(name="Ops", tags=[]))
    out = await _ok(
        _server(make_server),
        kind="book",
        id=2,
        name="Operations",
        description="Runbooks.",
        tags=[{"name": "team", "value": "ops"}],
    )
    assert out["verified"] is False
    assert out["notes"] == [
        "name: sent 'Operations', but it is named 'Ops'.",
        "description: the stored description differs from the one sent.",
        "tags: the stored tags differ from the tags sent.",
    ]


async def test_move_chapter(make_server: MakeServer, fake_bookstack: FakeBookStack) -> None:
    fake_bookstack.add("GET", "/api/books", {"data": [{"id": 3, "name": "Dev"}], "total": 1})
    fake_bookstack.add("PUT", "/api/chapters/8", _chapter(book_id=3, book_slug="dev"))
    out = await _ok(_server(make_server), kind="chapter", id=8, book_id=3)
    [listing] = [r for r in fake_bookstack.requests if r.url.path == "/api/books"]
    assert dict(listing.url.params) == {"count": "1", "filter[id]": "3"}
    assert _sent(fake_bookstack, "PUT") == [{"book_id": 3}]
    assert (out["book_id"], out["verified"], out["changed"]) == (3, True, ["book_id"])
    assert out["url"] == f"{BASE_URL}/books/dev/chapter/setup"


async def test_move_chapter_to_a_book_not_found(
    make_server: MakeServer, fake_bookstack: FakeBookStack
) -> None:
    fake_bookstack.add("GET", "/api/books", {"data": [], "total": 0})
    message = await _error(_server(make_server), kind="chapter", id=8, book_id=3, name="x")
    assert message.startswith("Book 3 was not found, or the API user cannot see it")
    assert "Nothing was written" in message
    assert _paths(fake_bookstack, "PUT") == []


async def test_chapter_not_moved_is_noted(
    make_server: MakeServer, fake_bookstack: FakeBookStack
) -> None:
    fake_bookstack.add("GET", "/api/books", {"data": [{"id": 3}], "total": 1})
    fake_bookstack.add("PUT", "/api/chapters/8", _chapter(book_id=2))
    out = await _ok(_server(make_server), kind="chapter", id=8, book_id=3)
    assert out["verified"] is False
    assert out["notes"] == [
        "book_id: the chapter was to move to book 3, but it is in book 2.",
    ]


async def test_permission_error_is_mapped(
    make_server: MakeServer, fake_bookstack: FakeBookStack
) -> None:
    denied = {"error": {"code": 403, "message": "You do not have permission."}}
    fake_bookstack.add("PUT", "/api/chapters/8", denied, status=403)
    message = await _error(_server(make_server), kind="chapter", id=8, name="x")
    assert message.startswith("BookStack error (HTTP 403): You do not have permission.")


# -- shelves ---------------------------------------------------------------------------


async def test_add_and_remove_books_keep_the_order(
    make_server: MakeServer, fake_bookstack: FakeBookStack
) -> None:
    store = ShelfStore(fake_bookstack, [5, 1, 4, 2])
    out = await _ok(_server(make_server), kind="shelf", id=7, add_books=[9, 3, 9], remove_books=[1])
    assert _sent(fake_bookstack, "PUT") == [{"books": [5, 4, 2, 9, 3]}]
    assert store.books == [5, 4, 2, 9, 3]
    assert [b["id"] for b in out["books"]] == [5, 4, 2, 9, 3]
    assert (out["changed"], out["verified"], out["notes"]) == (["books"], True, [])
    assert out["url"] == f"{BASE_URL}/shelves/teams"


async def test_books_already_there_or_absent_are_noted(
    make_server: MakeServer, fake_bookstack: FakeBookStack
) -> None:
    ShelfStore(fake_bookstack, [5, 1])
    out = await _ok(_server(make_server), kind="shelf", id=7, add_books=[1, 6], remove_books=[8, 3])
    assert _sent(fake_bookstack, "PUT") == [{"books": [5, 1, 6]}]
    assert out["notes"] == [
        "Books 1 were on the shelf already and stay where they are.",
        "Books 3, 8 were not on the shelf.",
    ]
    assert out["verified"] is True


async def test_books_replace_the_list_without_reading_first(
    make_server: MakeServer, fake_bookstack: FakeBookStack
) -> None:
    ShelfStore(fake_bookstack, [5, 1])
    out = await _ok(_server(make_server), kind="shelf", id=7, books=[2, 5, 2], name="Teams")
    assert _sent(fake_bookstack, "PUT") == [{"name": "Teams", "books": [2, 5]}]
    assert _paths(fake_bookstack, "GET") == ["/api/shelves/7"]  # only the read back
    assert [b["id"] for b in out["books"]] == [2, 5]


async def test_books_left_out_by_bookstack_are_noted(
    make_server: MakeServer, fake_bookstack: FakeBookStack
) -> None:
    ShelfStore(fake_bookstack, [5], known={5, 6})
    out = await _ok(_server(make_server), kind="shelf", id=7, add_books=[6, 99])
    assert out["verified"] is False
    [note] = out["notes"]
    assert note.startswith("books: 99 are not on the shelf.")


@pytest.mark.parametrize(
    ("args", "sent"),
    [({"add_books": [6]}, [5, 6]), ({"books": []}, []), ({"books": [6, 5]}, [6, 5])],
)
async def test_books_nobody_sent_are_noted(
    make_server: MakeServer, fake_bookstack: FakeBookStack, args: dict[str, Any], sent: list[int]
) -> None:
    store = ShelfStore(fake_bookstack, [5])

    def put_then_someone_adds_8(request: httpx2.Request) -> dict[str, Any]:
        answer = store.put(request)
        store.books = [*store.books, 8]
        return answer

    fake_bookstack.add("PUT", "/api/shelves/7", put_then_someone_adds_8)
    out = await _ok(_server(make_server), kind="shelf", id=7, **args)
    assert _sent(fake_bookstack, "PUT") == [{"books": sent}]
    assert [b["id"] for b in out["books"]] == [*sent, 8]
    assert out["verified"] is False
    assert out["notes"] == [
        "books: 8 are on the shelf but were not sent; someone else may have added them."
    ]


async def test_books_in_another_order_are_noted(
    make_server: MakeServer, fake_bookstack: FakeBookStack
) -> None:
    store = ShelfStore(fake_bookstack, [5, 6])

    def put_reversed(request: httpx2.Request) -> dict[str, Any]:
        answer = store.put(request)
        store.books.reverse()
        return answer

    fake_bookstack.add("PUT", "/api/shelves/7", put_reversed)
    out = await _ok(_server(make_server), kind="shelf", id=7, books=[5, 6])
    assert (out["verified"], out["notes"]) == (
        False,
        ["books: the shelf's books are in another order than sent."],
    )


async def test_shelf_read_back_failure(
    make_server: MakeServer, fake_bookstack: FakeBookStack
) -> None:
    fake_bookstack.add("PUT", "/api/shelves/7", {"id": 7, "name": "New", "slug": "new"})
    fake_bookstack.add("GET", "/api/shelves/7", MISSING_SHELF, status=404)
    out = await _ok(_server(make_server), kind="shelf", id=7, name="New")
    assert (out["verified"], out["books"], out["name"]) == (None, None, "New")
    [note] = out["notes"]
    assert note.startswith("The shelf was updated, but reading it back to verify failed")
    # Only BookStack's status and message: the client's hint would not fit a token that
    # has just written the shelf.
    assert "(HTTP 404: Shelf not found.)" in note
    assert "Hint" not in note


async def test_shelf_changes_wait_for_each_other(fake_bookstack: FakeBookStack) -> None:
    store = ShelfStore(fake_bookstack, [1])

    async def slow(request: httpx2.Request) -> httpx2.Response:
        await asyncio.sleep(0.05)  # both calls would read the shelf before either writes
        return fake_bookstack.handler(request)

    check = RegistryCheck(slow)
    transport = httpx2.MockTransport(check)
    async with BookStackClient(BASE_URL, "id", "secret", transport=transport) as client:
        settings = make_settings(toolsets=STRUCTURE)
        server = build_server(settings, client, system_info(), tools=[update_item])
        async with Client(server) as mcp:
            outs = await asyncio.gather(
                mcp.call_tool("update_item", {"kind": "shelf", "id": 7, "add_books": [2]}),
                mcp.call_tool("update_item", {"kind": "shelf", "id": 7, "add_books": [3]}),
            )
    assert sorted(store.books) == [1, 2, 3]
    assert [out.structured_content["verified"] for out in outs] == [True, True]
    check.verify()


# -- the scope -------------------------------------------------------------------------

# Book 1 is read, book 2 write, books 3 and 4 are on shelf 7 (write), book 4 is read through
# its own entry, shelf 6 is read, book 9 and shelf 8 are outside.
SCOPE = "book:1=read,book:2=write,shelf:7=write,book:4=read,shelf:6=read"


async def test_scope_books_and_chapters(
    make_server: MakeServer, fake_bookstack: FakeBookStack
) -> None:
    ShelfStore(fake_bookstack, [3, 4])
    fake_bookstack.add("GET", "/api/shelves/6", _shelf([]))
    fake_bookstack.add("GET", "/api/chapters/11", _chapter(id=11, book_id=1))
    fake_bookstack.add("GET", "/api/chapters/21", _chapter(id=21, book_id=2))
    fake_bookstack.add("GET", "/api/chapters/91", _chapter(id=91, book_id=9, name=SECRET))
    fake_bookstack.add("GET", "/api/chapters/99", MISSING_CHAPTER, status=404)
    server = _server(make_server, scope=SCOPE)

    for args, message in (
        ({"kind": "book", "id": 1}, "Book 1 does not allow update on this server"),
        ({"kind": "book", "id": 4}, "Book 4 does not allow update on this server"),
        ({"kind": "book", "id": 9}, "Book 9 is not in this server's grant"),
        ({"kind": "chapter", "id": 11}, "Book 1 does not allow update on this server"),
        (
            {"kind": "chapter", "id": 21, "book_id": 1},
            "Book 1 does not allow create on this server",
        ),
        ({"kind": "chapter", "id": 21, "book_id": 9}, "Book 9 is not in this server's grant"),
        (
            {"kind": "chapter", "id": 11, "book_id": 2},
            "Book 1 does not allow update on this server",
        ),
    ):
        assert (await _error(server, name="x", **args)).startswith(message)
    outside = await _error(server, kind="chapter", id=91, name="x")
    assert outside == await _error(server, kind="chapter", id=99, name="x")
    assert SECRET not in outside
    assert _paths(fake_bookstack, "PUT") == []


async def test_scope_allows_writable_books_and_chapters(
    make_server: MakeServer, fake_bookstack: FakeBookStack
) -> None:
    ShelfStore(fake_bookstack, [3, 4])
    fake_bookstack.add("GET", "/api/shelves/6", _shelf([]))
    fake_bookstack.add("GET", "/api/chapters/21", _chapter(id=21, book_id=2))
    fake_bookstack.add("GET", "/api/books", {"data": [{"id": 3}], "total": 1})
    fake_bookstack.add("PUT", "/api/chapters/21", _chapter(id=21, book_id=3))
    fake_bookstack.add("PUT", "/api/books/3", _book(id=3, name="On the shelf"))
    server = _server(make_server, scope=SCOPE)
    assert (await _ok(server, kind="book", id=3, name="On the shelf"))["verified"] is True
    assert (await _ok(server, kind="chapter", id=21, book_id=3))["book_id"] == 3
    assert _paths(fake_bookstack, "PUT") == ["/api/books/3", "/api/chapters/21"]


async def test_scope_shelf_needs_its_own_write_entry(
    make_server: MakeServer, fake_bookstack: FakeBookStack
) -> None:
    server = _server(make_server, scope=SCOPE)
    read_only = await _error(server, kind="shelf", id=6, name="x")
    outside = await _error(server, kind="shelf", id=8, name="x")
    assert read_only.startswith("Shelf 6 does not allow update on this server")
    assert outside.startswith("Shelf 8 is not in this server's grant")
    assert "Nothing was written" in read_only and "Nothing was written" in outside
    assert fake_bookstack.requests == []


@pytest.mark.parametrize(
    ("args", "message"),
    [
        ({"add_books": [9]}, "Book 9 is not in this server's grant"),
        ({"add_books": [1]}, "Book 1 does not allow update on this server"),
        ({"remove_books": [4]}, "Book 4 does not allow update on this server"),
        ({"books": [3, 1]}, "Book 1 does not allow update on this server"),
        ({"books": [3]}, "Book 4 does not allow update on this server"),
        ({"books": []}, "Book 4 does not allow update on this server"),
    ],
)
async def test_scope_books_joining_or_leaving_a_shelf_need_write(
    make_server: MakeServer, fake_bookstack: FakeBookStack, args: dict[str, Any], message: str
) -> None:
    ShelfStore(fake_bookstack, [3, 4])
    fake_bookstack.add("GET", "/api/shelves/6", _shelf([]))
    server = _server(make_server, scope=SCOPE)
    assert (await _error(server, kind="shelf", id=7, **args)).startswith(message)
    assert _paths(fake_bookstack, "PUT") == []


async def test_scope_book_taken_off_its_shelf_cannot_come_back(
    make_server: MakeServer, fake_bookstack: FakeBookStack
) -> None:
    store = ShelfStore(fake_bookstack, [3, 5])
    fake_bookstack.add("PUT", "/api/books/5", _book(id=5, name="x"))
    server = _server(make_server, scope="shelf:7=write")
    assert (await _ok(server, kind="book", id=5, name="x"))["verified"] is True

    store.books = [3]  # someone takes book 5 off shelf 7 while the scope's list is cached
    message = await _error(server, kind="shelf", id=7, add_books=[5])
    assert message.startswith("Book 5 is not in this server's grant")
    assert _paths(fake_bookstack, "PUT") == ["/api/books/5"]
    assert store.books == [3]


async def test_scope_book_taken_off_another_shelf_cannot_join(
    make_server: MakeServer, fake_bookstack: FakeBookStack
) -> None:
    store = ShelfStore(fake_bookstack, [3])
    shelf6 = [5]
    fake_bookstack.add("GET", "/api/shelves/6", lambda _r: _shelf(shelf6, id=6))
    fake_bookstack.add("PUT", "/api/books/5", _book(id=5, name="x"))
    server = _server(make_server, scope="shelf:7=write,shelf:6=write")
    assert (await _ok(server, kind="book", id=5, name="x"))["verified"] is True

    shelf6.clear()  # someone takes book 5 off shelf 6
    message = await _error(server, kind="shelf", id=7, add_books=[5])
    assert message.startswith("Book 5 is not in this server's grant")
    assert store.books == [3]


async def test_scope_shelf_change_refreshes_the_scope(
    make_server: MakeServer, fake_bookstack: FakeBookStack
) -> None:
    store = ShelfStore(fake_bookstack, [3, 4])
    fake_bookstack.add("GET", "/api/shelves/6", _shelf([]))
    fake_bookstack.add("PUT", "/api/books/3", _book(id=3))
    fake_bookstack.add("PUT", "/api/books/2", _book(id=2))
    server = _server(make_server, scope=SCOPE)

    # Books already on the shelf may be reordered; book 2 (write) may join; book 3 may leave.
    out = await _ok(server, kind="shelf", id=7, books=[4, 2])
    assert store.books == [4, 2]
    assert [b["id"] for b in out["books"]] == [4, 2]
    # Book 3 left the shelf: it is outside the scope at once, not after the next refresh.
    gone = await _error(server, kind="book", id=3, name="x")
    assert gone.startswith("Book 3 is not in this server's grant")
    assert (await _ok(server, kind="book", id=2, name="x"))["id"] == 2
    assert _paths(fake_bookstack, "PUT") == ["/api/shelves/7", "/api/books/2"]


# Shelf 7 is write and holds books 3 and 4; book 4's own entry hides it, and book 5's too,
# which is on no shelf.
HIDING = "shelf:7=rcu,book:4=,book:5=,book:2=rcu"


@pytest.mark.parametrize(
    ("args", "books"),
    [
        ({"name": "Teams"}, [3, 4]),
        ({"add_books": [2]}, [3, 4, 2]),
        ({"remove_books": [3]}, [4]),
        # A hidden book stays, as one the API user cannot see does.
        ({"books": [2, 3]}, [2, 3, 4]),
        ({"books": []}, [4]),
    ],
)
async def test_shelf_update_does_not_show_a_book_the_grant_hides(
    make_server: MakeServer, fake_bookstack: FakeBookStack, args: dict[str, Any], books: list[int]
) -> None:
    store = ShelfStore(fake_bookstack, [3, 4])
    out = await _ok(_server(make_server, grant=HIDING), kind="shelf", id=7, **args)
    assert store.books == books
    assert [b["id"] for b in out["books"]] == [b for b in books if b != 4]
    assert (out["verified"], out["notes"]) == (True, [])


@pytest.mark.parametrize("argument", ["add_books", "remove_books", "books"])
async def test_shelf_update_does_not_tell_whether_a_hidden_book_is_on_the_shelf(
    make_server: MakeServer, fake_bookstack: FakeBookStack, argument: str
) -> None:
    ShelfStore(fake_bookstack, [3, 4])
    server = _server(make_server, grant=HIDING)
    on_it, not_on_it = [
        await _error(server, kind="shelf", id=7, **{argument: [book]}) for book in (4, 5)
    ]
    assert on_it.startswith("Book 4 is not in this server's grant")
    assert on_it.replace("4", "5") == not_on_it
    assert _paths(fake_bookstack, "PUT") == []


@pytest.mark.parametrize("late", [4, 5])
async def test_shelf_update_does_not_name_a_hidden_book_that_came_or_went_meanwhile(
    make_server: MakeServer, fake_bookstack: FakeBookStack, late: int
) -> None:
    store = ShelfStore(fake_bookstack, [3, 4])

    def put(request: httpx2.Request) -> dict[str, Any]:
        answer = store.put(request)
        store.books = [2, 3, 4, 5] if late == 5 else [2, 3]
        return answer

    fake_bookstack.add("PUT", "/api/shelves/7", put)
    server = _server(make_server, grant="shelf:7=u,book:4=,book:5=,book:3=u,book:2=u")
    out = await _ok(server, kind="shelf", id=7, books=[2, 3])
    assert [b["id"] for b in out["books"]] == [2, 3]
    assert out["verified"] is False
    assert out["notes"] == [
        "books: the shelf's books differ from the ones sent; someone else may have changed them."
    ]


async def test_scope_shelf_read_back_failure_drops_its_books(
    make_server: MakeServer, fake_bookstack: FakeBookStack
) -> None:
    ShelfStore(fake_bookstack, [3])
    fake_bookstack.add("GET", "/api/shelves/6", _shelf([]))
    fake_bookstack.add("PUT", "/api/books/3", _book(id=3, name="x"))
    server = _server(make_server, scope=SCOPE)
    assert (await _ok(server, kind="book", id=3, name="x"))["verified"] is True

    fake_bookstack.add("GET", "/api/shelves/7", MISSING_SHELF, status=404)
    out = await _ok(server, kind="shelf", id=7, name="Again")
    assert out["verified"] is None
    # Until the shelves are read again, shelf 7 covers no books.
    assert (await _error(server, kind="book", id=3, name="x")).startswith(
        "Book 3 is not in this server's grant"
    )


async def test_stored_tags_are_reported_as_stored(
    make_server: MakeServer, fake_bookstack: FakeBookStack
) -> None:
    # The input limits on tags apply to what is sent, not to what is read back.
    stored = [{"name": "team", "value": "v" * 250}]
    fake_bookstack.add("PUT", "/api/books/2", _book(tags=stored))
    out = await _ok(
        _server(make_server), kind="book", id=2, tags=[{"name": "team", "value": "ops"}]
    )
    assert out["tags"] == stored
    assert out["verified"] is False


# -- no change may widen what the scope allows on a book -------------------------------

# Shelf 7 is delete and holds book 3, shelf 6 is write and holds book 5, shelf 5 is delete and
# holds book 9; book 2 is write and book 8 delete through their own entries.
WIDEN_SCOPE = "shelf:7=delete,shelf:6=write,shelf:5=delete,book:2=write,book:8=delete"


def _widen_library(fake: FakeBookStack) -> ShelfStore:
    fake.add("GET", "/api/shelves/6", _shelf([5], id=6))
    fake.add("GET", "/api/shelves/5", _shelf([9], id=5))
    return ShelfStore(fake, [3])


@pytest.mark.parametrize("args", [{"add_books": [5]}, {"books": [3, 5]}, {"books": [5, 2]}])
async def test_scope_a_book_cannot_join_a_shelf_that_would_widen_its_mode(
    make_server: MakeServer, fake_bookstack: FakeBookStack, args: dict[str, Any]
) -> None:
    store = _widen_library(fake_bookstack)
    server = _server(make_server, scope=WIDEN_SCOPE)
    message = await _error(server, kind="shelf", id=7, **args)
    assert message.startswith(
        "Book 5 cannot join shelf 7: on it, the grant would allow rcud in the book, "
        "where it allows only rcu now. Nothing was written"
    )
    assert _paths(fake_bookstack, "PUT") == []
    assert store.books == [3]


async def test_scope_books_join_a_shelf_when_their_mode_stays(
    make_server: MakeServer, fake_bookstack: FakeBookStack
) -> None:
    store = _widen_library(fake_bookstack)
    server = _server(make_server, scope=WIDEN_SCOPE)
    # Book 2's own entry decides its mode; books 8 and 9 may be deleted in already.
    await _ok(server, kind="shelf", id=7, add_books=[2, 8, 9])
    assert store.books == [3, 2, 8, 9]
    # Leaving a shelf needs write only.
    await _ok(server, kind="shelf", id=7, remove_books=[3, 9])
    assert store.books == [2, 8]


# Book 2 is write, books 3 and 4 delete (book entries), book 5 is delete through shelf 7.
MOVE_SCOPE = "book:2=write,book:3=delete,book:4=delete,shelf:7=delete"


@pytest.mark.parametrize(("source", "target"), [(2, 3), (2, 5)])
async def test_scope_a_chapter_cannot_move_into_a_book_where_it_could_be_deleted(
    make_server: MakeServer, fake_bookstack: FakeBookStack, source: int, target: int
) -> None:
    ShelfStore(fake_bookstack, [5])
    fake_bookstack.add("GET", "/api/chapters/21", _chapter(id=21, book_id=source))
    fake_bookstack.add("GET", "/api/books", {"data": [{"id": target}], "total": 1})
    server = _server(make_server, scope=MOVE_SCOPE)
    message = await _error(server, kind="chapter", id=21, book_id=target)
    assert message.startswith(
        f"Chapter 21 cannot move from book {source} to book {target}: the grant allows d "
        f"more in book {target} than in book {source}. Nothing was written"
    )
    assert _paths(fake_bookstack, "PUT") == []


@pytest.mark.parametrize(("source", "target"), [(3, 4), (3, 5), (3, 2)])
async def test_scope_a_chapter_moves_when_it_could_be_deleted_already_or_no_longer(
    make_server: MakeServer, fake_bookstack: FakeBookStack, source: int, target: int
) -> None:
    ShelfStore(fake_bookstack, [5])
    fake_bookstack.add("GET", "/api/chapters/31", _chapter(id=31, book_id=source))
    fake_bookstack.add("GET", "/api/books", {"data": [{"id": target}], "total": 1})
    fake_bookstack.add("PUT", "/api/chapters/31", _chapter(id=31, book_id=target))
    server = _server(make_server, scope=MOVE_SCOPE)
    assert (await _ok(server, kind="chapter", id=31, book_id=target))["book_id"] == target
    assert _paths(fake_bookstack, "PUT") == ["/api/chapters/31"]


async def test_chapter_url_leaves_the_slug_of_a_book_the_grant_hides_out(
    make_server: MakeServer, fake_bookstack: FakeBookStack
) -> None:
    fake_bookstack.add("GET", "/api/chapters/8", _chapter(book_slug="hidden-book"))
    fake_bookstack.add("PUT", "/api/chapters/8", _chapter(book_slug="hidden-book", name="New"))
    server = make_server(tools=[update_item], toolsets=STRUCTURE, grant="chapter:8=ru")
    out = await _ok(server, kind="chapter", id=8, name="New")
    assert out["url"] == ""
    assert "hidden-book" not in json.dumps(out)


# -- a chapter move takes its pages along -----------------------------------------------


def _chapter_with_pages(fake: FakeBookStack) -> None:
    """Chapter 8 in book 1 with pages 41 and 42, movable to book 2."""
    pages = [{"id": 41, "name": "Loose"}, {"id": 42, "name": "Kept"}]
    fake.add("GET", "/api/chapters/8", _chapter(book_id=1, pages=pages))
    fake.add("GET", "/api/books", {"data": [{"id": 2}], "total": 1})
    fake.add("PUT", "/api/chapters/8", _chapter(book_id=2, pages=pages))


async def test_chapter_move_refused_when_a_page_inside_lacks_update(
    make_server: MakeServer, fake_bookstack: FakeBookStack
) -> None:
    _chapter_with_pages(fake_bookstack)
    server = _server(make_server, grant="book:1=rcu,book:2=rcu,page:42=r")
    message = await _error(server, kind="chapter", id=8, book_id=2)
    assert message.startswith(
        "Chapter 8 cannot be moved: page 42 inside it has a grant entry without u (page:42=r)."
    )
    assert "Nothing was written" in message
    assert "page:42=ru in BOOKSTACK_MCP_GRANT" in message
    assert _paths(fake_bookstack, "PUT") == []


async def test_chapter_move_refused_when_a_page_inside_is_hidden(
    make_server: MakeServer, fake_bookstack: FakeBookStack
) -> None:
    _chapter_with_pages(fake_bookstack)
    server = _server(make_server, grant="book:1=rcu,book:2=rcu,page:42=")
    message = await _error(server, kind="chapter", id=8, book_id=2)
    assert message.startswith("Chapter 8 cannot be moved: it holds an item the grant hides")
    assert "42" not in message and "Kept" not in message
    assert _paths(fake_bookstack, "PUT") == []


async def test_chapter_move_allowed_when_pages_inside_allow_update(
    make_server: MakeServer, fake_bookstack: FakeBookStack
) -> None:
    _chapter_with_pages(fake_bookstack)
    server = _server(make_server, grant="book:1=rcu,book:2=rcu,page:42=ru")
    assert (await _ok(server, kind="chapter", id=8, book_id=2))["book_id"] == 2
    assert _paths(fake_bookstack, "PUT") == ["/api/chapters/8"]


async def test_chapter_move_without_item_entries_reads_nothing_more(
    make_server: MakeServer, fake_bookstack: FakeBookStack
) -> None:
    _chapter_with_pages(fake_bookstack)
    server = _server(make_server, grant="book:1=rcu,book:2=rcu")
    assert (await _ok(server, kind="chapter", id=8, book_id=2))["book_id"] == 2
    assert _paths(fake_bookstack, "GET") == ["/api/chapters/8", "/api/books"]
