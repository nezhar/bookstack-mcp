"""Chapter and page grant entries through MCP: single items. BookStack is faked here."""

from __future__ import annotations

import json

import httpx2
import pytest
from fastmcp import Client

from bookstack_mcp.client import BookStackClient
from bookstack_mcp.config import GrantEntry
from bookstack_mcp.scope import Scope
from bookstack_mcp.tools.browse import browse
from bookstack_mcp.tools.delete_item import delete_item
from bookstack_mcp.tools.edit_page import edit_page
from bookstack_mcp.tools.images import list_images
from bookstack_mcp.tools.read_page import read_page
from bookstack_mcp.tools.recent_changes import recent_changes
from bookstack_mcp.tools.search import search
from bookstack_mcp.tools.update_page import update_page

from .conftest import FakeBookStack, MakeServer, page

STRUCTURE = "structure"
EDIT = [{"old_string": "content", "new_string": "text"}]


def grant(kind: str, item_id: int, rights: str) -> GrantEntry:
    return GrantEntry.model_validate({"kind": kind, "id": item_id, "rights": set(rights)})


@pytest.fixture
def grant_library(library: FakeBookStack) -> FakeBookStack:
    """`library`, plus page 42 in book 12 and page 43 in book 12, chapter 7."""
    library.add("GET", "/api/pages/42", page(42, 12))
    library.add("GET", "/api/pages/43", page(43, 12, chapter_id=7))
    return library


def writes(fake: FakeBookStack) -> list[httpx2.Request]:
    return [r for r in fake.requests if r.method in {"PUT", "POST", "DELETE"}]


async def test_read_page_carved_out_looks_missing(
    make_server: MakeServer, grant_library: FakeBookStack, bookstack_client: BookStackClient
) -> None:
    scope = Scope([grant("book", 12, "rcu"), grant("page", 42, "")], bookstack_client)
    async with Client(make_server(tools=[read_page], scope=scope)) as mcp:
        result = await mcp.call_tool("read_page", {"page_id": 42}, raise_on_error=False)
        other = await mcp.call_tool("read_page", {"page_id": 43}, raise_on_error=False)
    assert result.is_error
    assert "Page not found." in result.content[0].text  # type: ignore[union-attr]
    assert not other.is_error


async def test_grant_setting_hides_a_carved_out_page(
    make_server: MakeServer, grant_library: FakeBookStack
) -> None:
    async with Client(make_server(tools=[read_page], grant="book:12=r,page:42=")) as mcp:
        hidden = await mcp.call_tool("read_page", {"page_id": 42}, raise_on_error=False)
        other = await mcp.call_tool("read_page", {"page_id": 43}, raise_on_error=False)
    assert hidden.is_error
    assert "Page not found." in hidden.content[0].text  # type: ignore[union-attr]
    assert not other.is_error


async def test_edit_page_refused_on_a_read_only_page(
    make_server: MakeServer, grant_library: FakeBookStack, bookstack_client: BookStackClient
) -> None:
    scope = Scope([grant("book", 12, "rcu"), grant("page", 42, "r")], bookstack_client)
    async with Client(make_server(tools=[edit_page], scope=scope)) as mcp:
        result = await mcp.call_tool(
            "edit_page", {"page_id": 42, "edits": EDIT}, raise_on_error=False
        )
    assert result.is_error
    assert "Page 42 does not allow update" in result.content[0].text  # type: ignore[union-attr]
    assert not writes(grant_library)


async def test_edit_page_allowed_by_a_chapter_entry(
    make_server: MakeServer, grant_library: FakeBookStack, bookstack_client: BookStackClient
) -> None:
    grant_library.add("PUT", "/api/pages/43", page(43, 12, chapter_id=7))
    scope = Scope([grant("book", 12, "r"), grant("chapter", 7, "ru")], bookstack_client)
    async with Client(make_server(tools=[edit_page], scope=scope)) as mcp:
        result = await mcp.call_tool(
            "edit_page", {"page_id": 43, "edits": EDIT}, raise_on_error=False
        )
        refused = await mcp.call_tool(
            "edit_page", {"page_id": 42, "edits": EDIT}, raise_on_error=False
        )
    assert not result.is_error
    assert [r.url.path for r in writes(grant_library)] == ["/api/pages/43"]
    assert refused.is_error
    assert "Book 12 does not allow update" in refused.content[0].text  # type: ignore[union-attr]


def hit(item_id: int, book_id: int, kind: str = "page", **fields: object) -> dict[str, object]:
    return {"type": kind, "id": item_id, "name": f"Hit {item_id}", "book_id": book_id, **fields}


async def test_search_in_a_book_filters_carved_out_pages_and_hides_the_total(
    make_server: MakeServer, grant_library: FakeBookStack, bookstack_client: BookStackClient
) -> None:
    grant_library.add(
        "GET",
        "/api/search/book/12",
        {"data": [hit(42, 12, chapter_id=0), hit(43, 12, chapter_id=0)], "total": 2},
    )
    scope = Scope([grant("book", 12, "r"), grant("page", 42, "")], bookstack_client)
    async with Client(make_server(tools=[search], scope=scope)) as mcp:
        result = await mcp.call_tool("search", {"query": "x", "book_id": 12})
    out = result.structured_content
    assert [r["id"] for r in out["results"]] == [43]
    assert out["total"] == 1
    assert not out["has_more"]


async def test_search_in_a_book_without_item_entries_keeps_bookstacks_paging(
    make_server: MakeServer, grant_library: FakeBookStack, bookstack_client: BookStackClient
) -> None:
    grant_library.add(
        "GET", "/api/search/book/12", {"data": [hit(42, 12, chapter_id=0)], "total": 250}
    )
    scope = Scope([grant("book", 12, "r")], bookstack_client)
    async with Client(make_server(tools=[search], scope=scope)) as mcp:
        result = await mcp.call_tool("search", {"query": "x", "book_id": 12, "count": 1})
    assert result.structured_content["total"] == 250


async def test_search_in_a_chapter_granted_inside_an_ungranted_book(
    make_server: MakeServer, grant_library: FakeBookStack, bookstack_client: BookStackClient
) -> None:
    grant_library.add("GET", "/api/chapters/7", {"id": 7, "book_id": 12, "name": "Ch"})
    grant_library.add(
        "GET",
        "/api/search/chapter/7",
        {"data": [hit(43, 12, chapter_id=7), hit(44, 12, chapter_id=7)], "total": 2},
    )
    scope = Scope([grant("chapter", 7, "r"), grant("page", 44, "")], bookstack_client)
    async with Client(make_server(tools=[search], scope=scope)) as mcp:
        result = await mcp.call_tool("search", {"query": "x", "chapter_id": 7})
    assert [r["id"] for r in result.structured_content["results"]] == [43]


async def test_browse_book_omits_carved_out_pages_and_chapters(
    make_server: MakeServer, grant_library: FakeBookStack, bookstack_client: BookStackClient
) -> None:
    grant_library.add(
        "GET",
        "/api/books/12",
        {
            "id": 12,
            "name": "B",
            "slug": "b",
            "tags": [],
            "contents": [
                {"type": "page", "id": 42, "name": "P42", "slug": "p42"},
                {"type": "page", "id": 45, "name": "P45", "slug": "p45"},
                {
                    "type": "chapter",
                    "id": 7,
                    "name": "C7",
                    "slug": "c7",
                    "pages": [{"id": 43, "name": "P43", "slug": "p43"}],
                },
                {
                    "type": "chapter",
                    "id": 8,
                    "name": "C8",
                    "slug": "c8",
                    "pages": [
                        {"id": 46, "name": "P46", "slug": "p46"},
                        {"id": 47, "name": "P47", "slug": "p47"},
                    ],
                },
            ],
        },
    )
    scope = Scope(
        [
            grant("book", 12, "r"),
            grant("page", 42, ""),
            grant("chapter", 7, ""),
            grant("page", 47, ""),
        ],
        bookstack_client,
    )
    async with Client(make_server(tools=[browse], scope=scope)) as mcp:
        result = await mcp.call_tool("browse", {"book_id": 12})
    contents = result.structured_content["contents"]
    assert [(c["type"], c["id"]) for c in contents] == [("page", 45), ("chapter", 8)]
    assert [p["id"] for p in contents[1]["pages"]] == [46]


async def test_recent_changes_in_a_book_omits_carved_out_pages(
    make_server: MakeServer, grant_library: FakeBookStack, bookstack_client: BookStackClient
) -> None:
    rows = [
        {
            "id": i,
            "name": f"P{i}",
            "book_id": 12,
            "chapter_id": 0,
            "updated_at": "2026-10-01 10:00:00",
        }
        for i in (42, 43)
    ]
    grant_library.add("GET", "/api/pages", {"data": rows, "total": 2})
    scope = Scope([grant("book", 12, "r"), grant("page", 42, "")], bookstack_client)
    async with Client(make_server(tools=[recent_changes], scope=scope)) as mcp:
        result = await mcp.call_tool("recent_changes", {"book_id": 12})
    out = result.structured_content
    assert [p["page_id"] for p in out["pages"]] == [43]
    assert out["total"] == 1


async def test_list_images_finds_a_page_granted_on_its_own(
    make_server: MakeServer, grant_library: FakeBookStack, bookstack_client: BookStackClient
) -> None:
    pages = [
        {"id": 42, "book_id": 12, "chapter_id": 0},
        {"id": 43, "book_id": 12, "chapter_id": 0},
    ]
    images = [{"id": i, "name": f"i{i}", "uploaded_to": i, "type": "gallery"} for i in (42, 43)]
    grant_library.add("GET", "/api/pages", {"data": pages, "total": 2})
    grant_library.add("GET", "/api/image-gallery", {"data": images, "total": 2})
    scope = Scope([grant("page", 42, "r")], bookstack_client)
    async with Client(make_server(tools=[list_images], toolsets="files", scope=scope)) as mcp:
        result = await mcp.call_tool("list_images", {})
    assert [i["id"] for i in result.structured_content["images"]] == [42]


async def test_search_in_a_missing_book_fails_under_item_entries(
    make_server: MakeServer, grant_library: FakeBookStack, bookstack_client: BookStackClient
) -> None:
    grant_library.add("GET", "/api/search/book/12", {"data": [], "total": 0})
    grant_library.add(
        "GET",
        "/api/books/12",
        {"error": {"code": 404, "message": "The requested resource could not be found."}},
        status=404,
    )
    scope = Scope([grant("book", 12, "r"), grant("page", 42, "")], bookstack_client)
    async with Client(make_server(tools=[search], scope=scope)) as mcp:
        result = await mcp.call_tool("search", {"query": "x", "book_id": 12}, raise_on_error=False)
    assert result.is_error


async def test_recent_changes_scans_nothing_when_the_grant_reads_no_book(
    make_server: MakeServer, library: FakeBookStack, bookstack_client: BookStackClient
) -> None:
    library.add("GET", "/api/shelves/5", {"id": 5, "books": []})
    scope = Scope([grant("shelf", 5, "r")], bookstack_client)
    async with Client(make_server(tools=[recent_changes], scope=scope)) as mcp:
        result = await mcp.call_tool("recent_changes", {})
    assert result.structured_content["pages"] == []
    assert not [r for r in library.requests if r.url.path == "/api/pages"]


async def test_update_page_into_a_chapter_needs_create_on_the_chapter(
    make_server: MakeServer, grant_library: FakeBookStack, bookstack_client: BookStackClient
) -> None:
    grant_library.add("GET", "/api/chapters/8", {"id": 8, "book_id": 12, "name": "Ch"})
    grant_library.add("PUT", "/api/pages/42", page(42, 12, chapter_id=8))
    scope = Scope([grant("book", 12, "rcu"), grant("chapter", 8, "rcu")], bookstack_client)
    async with Client(make_server(tools=[update_page], scope=scope)) as mcp:
        moved = await mcp.call_tool("update_page", {"page_id": 42, "chapter_id": 8})
    assert moved.structured_content is not None
    assert [r.url.path for r in writes(grant_library)] == ["/api/pages/42"]

    grant_library.requests.clear()
    scope = Scope([grant("book", 12, "rcu"), grant("chapter", 8, "ru")], bookstack_client)
    async with Client(make_server(tools=[update_page], scope=scope)) as mcp:
        refused = await mcp.call_tool(
            "update_page", {"page_id": 42, "chapter_id": 8}, raise_on_error=False
        )
    assert refused.is_error
    assert "Chapter 8 does not allow create" in refused.content[0].text  # type: ignore[union-attr]
    assert not writes(grant_library)


async def test_book_delete_dry_run_refused_when_a_page_inside_lacks_delete(
    make_server: MakeServer, fake_bookstack: FakeBookStack, bookstack_client: BookStackClient
) -> None:
    fake_bookstack.add(
        "GET",
        "/api/books/12",
        {
            "id": 12,
            "name": "Manual",
            "slug": "manual",
            "contents": [
                {"type": "page", "id": 41, "name": "Loose"},
                {"type": "page", "id": 42, "name": "Kept"},
            ],
        },
    )
    fake_bookstack.add("DELETE", "/api/books/12", None, status=204)
    scope = Scope([grant("book", 12, "rcud"), grant("page", 42, "r")], bookstack_client)
    async with Client(make_server(tools=[delete_item], toolsets=STRUCTURE, scope=scope)) as mcp:
        result = await mcp.call_tool(
            "delete_item", {"kind": "book", "id": 12}, raise_on_error=False
        )
        real = await mcp.call_tool(
            "delete_item",
            {"kind": "book", "id": 12, "dry_run": False, "confirm": True},
            raise_on_error=False,
        )
    for outcome in (result, real):
        assert outcome.is_error
        assert "page 42 inside" in outcome.content[0].text  # type: ignore[union-attr]
    assert writes(fake_bookstack) == []


async def test_chapter_delete_refused_when_a_page_inside_lacks_delete(
    make_server: MakeServer, fake_bookstack: FakeBookStack, bookstack_client: BookStackClient
) -> None:
    fake_bookstack.add(
        "GET",
        "/api/chapters/7",
        {
            "id": 7,
            "name": "Ch",
            "slug": "ch",
            "book_id": 12,
            "book_slug": "manual",
            "pages": [{"id": 43, "name": "Kept"}],
        },
    )
    fake_bookstack.add("DELETE", "/api/chapters/7", None, status=204)
    scope = Scope([grant("book", 12, "rcud"), grant("page", 43, "ru")], bookstack_client)
    async with Client(make_server(tools=[delete_item], toolsets=STRUCTURE, scope=scope)) as mcp:
        result = await mcp.call_tool(
            "delete_item", {"kind": "chapter", "id": 7}, raise_on_error=False
        )
        real = await mcp.call_tool(
            "delete_item",
            {"kind": "chapter", "id": 7, "dry_run": False, "confirm": True},
            raise_on_error=False,
        )
    for outcome in (result, real):
        assert outcome.is_error
        assert "Chapter 7 cannot be deleted: page 43 inside" in outcome.content[0].text  # type: ignore[union-attr]
    assert writes(fake_bookstack) == []


async def test_container_delete_refused_when_it_holds_an_item_the_grant_hides(
    make_server: MakeServer, fake_bookstack: FakeBookStack
) -> None:
    fake_bookstack.add(
        "GET",
        "/api/books/12",
        {
            "id": 12,
            "name": "Manual",
            "slug": "manual",
            "contents": [
                {"type": "page", "id": 41, "name": "Loose"},
                {"type": "page", "id": 42, "name": "Secret plans"},
            ],
        },
    )
    fake_bookstack.add(
        "GET",
        "/api/chapters/7",
        {
            "id": 7,
            "name": "Ch",
            "slug": "ch",
            "book_id": 12,
            "book_slug": "manual",
            "pages": [{"id": 43, "name": "Secret notes"}],
        },
    )
    fake_bookstack.add("DELETE", "/api/books/12", None, status=204)
    fake_bookstack.add("DELETE", "/api/chapters/7", None, status=204)
    server = make_server(
        tools=[delete_item], toolsets=STRUCTURE, grant="book:12=rcud,page:42=,page:43="
    )
    async with Client(server) as mcp:
        for kind, item_id, hidden in (("book", 12, 42), ("chapter", 7, 43)):
            for extra in ({}, {"dry_run": False, "confirm": True}):
                outcome = await mcp.call_tool(
                    "delete_item", {"kind": kind, "id": item_id, **extra}, raise_on_error=False
                )
                assert outcome.is_error
                text = outcome.content[0].text  # type: ignore[union-attr]
                assert text.startswith(
                    f"{kind.capitalize()} {item_id} cannot be deleted: it holds an item the "
                    "grant hides"
                )
                assert "Secret" not in text
                assert str(hidden) not in text
    assert writes(fake_bookstack) == []


HIDDEN_BOOK = {"id": 12, "name": "Hidden book", "slug": "hidden-book"}
HIDDEN_CHAPTER = {"id": 7, "name": "Hidden chapter", "slug": "hidden-chapter"}


async def test_search_keeps_names_of_parents_the_grant_hides_out(
    make_server: MakeServer, grant_library: FakeBookStack
) -> None:
    grant_library.add(
        "GET",
        "/api/search",
        {
            "data": [
                hit(
                    43,
                    12,
                    chapter_id=7,
                    book=HIDDEN_BOOK,
                    chapter=HIDDEN_CHAPTER,
                    url="https://docs.example.com/books/hidden-book/page/hit-43",
                ),
                hit(
                    8,
                    12,
                    kind="chapter",
                    book=HIDDEN_BOOK,
                    url="https://docs.example.com/books/hidden-book/chapter/hit-8",
                ),
            ],
            "total": 2,
        },
    )
    server = make_server(tools=[search], grant="page:43=r,chapter:8=r")
    async with Client(server) as mcp:
        result = await mcp.call_tool("search", {"query": "x"})
    out = result.structured_content
    assert out is not None
    page_hit, chapter_hit = out["results"]
    assert (page_hit["id"], page_hit["book"], page_hit["chapter"]) == (43, None, None)
    assert page_hit["url"] == "https://docs.example.com/link/43"
    assert (chapter_hit["id"], chapter_hit["book"], chapter_hit["url"]) == (8, None, "")
    assert "hidden" not in json.dumps(out).lower()

    # A readable chapter inside a hidden book keeps its name.
    server = make_server(tools=[search], grant="chapter:7=r")
    async with Client(server) as mcp:
        result = await mcp.call_tool("search", {"query": "x"})
    out = result.structured_content
    assert out is not None
    [page_hit] = out["results"]
    assert page_hit["chapter"] == {"id": 7, "name": "Hidden chapter"}
    assert page_hit["book"] is None


async def test_browse_chapter_in_a_hidden_book_leaves_its_slug_out(
    make_server: MakeServer, grant_library: FakeBookStack
) -> None:
    grant_library.add(
        "GET",
        "/api/chapters/7",
        {**HIDDEN_CHAPTER, "book_id": 12, "book_slug": "hidden-book", "pages": []},
    )
    async with Client(make_server(tools=[browse], grant="chapter:7=r")) as mcp:
        result = await mcp.call_tool("browse", {"chapter_id": 7})
    out = result.structured_content
    assert out is not None
    assert out["url"] is None
    assert "hidden-book" not in json.dumps(out)


async def test_delete_item_leaves_the_name_of_a_hidden_book_out(
    make_server: MakeServer, grant_library: FakeBookStack
) -> None:
    grant_library.add(
        "GET",
        "/api/books",
        {"data": [{"id": 12, "name": "Hidden book"}], "total": 1},
    )
    grant_library.add(
        "GET",
        "/api/chapters/7",
        {**HIDDEN_CHAPTER, "book_id": 12, "book_slug": "hidden-book", "pages": []},
    )
    server = make_server(tools=[delete_item], toolsets=STRUCTURE, grant="page:42=rd,chapter:7=rd")
    async with Client(server) as mcp:
        page_out = await mcp.call_tool("delete_item", {"kind": "page", "id": 42})
        chapter_out = await mcp.call_tool("delete_item", {"kind": "chapter", "id": 7})
    for result in (page_out, chapter_out):
        out = result.structured_content
        assert out is not None
        assert out["book"] is None
        assert "hidden-book" not in json.dumps(out).lower()
        assert "Hidden book" not in json.dumps(out)


async def test_update_page_naming_its_own_book_or_chapter_needs_no_create(
    make_server: MakeServer, grant_library: FakeBookStack
) -> None:
    grant_library.add("GET", "/api/chapters/7", {"id": 7, "book_id": 12, "name": "Ch"})
    grant_library.add("PUT", "/api/pages/42", page(42, 12, name="New"))
    grant_library.add("PUT", "/api/pages/43", page(43, 12, chapter_id=7, name="New"))
    async with Client(make_server(tools=[update_page], grant="book:12=ru")) as mcp:
        same_book = await mcp.call_tool(
            "update_page", {"page_id": 42, "book_id": 12, "name": "New"}, raise_on_error=False
        )
        same_chapter = await mcp.call_tool(
            "update_page", {"page_id": 43, "chapter_id": 7, "name": "New"}, raise_on_error=False
        )
        moved = await mcp.call_tool(
            "update_page", {"page_id": 43, "book_id": 12}, raise_on_error=False
        )
    assert not same_book.is_error, same_book.content
    assert not same_chapter.is_error, same_chapter.content
    assert moved.is_error  # out of chapter 7 to the book's top level: a move, needs c
    assert "Book 12 does not allow create" in moved.content[0].text  # type: ignore[union-attr]
    assert [r.url.path for r in writes(grant_library)] == ["/api/pages/42", "/api/pages/43"]
