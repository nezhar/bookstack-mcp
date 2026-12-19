"""BOOKSTACK_MCP_SCOPE through MCP: hidden tools, error shapes and how tools filter and page.

BookStack is faked here. These tests prove the server's own behaviour (which tools are listed,
what errors say, which canned items come back); what BookStack returns is proven in
tests/integration/test_scope.py.
"""

from __future__ import annotations

from typing import Any

import httpx2
import pytest
from fastmcp import Client

from bookstack_mcp.tools import discover_tools
from bookstack_mcp.tools.append_to_page import append_to_page
from bookstack_mcp.tools.browse import browse
from bookstack_mcp.tools.create_page import create_page
from bookstack_mcp.tools.edit_page import edit_page
from bookstack_mcp.tools.read_page import read_page
from bookstack_mcp.tools.recent_changes import recent_changes
from bookstack_mcp.tools.search import search
from bookstack_mcp.tools.update_page import update_page

from .conftest import FakeBookStack, MakeServer

WRITE_TOOLS = {"append_to_page", "create_page", "edit_page", "update_page"}
READ_TOOLS = {"browse", "read_page", "recent_changes", "search"}

# Book 1 is read, book 2 is write (both through book entries), book 3 is on shelf 7
# (read), book 9 is outside the scope.
SCOPE = "book:1=read,book:2=write,shelf:7=read"
MISSING_PAGE = {"error": {"code": 404, "message": "Page not found."}}
MISSING_CHAPTER = {"error": {"code": 404, "message": "The requested resource could not be found."}}
MISSING_BOOK = {"error": {"code": 404, "message": "The requested resource could not be found."}}
MISSING_SHELF = {"error": {"code": 404, "message": "Shelf not found."}}
SECRET = "Quarterly salaries"  # noqa: S105 - page text that must not leak


def page(page_id: int, book_id: int, **fields: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "id": page_id,
        "name": f"{SECRET} {page_id}",
        "book_id": book_id,
        "chapter_id": 0,
        "editor": "markdown",
        "markdown": f"{SECRET}: the content of page {page_id}.",
        "raw_html": "",
        "html": "",
        "updated_at": "2026-10-01T10:00:00.000000Z",
        "revision_count": 1,
        "tags": [],
    }
    body.update(fields)
    return body


@pytest.fixture
def library(fake_bookstack: FakeBookStack) -> FakeBookStack:
    """Shelf 7 holds book 3; pages 10, 20, 30 and 90 live in books 1, 2, 3 and 9."""
    fake_bookstack.add("GET", "/api/shelves/7", {"id": 7, "books": [{"id": 3, "name": "C"}]})
    for page_id, book_id in ((10, 1), (20, 2), (30, 3), (90, 9)):
        fake_bookstack.add("GET", f"/api/pages/{page_id}", page(page_id, book_id))
    fake_bookstack.add("GET", "/api/pages/99", MISSING_PAGE, status=404)
    fake_bookstack.add("GET", "/api/chapters/11", {"id": 11, "book_id": 1, "name": "Ch"})
    fake_bookstack.add("GET", "/api/chapters/91", {"id": 91, "book_id": 9, "name": SECRET})
    fake_bookstack.add("GET", "/api/chapters/99", MISSING_CHAPTER, status=404)
    fake_bookstack.add("GET", "/api/books/99", MISSING_BOOK, status=404)
    fake_bookstack.add("GET", "/api/shelves/99", MISSING_SHELF, status=404)
    return fake_bookstack


async def tool_names(server: Any) -> set[str]:
    async with Client(server) as mcp:
        return {t.name for t in await mcp.list_tools()}


async def error(server: Any, tool: str, **args: Any) -> str:
    async with Client(server) as mcp:
        result = await mcp.call_tool(tool, args, raise_on_error=False)
    assert result.is_error
    return str(result.content[0].text)  # type: ignore[union-attr]


async def call(server: Any, tool: str, **args: Any) -> dict[str, Any]:
    async with Client(server) as mcp:
        result = await mcp.call_tool(tool, args)
    assert result.structured_content is not None
    return result.structured_content


def sent(fake: FakeBookStack, method: str) -> list[str]:
    return [r.url.path for r in fake.requests if r.method == method]


# -- hidden tools ----------------------------------------------------------------------


async def test_without_scope_every_tool_is_listed(make_server: MakeServer) -> None:
    names = await tool_names(make_server(tools=discover_tools()))
    assert WRITE_TOOLS | READ_TOOLS | {"list_tags"} <= names


async def test_write_tools_hidden_when_every_entry_is_read(make_server: MakeServer) -> None:
    names = await tool_names(make_server(tools=discover_tools(), scope="shelf:7=read,book:1=read"))
    assert names >= READ_TOOLS
    assert not names & WRITE_TOOLS


async def test_write_tools_listed_when_an_entry_allows_writing(make_server: MakeServer) -> None:
    names = await tool_names(make_server(tools=discover_tools(), scope="shelf:7=read,book:1=write"))
    assert names >= WRITE_TOOLS | READ_TOOLS


async def test_read_only_hides_write_tools_despite_write_entries(make_server: MakeServer) -> None:
    server = make_server(tools=discover_tools(), scope="book:1=write", read_only=True)
    assert not await tool_names(server) & WRITE_TOOLS


async def test_list_tags_hidden_while_a_scope_is_set(make_server: MakeServer) -> None:
    for scope in ("book:1=write", "shelf:7=read"):
        assert "list_tags" not in await tool_names(make_server(tools=discover_tools(), scope=scope))


async def test_hidden_tools_cannot_be_called(make_server: MakeServer) -> None:
    server = make_server(tools=discover_tools(), scope="book:1=read")
    for name in ("list_tags", "edit_page"):
        async with Client(server) as mcp:
            result = await mcp.call_tool(name, {}, raise_on_error=False)
        assert result.is_error


# -- reads: items outside the scope look missing ---------------------------------------


async def test_read_page_outside_fails_like_a_missing_page(
    make_server: MakeServer, library: FakeBookStack
) -> None:
    server = make_server(tools=[read_page], scope=SCOPE)
    outside = await error(server, "read_page", page_id=90)
    missing = await error(server, "read_page", page_id=99)
    assert outside == missing
    assert outside.startswith("BookStack error (HTTP 404): Page not found.")
    assert SECRET not in outside
    assert [p for p in sent(library, "GET") if p.startswith("/api/pages")] == [
        "/api/pages/90",
        "/api/pages/99",
    ]


async def test_read_page_inside(make_server: MakeServer, library: FakeBookStack) -> None:
    server = make_server(tools=[read_page], scope=SCOPE)
    assert (await call(server, "read_page", page_id=10))["book_id"] == 1
    assert (await call(server, "read_page", page_id=30))["book_id"] == 3


async def test_browse_outside_fails_like_missing_items(
    make_server: MakeServer, library: FakeBookStack
) -> None:
    library.add("GET", "/api/books/9", {"id": 9, "name": SECRET, "contents": []})
    library.add("GET", "/api/shelves/8", {"id": 8, "name": SECRET, "books": []})
    server = make_server(tools=[browse], scope=SCOPE)
    for kind, outside, missing in (
        ("book_id", 9, 99),
        ("shelf_id", 8, 99),
        ("chapter_id", 91, 99),
    ):
        outside_error = await error(server, "browse", **{kind: outside})
        assert outside_error == await error(server, "browse", **{kind: missing})
        assert SECRET not in outside_error
    # Out-of-scope books and shelves are refused before any request; chapters are looked up.
    assert "/api/books/9" not in sent(library, "GET")
    assert "/api/shelves/8" not in sent(library, "GET")


async def test_browse_shelf_lists_only_books_in_scope(
    make_server: MakeServer, fake_bookstack: FakeBookStack
) -> None:
    fake_bookstack.add("GET", "/api/shelves/8", {"id": 8, "name": "S", "books": [{"id": 3}]})
    server = make_server(tools=[browse], scope="shelf:8=read")
    assert [b["id"] for b in (await call(server, "browse", shelf_id=8))["books"]["items"]] == [3]
    # Book 5 joins the shelf after the scope read it: it waits for the next refresh.
    fake_bookstack.add(
        "GET", "/api/shelves/8", {"id": 8, "name": "S", "books": [{"id": 3}, {"id": 5}]}
    )
    shelf = await call(server, "browse", shelf_id=8)
    assert [b["id"] for b in shelf["books"]["items"]] == [3]


async def test_browse_library_lists_only_the_scope(
    make_server: MakeServer, library: FakeBookStack
) -> None:
    shelves = [{"id": i, "name": f"S{i}"} for i in (6, 7, 8)]
    books = [{"id": i, "name": f"B{i}"} for i in (1, 2, 3, 4, 9)]
    library.add("GET", "/api/shelves", {"data": shelves, "total": 3})
    library.add("GET", "/api/books", {"data": books, "total": 5})
    server = make_server(tools=[browse], scope=SCOPE)

    first = await call(server, "browse", count=2)
    second = await call(server, "browse", count=2, offset=2)

    assert [s["id"] for s in first["shelves"]["items"]] == [7]
    assert first["shelves"]["total"] == 1
    assert [b["id"] for b in first["books"]["items"]] == [1, 2]
    assert [b["id"] for b in second["books"]["items"]] == [3]
    assert first["books"]["total"] == second["books"]["total"] == 3
    assert "offset=2" in first["next"]
    [listing] = [r for r in library.requests if r.url.path == "/api/books"][:1]
    assert dict(listing.url.params) == {"count": "500", "offset": "0", "sort": "name"}


async def test_recent_changes_keeps_only_pages_in_scope(
    make_server: MakeServer, library: FakeBookStack
) -> None:
    rows = [
        {"id": i, "name": f"P{i}", "book_id": b, "updated_at": "2026-10-01 10:00:00"}
        for i, b in ((1, 9), (2, 1), (3, 9), (4, 2), (5, 3), (6, 9))
    ]
    library.add("GET", "/api/pages", {"data": rows, "total": 6})
    server = make_server(tools=[recent_changes], scope=SCOPE)

    first = await call(server, "recent_changes", count=2)
    second = await call(server, "recent_changes", count=2, offset=2)

    assert [p["page_id"] for p in first["pages"]] == [2, 4]
    assert [p["page_id"] for p in second["pages"]] == [5]
    assert first["total"] == second["total"] == 3


def long_list(in_scope_from: int, total: int = 6000) -> Any:
    """A list of `total` rows, 500 per request, in book 9 up to row `in_scope_from`, then
    book 1."""

    def answer(request: httpx2.Request) -> dict[str, Any]:
        offset, count = int(request.url.params["offset"]), int(request.url.params["count"])
        found = [
            {
                "id": n + 1,
                "name": f"R{n}",
                "book_id": 1 if n >= in_scope_from else 9,
                "updated_at": "2026-10-01 10:00:00",
            }
            for n in range(offset, min(offset + count, total))
        ]
        return {"data": found, "total": total}

    return answer


async def test_browse_says_when_the_list_was_too_long_to_check(
    make_server: MakeServer, library: FakeBookStack
) -> None:
    library.add("GET", "/api/shelves", {"data": [], "total": 0})
    library.add("GET", "/api/books", long_list(0))
    # Book 5600 is in the scope, but past the 5000 books read.
    server = make_server(tools=[browse], scope="book:5600=read")

    out = await call(server, "browse")

    assert (out["books"]["items"], out["books"]["total"]) == ([], 0)
    assert out["notes"] == [
        "BookStack lists more than 5000 books; only the first 5000 by name were checked "
        "against BOOKSTACK_MCP_SCOPE, so books in the scope after those are not listed, and "
        "the total counts only those found. Narrow the list with name_contains."
    ]


async def test_browse_has_no_note_when_the_list_was_read_to_its_end(
    make_server: MakeServer, library: FakeBookStack
) -> None:
    library.add("GET", "/api/shelves", {"data": [], "total": 0})
    library.add("GET", "/api/books", {"data": [{"id": 1, "name": "B1"}], "total": 1})
    server = make_server(tools=[browse], scope=SCOPE)
    assert (await call(server, "browse"))["notes"] == []


async def test_recent_changes_says_when_there_were_too_many_to_check(
    make_server: MakeServer, library: FakeBookStack
) -> None:
    library.add("GET", "/api/pages", long_list(5500))
    server = make_server(tools=[recent_changes], scope=SCOPE)

    out = await call(server, "recent_changes")

    assert (out["pages"], out["total"]) == ([], 0)
    assert out["notes"] == [
        "More than 5000 pages changed since then; only the 5000 newest were checked against "
        "BOOKSTACK_MCP_SCOPE, so older changes in the scope are not listed, and the total "
        "counts only those found. Use a later since, or book_id for one book in the scope."
    ]


@pytest.mark.parametrize(
    ("tool", "path", "scope", "args"),
    [
        (browse, "/api/books", "book:9999=read", {}),
        (recent_changes, "/api/pages", SCOPE, {"since": "2026-10-01"}),
    ],
)
async def test_long_lists_tell_nothing_about_rows_outside_the_scope(
    make_server: MakeServer,
    library: FakeBookStack,
    tool: Any,
    path: str,
    scope: str,
    args: dict[str, Any],
) -> None:
    # The same call before and after 1000 more rows appear outside the scope answers alike.
    library.add("GET", "/api/shelves", {"data": [], "total": 0})
    server = make_server(tools=[tool], scope=scope)
    answers = []
    for rows in (6000, 7000):
        library.add("GET", path, long_list(in_scope_from=10_000, total=rows))
        answers.append(await call(server, tool.name, **args))
    assert answers[0] == answers[1]
    assert answers[0]["notes"]


async def test_recent_changes_in_a_book_outside_is_empty(
    make_server: MakeServer, library: FakeBookStack
) -> None:
    server = make_server(tools=[recent_changes], scope=SCOPE)
    out = await call(server, "recent_changes", book_id=9)
    assert (out["pages"], out["total"]) == ([], 0)
    assert "/api/pages" not in sent(library, "GET")


async def test_recent_changes_in_a_book_inside_asks_bookstack(
    make_server: MakeServer, library: FakeBookStack
) -> None:
    row = {"id": 4, "name": "P4", "book_id": 2, "updated_at": "2026-10-01 10:00:00"}
    library.add("GET", "/api/pages", {"data": [row], "total": 1})
    server = make_server(tools=[recent_changes], scope=SCOPE)
    out = await call(server, "recent_changes", book_id=2, count=5)
    assert [p["page_id"] for p in out["pages"]] == [4]
    [request] = [r for r in library.requests if r.url.path == "/api/pages"]
    assert request.url.params["filter[book_id]"] == "2"
    assert request.url.params["count"] == "5"


# -- search ----------------------------------------------------------------------------


def hits(raw_page: int) -> list[dict[str, Any]]:
    """Five pages of results, 100 each: one in book 1 at the end of every page."""
    found = []
    for n in range(100):
        item_id = raw_page * 1000 + n
        book_id = 1 if n == 99 else 9
        found.append({"type": "page", "id": item_id, "name": SECRET, "book_id": book_id})
    return found


def search_answer(request: httpx2.Request) -> dict[str, Any]:
    raw_page = int(request.url.params["page"])
    return {"data": hits(raw_page) if raw_page <= 5 else [], "total": 600}


async def test_search_pages_through_bookstack_to_fill_the_count(
    make_server: MakeServer, library: FakeBookStack
) -> None:
    library.add("GET", "/api/search", search_answer)
    server = make_server(tools=[search], scope=SCOPE)

    out = await call(server, "search", query="salaries", count=2)

    assert [r["id"] for r in out["results"]] == [1099, 2099]
    assert (out["count"], out["has_more"], out["total"]) == (2, True, 3)
    pages = [r.url.params["page"] for r in library.requests if r.url.path == "/api/search"]
    assert pages == ["1", "2", "3"]
    assert all(
        r.url.params["count"] == "100" for r in library.requests if r.url.path == "/api/search"
    )


async def test_search_stops_after_the_request_limit(
    make_server: MakeServer, library: FakeBookStack
) -> None:
    library.add("GET", "/api/search", search_answer)
    server = make_server(tools=[search], scope=SCOPE)

    out = await call(server, "search", query="salaries", count=20)

    assert [r["id"] for r in out["results"]] == [1099, 2099, 3099, 4099, 5099]
    assert (out["has_more"], out["total"]) == (False, 5)
    assert len([r for r in library.requests if r.url.path == "/api/search"]) == 5
    # BookStack has results past the 500 read: the answer says they were not checked.
    assert out["notes"] == [
        "BookStack has more than 500 results; only the first 500 were checked against "
        "BOOKSTACK_MCP_SCOPE, so results in the scope after those are not shown. Narrow the "
        "search: add words or a filter such as {type:page} or [tag], or search one book in "
        "the scope with book_id."
    ]


def instance(hidden: int) -> Any:
    """2000 pages in book 9, outside the scope, then 2 in book 1. `hidden` of the outside
    pages contain "Q3 layoffs", so a query excluding that phrase leaves them out."""
    pages = [{"type": "page", "id": n, "name": SECRET, "book_id": 9} for n in range(2000)]
    pages += [{"type": "page", "id": 5000 + n, "name": "In", "book_id": 1} for n in range(2)]

    def answer(request: httpx2.Request) -> dict[str, Any]:
        query = request.url.params["query"]
        page_no, count = int(request.url.params["page"]), int(request.url.params["count"])
        found = [p for p in pages if '-"Q3 layoffs"' not in query or p["id"] >= hidden]
        first = (page_no - 1) * count
        return {"data": found[first : first + count], "total": len(found)}

    return answer


@pytest.mark.parametrize("args", [{}, {"page": 50, "count": 100}])
async def test_search_tells_nothing_about_results_outside_the_scope(
    make_server: MakeServer, library: FakeBookStack, args: dict[str, Any]
) -> None:
    # Two queries that differ only in pages outside the scope answer alike, notes included.
    library.add("GET", "/api/search", instance(hidden=3))
    server = make_server(tools=[search], scope=SCOPE)

    every = await call(server, "search", query="{type:page}", **args)
    fewer = await call(server, "search", query='{type:page} -"Q3 layoffs"', **args)

    assert every == fewer
    assert every["notes"] and every["results"] == []


@pytest.mark.parametrize(("version", "book_hint"), [("v26.09.2", True), ("v26.05.5", False)])
async def test_search_note_suggests_book_id_only_where_it_works(
    make_server: MakeServer, library: FakeBookStack, version: str, book_hint: bool
) -> None:
    library.add("GET", "/api/search", search_answer)
    server = make_server(tools=[search], scope=SCOPE, version=version)
    [note] = (await call(server, "search", query="salaries"))["notes"]
    assert ("book_id" in note) is book_hint


async def test_search_reading_to_the_end_has_no_note(
    make_server: MakeServer, library: FakeBookStack
) -> None:
    library.add("GET", "/api/search", search_answer)
    server = make_server(tools=[search], scope=SCOPE)
    out = await call(server, "search", query="salaries", count=2)
    assert (out["has_more"], out["notes"]) == (True, [])


def book_hits(request: httpx2.Request) -> dict[str, Any]:
    """1000 results in book 1, paged as BookStack pages them."""
    page_no, count = int(request.url.params["page"]), int(request.url.params["count"])
    first = (page_no - 1) * count
    found = [
        {"type": "page", "id": n, "name": f"P{n}", "book_id": 1}
        for n in range(first, min(first + count, 1000))
    ]
    return {"data": found, "total": 1000}


async def test_search_in_a_book_inside_uses_bookstack_paging(
    make_server: MakeServer, library: FakeBookStack
) -> None:
    library.add("GET", "/api/search/book/1", book_hits)
    server = make_server(tools=[search], scope=SCOPE)

    out = await call(server, "search", query="x", book_id=1, page=30, count=20)

    assert [r["id"] for r in out["results"]] == list(range(580, 600))
    assert (out["count"], out["total"], out["has_more"], out["notes"]) == (20, 1000, True, [])
    [request] = [r for r in library.requests if r.url.path.startswith("/api/search")]
    assert dict(request.url.params) == {"query": "x", "page": "30", "count": "20"}


async def test_search_in_a_chapter_inside_uses_bookstack_paging(
    make_server: MakeServer, library: FakeBookStack
) -> None:
    library.add("GET", "/api/search/chapter/11", book_hits)
    server = make_server(tools=[search], scope=SCOPE)

    out = await call(server, "search", query="x", chapter_id=11, page=50, count=20)

    assert [r["id"] for r in out["results"]] == list(range(980, 1000))
    assert (out["count"], out["total"], out["has_more"]) == (20, 1000, False)
    [request] = [r for r in library.requests if r.url.path.startswith("/api/search")]
    assert dict(request.url.params) == {"query": "x", "page": "50", "count": "20"}


async def test_search_in_a_book_or_chapter_outside_fails_like_a_missing_one(
    make_server: MakeServer, library: FakeBookStack
) -> None:
    # Without a scope, BookStack finds nothing in a missing book or chapter and the tool
    # then reads it, which fails. Outside the scope the answer is the same.
    library.add("GET", "/api/search/book/99", {"data": [], "total": 0})
    library.add("GET", "/api/search/chapter/99", {"data": [], "total": 0})
    plain = make_server(tools=[search])
    missing = {
        kind: await error(plain, "search", query="x", **{kind: 99})
        for kind in ("book_id", "chapter_id")
    }
    library.requests.clear()

    server = make_server(tools=[search], scope=SCOPE)
    for kind, outside in (("book_id", 9), ("chapter_id", 91), ("chapter_id", 99)):
        assert await error(server, "search", query="x", **{kind: outside}) == missing[kind]
    assert missing["book_id"] == missing["chapter_id"]
    assert missing["book_id"].startswith("BookStack error (HTTP 404): ")
    assert not [r for r in library.requests if r.url.path.startswith("/api/search")]
    assert "/api/books/9" not in sent(library, "GET")


async def test_search_in_a_missing_book_inside_fails(
    make_server: MakeServer, library: FakeBookStack
) -> None:
    library.add("GET", "/api/search/book/1", {"data": [], "total": 0})
    library.add("GET", "/api/books/1", MISSING_BOOK, status=404)
    message = await error(make_server(tools=[search], scope=SCOPE), "search", query="x", book_id=1)
    assert message.startswith("BookStack error (HTTP 404): The requested resource could not")


async def test_search_second_page_of_the_scope(
    make_server: MakeServer, library: FakeBookStack
) -> None:
    library.add("GET", "/api/search", search_answer)
    server = make_server(tools=[search], scope=SCOPE)
    out = await call(server, "search", query="salaries", count=2, page=2)
    assert [r["id"] for r in out["results"]] == [3099, 4099]
    assert out["page"] == 2


async def test_search_judges_each_kind_of_hit(
    make_server: MakeServer, library: FakeBookStack
) -> None:
    found = [
        {"type": "bookshelf", "id": 7, "name": "In"},
        {"type": "bookshelf", "id": 8, "name": SECRET},
        {"type": "book", "id": 3, "name": "In"},
        {"type": "book", "id": 9, "name": SECRET},
        {"type": "chapter", "id": 11, "name": "In", "book_id": 1},
        {"type": "chapter", "id": 91, "name": SECRET, "book_id": 9},
        {"type": "page", "id": 20, "name": "In", "book_id": 2},
        {"type": "page", "id": 90, "name": SECRET, "book": {"id": 9, "name": SECRET}},
    ]
    library.add("GET", "/api/search", {"data": found, "total": len(found)})
    server = make_server(tools=[search], scope=SCOPE)

    out = await call(server, "search", query="x")

    assert [(r["type"], r["id"]) for r in out["results"]] == [
        ("bookshelf", 7),
        ("book", 3),
        ("chapter", 11),
        ("page", 20),
    ]
    assert (out["total"], out["has_more"]) == (4, False)
    assert SECRET not in str(out)


# -- writes ----------------------------------------------------------------------------


async def test_writes_to_a_read_book_fail_before_writing(
    make_server: MakeServer, library: FakeBookStack
) -> None:
    server = make_server(tools=[edit_page, append_to_page, update_page], scope=SCOPE)
    for tool, args in (
        ("edit_page", {"edits": [{"old_string": "content", "new_string": "x"}]}),
        ("append_to_page", {"content": "More."}),
        ("update_page", {"name": "Renamed"}),
        ("update_page", {"markdown": "New content of the page, long enough."}),
        ("update_page", {"name": "Renamed", "dry_run": True}),
    ):
        message = await error(server, tool, page_id=10, **args)
        assert message.startswith(
            "Book 1 does not allow update on this server: its grant gives r, not u"
        )
        assert "Nothing was written" in message
    assert sent(library, "PUT") == []


async def test_writes_to_a_page_outside_fail_like_a_missing_page(
    make_server: MakeServer, library: FakeBookStack
) -> None:
    server = make_server(tools=[edit_page, update_page], scope=SCOPE)
    edit = {"edits": [{"old_string": "content", "new_string": "x"}]}
    outside = await error(server, "edit_page", page_id=90, **edit)
    assert outside == await error(server, "edit_page", page_id=99, **edit)
    assert outside.startswith("BookStack error (HTTP 404): Page not found.")
    outside = await error(server, "update_page", page_id=90, name="Renamed")
    assert outside == await error(server, "update_page", page_id=99, name="Renamed")
    assert sent(library, "PUT") == []


async def test_create_page_needs_a_writable_target(
    make_server: MakeServer, library: FakeBookStack
) -> None:
    server = make_server(tools=[create_page], scope=SCOPE)
    read_only = await error(server, "create_page", name="New", book_id=1, markdown="x")
    assert read_only.startswith("Book 1 does not allow create on this server")
    on_shelf = await error(server, "create_page", name="New", book_id=3, markdown="x")
    assert on_shelf.startswith("Book 3 does not allow create on this server")
    outside = await error(server, "create_page", name="New", book_id=9, markdown="x")
    assert outside.startswith(
        "Book 9 is not in this server's grant (BOOKSTACK_MCP_GRANT or BOOKSTACK_MCP_SCOPE)"
    )
    chapter = await error(server, "create_page", name="New", chapter_id=11, markdown="x")
    assert chapter.startswith("Book 1 does not allow create on this server")
    outside_chapter = await error(server, "create_page", name="New", chapter_id=91, markdown="x")
    assert outside_chapter == await error(
        server, "create_page", name="New", chapter_id=99, markdown="x"
    )
    assert SECRET not in outside_chapter
    assert sent(library, "POST") == []


async def test_create_page_template_outside_looks_missing(
    make_server: MakeServer, library: FakeBookStack
) -> None:
    server = make_server(tools=[create_page], scope=SCOPE)
    outside = await error(server, "create_page", name="New", book_id=2, template_page_id=90)
    missing = await error(server, "create_page", name="New", book_id=2, template_page_id=99)
    assert outside == missing
    assert SECRET not in outside
    assert sent(library, "POST") == []


async def test_create_page_in_a_write_book(make_server: MakeServer, library: FakeBookStack) -> None:
    library.add("POST", "/api/pages", page(21, 2, editor="markdown"))
    server = make_server(tools=[create_page], scope=SCOPE)
    out = await call(server, "create_page", name="New", book_id=2, markdown="x")
    assert out["page_id"] == 21
    assert sent(library, "POST") == ["/api/pages"]


async def test_move_needs_write_on_both_books(
    make_server: MakeServer, library: FakeBookStack
) -> None:
    server = make_server(tools=[update_page], scope=SCOPE)
    to_read = await error(server, "update_page", page_id=20, book_id=1)
    assert to_read.startswith("Book 1 does not allow create on this server")
    into_read_chapter = await error(server, "update_page", page_id=20, chapter_id=11)
    assert into_read_chapter.startswith("Book 1 does not allow create on this server")
    outside = await error(server, "update_page", page_id=20, book_id=9)
    assert outside.startswith("Book 9 is not in this server's grant")
    from_read = await error(server, "update_page", page_id=10, book_id=2)
    assert from_read.startswith("Book 1 does not allow update on this server")
    assert sent(library, "PUT") == []


async def test_edit_in_a_write_book(make_server: MakeServer, library: FakeBookStack) -> None:
    edited = page(20, 2, markdown=f"{SECRET}: the changed text of page 20.")
    library.add("PUT", "/api/pages/20", edited)
    answers = [page(20, 2), edited]
    library.add("GET", "/api/pages/20", lambda _request: answers.pop(0))
    server = make_server(tools=[edit_page], scope=SCOPE)
    out = await call(
        server,
        "edit_page",
        page_id=20,
        edits=[{"old_string": "content", "new_string": "changed text"}],
    )
    assert (out["written"], out["verified"]) == (True, True)


# Book 2 is write, books 4 and 5 delete; chapter 51 is in book 5.
MOVE_SCOPE = "book:2=write,book:4=delete,book:5=delete"


@pytest.mark.parametrize(
    ("args", "target"),
    [
        ({"book_id": 4}, 4),
        ({"chapter_id": 51}, 5),
        ({"book_id": 4, "dry_run": True}, 4),
        ({"book_id": 4, "markdown": "New content of page 20, long enough to pass."}, 4),
        ({"chapter_id": 51, "name": "Moved", "tags": []}, 5),
    ],
)
async def test_move_into_a_delete_book_needs_delete_on_the_page_book(
    make_server: MakeServer, library: FakeBookStack, args: dict[str, Any], target: int
) -> None:
    library.add("GET", "/api/chapters/51", {"id": 51, "book_id": 5, "name": "Ch"})
    server = make_server(tools=[update_page], scope=MOVE_SCOPE)
    message = await error(server, "update_page", page_id=20, **args)
    assert message.startswith(
        f"Page 20 cannot move from book 2 to book {target}: the grant allows d more "
        f"in book {target} than in book 2. Nothing was written"
    )
    assert sent(library, "PUT") == []


@pytest.mark.parametrize("args", [{"book_id": 5}, {"chapter_id": 51}, {"book_id": 2}])
async def test_move_keeps_or_narrows_what_may_be_deleted(
    make_server: MakeServer, library: FakeBookStack, args: dict[str, Any]
) -> None:
    library.add("GET", "/api/pages/40", page(40, 4))
    library.add("GET", "/api/chapters/51", {"id": 51, "book_id": 5, "name": "Ch"})
    library.add("PUT", "/api/pages/40", page(40, args.get("book_id", 5)))
    server = make_server(tools=[update_page], scope=MOVE_SCOPE)
    async with Client(server) as mcp:
        result = await mcp.call_tool("update_page", {"page_id": 40, **args}, raise_on_error=False)
    assert not result.is_error, result.content
    assert sent(library, "PUT") == ["/api/pages/40"]
