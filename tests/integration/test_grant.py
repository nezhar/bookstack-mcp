"""BOOKSTACK_MCP_GRANT against a real BookStack.

Shelf, book, chapter and page entries with rights r, c, u and d: the most specific entry
decides (page, then its chapter, then its book, then the union of its shelves), and empty rights
hide an item. Each test builds its own shelf, books, chapters and pages and removes them.

The raw API answers at the top prove what the grant's list filtering relies on: search hits
of pages in a chapter and all page list rows carry `chapter_id`, and a book's contents nest a
chapter's pages.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx2
import pytest
from fastmcp import Client

from bookstack_mcp.client import BookStackClient
from bookstack_mcp.config import Settings
from bookstack_mcp.scope import Scope
from bookstack_mcp.server import build_server
from bookstack_mcp.tools import discover_tools

from .conftest import BookStackInstance, _expect, api, png

pytestmark = pytest.mark.integration

MISSING = 999_999_999
TOOLSETS = "core,structure,files"


# -- helpers ---------------------------------------------------------------------------


@asynccontextmanager
async def _mcp(bookstack: BookStackInstance, grant: str) -> AsyncIterator[Client[Any]]:
    """A server with every tool, the core, structure and files toolsets, and `grant`."""
    creds = bookstack.admin
    async with BookStackClient(bookstack.base_url, creds.token_id, creds.token_secret) as client:
        settings = Settings(
            url=bookstack.base_url,
            token_id=creds.token_id,
            token_secret=creds.token_secret,
            toolsets=TOOLSETS,
            grant=grant,
            _env_file=None,
        )
        server = build_server(
            settings,
            client,
            await client.system(),
            tools=discover_tools(),
            scope=Scope.from_settings(settings, client),
        )
        async with Client(server) as mcp_client:
            yield mcp_client


async def call(mcp: Client[Any], tool: str, **args: Any) -> dict[str, Any]:
    result = await mcp.call_tool(tool, args, raise_on_error=False)
    assert not result.is_error, result.content
    assert result.structured_content is not None
    return dict(result.structured_content)


async def error(mcp: Client[Any], tool: str, **args: Any) -> str:
    result = await mcp.call_tool(tool, args, raise_on_error=False)
    assert result.is_error, f"{tool} succeeded"
    return str(result.content[0].text)  # type: ignore[union-attr]


def get(admin: httpx2.Client, path: str, **params: Any) -> dict[str, Any]:
    item: dict[str, Any] = _expect(api(admin, "GET", path, params=params or None), 200)
    return item


def scoped_search(admin: httpx2.Client) -> bool:
    """Whether BookStack has `/api/search/book/{id}` and `/api/search/chapter/{id}` (26.09+)."""
    version = get(admin, "/system")["version"]
    major, minor = (int(p) for p in str(version).lstrip("v").split(".")[:2])
    return (major, minor) >= (26, 9)


def ids(rows: list[dict[str, Any]]) -> set[tuple[str, int]]:
    return {(str(r["type"]), int(r["id"])) for r in rows}


class Maker:
    """Creates books, shelves, chapters, pages and images as the admin; books and shelves
    (with everything in them) are deleted when the test ends."""

    def __init__(self, admin: httpx2.Client) -> None:
        self.admin = admin
        self.word = f"zg{uuid.uuid4().hex[:12]}"
        self.books: list[int] = []
        self.shelves: list[int] = []

    def _create(self, path: str, **body: Any) -> int:
        return int(_expect(api(self.admin, "POST", path, json=body), 200)["id"])

    def book(self, label: str) -> int:
        book_id = self._create("/books", name=f"Grant {self.word} {label}")
        self.books.append(book_id)
        return book_id

    def shelf(self, label: str, books: list[int] | None = None) -> int:
        shelf_id = self._create("/shelves", name=f"Grant {self.word} {label}", books=books or [])
        self.shelves.append(shelf_id)
        return shelf_id

    def chapter(self, book_id: int, label: str) -> int:
        return self._create("/chapters", book_id=book_id, name=f"Chapter {self.word} {label}")

    def page(self, label: str, *, book_id: int | None = None, chapter_id: int | None = None) -> int:
        where = {"book_id": book_id} if chapter_id is None else {"chapter_id": chapter_id}
        return self._create(
            "/pages",
            **where,
            name=f"Page {self.word} {label}",
            markdown=f"Text of page {label} about {self.word}.",
        )

    def image(self, page_id: int, label: str) -> int:
        response = api(
            self.admin,
            "POST",
            "/image-gallery",
            data={"type": "gallery", "uploaded_to": str(page_id), "name": f"{self.word} {label}"},
            files={"image": ("dot.png", png(), "image/png")},
        )
        return int(_expect(response, 200)["id"])

    def cleanup(self) -> None:
        for shelf_id in self.shelves:
            api(self.admin, "DELETE", f"/shelves/{shelf_id}")
        for book_id in self.books:
            api(self.admin, "DELETE", f"/books/{book_id}")


@pytest.fixture
def make(admin_client: httpx2.Client) -> Iterator[Maker]:
    maker = Maker(admin_client)
    try:
        yield maker
    finally:
        maker.cleanup()


# -- 1. a page entry narrows its book -------------------------------------------------


async def test_page_entry_refuses_an_edit_its_book_allows(
    bookstack: BookStackInstance, admin_client: httpx2.Client, make: Maker
) -> None:
    book = make.book("b")
    pinned = make.page("p", book_id=book)
    other = make.page("q", book_id=book)
    before = get(admin_client, f"/pages/{pinned}")
    edit = [{"old_string": "Text of", "new_string": "Edited text of"}]

    async with _mcp(bookstack, f"book:{book}=rcu,page:{pinned}=r") as mcp:
        refused = await error(mcp, "edit_page", page_id=pinned, edits=edit)
        edited = await call(mcp, "edit_page", page_id=other, edits=edit)

    assert refused.startswith(
        f"Page {pinned} does not allow update on this server: its grant gives r, not u. "
        "Nothing was written"
    )
    after = get(admin_client, f"/pages/{pinned}")
    assert (after["markdown"], after["revision_count"]) == (
        before["markdown"],
        before["revision_count"],
    )
    assert (edited["written"], edited["verified"]) == (True, True)
    assert get(admin_client, f"/pages/{other}")["markdown"].startswith("Edited text of page q")


# -- 2. a chapter entry widens its book ------------------------------------------------


async def test_chapter_entry_allows_creating_where_its_book_does_not(
    bookstack: BookStackInstance, admin_client: httpx2.Client, make: Maker
) -> None:
    book = make.book("b")
    chapter = make.chapter(book, "c")

    async with _mcp(bookstack, f"book:{book}=r,chapter:{chapter}=rcu") as mcp:
        created = await call(
            mcp, "create_page", name="In chapter", chapter_id=chapter, markdown="Created."
        )
        refused = await error(mcp, "create_page", name="Top", book_id=book, markdown="No.")

    assert created["chapter_id"] == chapter
    stored = get(admin_client, f"/pages/{created['page_id']}")
    assert (stored["book_id"], stored["chapter_id"], stored["markdown"]) == (
        book,
        chapter,
        "Created.",
    )
    assert refused.startswith(
        f"Book {book} does not allow create on this server: its grant gives r, not c. "
        "Nothing was created"
    )
    listed = get(admin_client, "/pages", **{"filter[book_id]": book})["data"]
    assert [p["id"] for p in listed] == [created["page_id"]]


# -- 3. an empty page entry hides the page ---------------------------------------------


async def test_empty_page_entry_hides_the_page(
    bookstack: BookStackInstance, admin_client: httpx2.Client, make: Maker
) -> None:
    book = make.book("b")
    hidden = make.page("p", book_id=book)
    shown = make.page("q", book_id=book)
    grant = f"book:{book}=rcu,page:{hidden}="

    async with _mcp(bookstack, grant) as mcp:
        missing = await error(mcp, "read_page", page_id=MISSING)
        read_hidden = await error(mcp, "read_page", page_id=hidden)
        read_shown = await call(mcp, "read_page", page_id=shown)
        everywhere = await call(mcp, "search", query=make.word, count=100)
        in_book = None
        if scoped_search(admin_client):
            in_book = await call(mcp, "search", query=make.word, book_id=book, count=100)
        browsed = await call(mcp, "browse", book_id=book)

    assert read_hidden == missing
    assert "Page not found." in read_hidden
    assert make.word in read_shown["content"]
    assert ids(everywhere["results"]) == {("book", book), ("page", shown)}
    if in_book is not None:
        assert ids(in_book["results"]) == {("page", shown)}
    assert ids(browsed["contents"]) == {("page", shown)}


# -- 4 and 4b. what the list filtering relies on, and the lists under item entries -----


@dataclass(frozen=True)
class Nested:
    """Book `book` holds chapter `hidden_chapter` (page `in_hidden`), chapter `chapter` (page
    `in_chapter`), and the top-level pages `hidden_page` and `top_page`. Every name and page
    text holds `word`, and every page has one image named after `word`."""

    word: str
    book: int
    hidden_chapter: int
    in_hidden: int
    chapter: int
    in_chapter: int
    hidden_page: int
    top_page: int

    @property
    def grant(self) -> str:
        return f"book:{self.book}=r,chapter:{self.hidden_chapter}=,page:{self.hidden_page}="

    @property
    def shown_pages(self) -> set[int]:
        return {self.in_chapter, self.top_page}

    @property
    def hidden_pages(self) -> set[int]:
        return {self.in_hidden, self.hidden_page}


@pytest.fixture
def nested(make: Maker) -> Nested:
    book = make.book("b")
    hidden_chapter = make.chapter(book, "hidden")
    chapter = make.chapter(book, "shown")
    tree = Nested(
        word=make.word,
        book=book,
        hidden_chapter=hidden_chapter,
        in_hidden=make.page("in-hidden", chapter_id=hidden_chapter),
        chapter=chapter,
        in_chapter=make.page("in-chapter", chapter_id=chapter),
        hidden_page=make.page("hidden", book_id=book),
        top_page=make.page("top", book_id=book),
    )
    for page_id in tree.shown_pages | tree.hidden_pages:
        make.image(page_id, f"image {page_id}")
    return tree


def page_hits(body: dict[str, Any]) -> dict[int, dict[str, Any]]:
    return {int(h["id"]): h for h in body["data"] if h.get("type") == "page"}


def assert_chapter_ids(hits: dict[int, dict[str, Any]], expected: dict[int, int]) -> None:
    """Every page in `expected` is a hit whose `chapter_id` is its chapter; for a top-level
    page (0) the hit has no such field, nor a `chapter`."""
    assert set(hits) == set(expected)
    for page_id, chapter_id in expected.items():
        hit = hits[page_id]
        if chapter_id:
            assert hit["chapter_id"] == chapter_id, hit
        else:
            assert "chapter_id" not in hit and "chapter" not in hit, hit


def test_search_hits_carry_the_chapter_id(admin_client: httpx2.Client, nested: Nested) -> None:
    """`Scope.search_hit_in_scope` judges a page hit by its chapter, and takes one without
    `chapter_id` for a page at the top of its book: BookStack leaves out null fields."""
    body = get(admin_client, "/search", query=nested.word, count=100)
    assert_chapter_ids(
        page_hits(body),
        {
            nested.in_hidden: nested.hidden_chapter,
            nested.in_chapter: nested.chapter,
            nested.hidden_page: 0,
            nested.top_page: 0,
        },
    )


def test_list_answers_the_grant_relies_on(admin_client: httpx2.Client, nested: Nested) -> None:
    every = {
        nested.in_hidden: nested.hidden_chapter,
        nested.in_chapter: nested.chapter,
        nested.hidden_page: 0,
        nested.top_page: 0,
    }
    if scoped_search(admin_client):
        in_book = get(admin_client, f"/search/book/{nested.book}", query=nested.word, count=100)
        assert_chapter_ids(page_hits(in_book), every)
        in_chapter = get(
            admin_client, f"/search/chapter/{nested.chapter}", query=nested.word, count=100
        )
        assert_chapter_ids(page_hits(in_chapter), {nested.in_chapter: nested.chapter})

    rows = get(admin_client, "/pages", **{"filter[book_id]": nested.book})["data"]
    assert {r["id"]: r["chapter_id"] or 0 for r in rows} == every

    contents = get(admin_client, f"/books/{nested.book}")["contents"]
    chapters = {c["id"]: c for c in contents if c["type"] == "chapter"}
    assert set(chapters) == {nested.hidden_chapter, nested.chapter}
    assert [p["id"] for p in chapters[nested.hidden_chapter]["pages"]] == [nested.in_hidden]
    assert [p["id"] for p in chapters[nested.chapter]["pages"]] == [nested.in_chapter]
    top = {p["id"]: p for p in contents if p["type"] == "page"}
    assert set(top) == {nested.hidden_page, nested.top_page}
    for page in top.values():
        assert page.get("chapter_id") in (0, None), page


async def test_lists_leave_out_hidden_chapters_and_pages(
    bookstack: BookStackInstance, admin_client: httpx2.Client, nested: Nested
) -> None:
    since = (datetime.now(UTC) - timedelta(days=1)).strftime("%Y-%m-%d")
    in_book = in_chapter = in_hidden = None
    async with _mcp(bookstack, nested.grant) as mcp:
        everywhere = await call(mcp, "search", query=nested.word, count=100)
        if scoped_search(admin_client):
            in_book = await call(mcp, "search", query=nested.word, book_id=nested.book, count=100)
            in_chapter = await call(
                mcp, "search", query=nested.word, chapter_id=nested.chapter, count=100
            )
            in_hidden = await error(
                mcp, "search", query=nested.word, chapter_id=nested.hidden_chapter
            )
        book = await call(mcp, "browse", book_id=nested.book)
        chapter = await call(mcp, "browse", chapter_id=nested.chapter)
        hidden_chapter = await error(mcp, "browse", chapter_id=nested.hidden_chapter)
        missing_chapter = await error(mcp, "browse", chapter_id=MISSING)
        changes = await call(mcp, "recent_changes", since=since, book_id=nested.book, count=100)
        images = await call(mcp, "list_images", name_contains=nested.word, count=100)

    shown = {("page", p) for p in nested.shown_pages}
    assert ids(everywhere["results"]) == {
        ("book", nested.book),
        ("chapter", nested.chapter),
        *shown,
    }
    if in_book is not None and in_chapter is not None and in_hidden is not None:
        assert ids(in_book["results"]) == {("chapter", nested.chapter), *shown}
        assert ids(in_chapter["results"]) == {("page", nested.in_chapter)}
        assert in_hidden.startswith("BookStack error (HTTP 404): ")
    assert ids(book["contents"]) == {("chapter", nested.chapter), ("page", nested.top_page)}
    [shown_chapter] = [n for n in book["contents"] if n["type"] == "chapter"]
    assert [p["id"] for p in shown_chapter["pages"]] == [nested.in_chapter]
    assert [p["id"] for p in chapter["pages"]] == [nested.in_chapter]
    assert hidden_chapter == missing_chapter
    assert {p["page_id"] for p in changes["pages"]} == nested.shown_pages
    assert changes["total"] == 2
    assert {i["uploaded_to"] for i in images["images"]} == nested.shown_pages
    assert images["total"] == 2


# -- 5. a move may not widen the page's rights -----------------------------------------


async def test_move_into_a_book_allowing_more_is_refused(
    bookstack: BookStackInstance, admin_client: httpx2.Client, make: Maker
) -> None:
    narrow = make.book("a")
    wide = make.book("b")
    from_narrow = make.page("from-a", book_id=narrow)
    from_wide = make.page("from-b", book_id=wide)

    async with _mcp(bookstack, f"book:{narrow}=rcu,book:{wide}=rcud") as mcp:
        refused = await error(mcp, "update_page", page_id=from_narrow, book_id=wide)
        moved = await call(mcp, "update_page", page_id=from_wide, book_id=narrow)

    assert refused.startswith(
        f"Page {from_narrow} cannot move from book {narrow} to book {wide}: the grant allows d "
        f"more in book {wide} than in book {narrow}. Nothing was written"
    )
    assert get(admin_client, f"/pages/{from_narrow}")["book_id"] == narrow
    assert (moved["written"], moved["verified"]) == (True, True)
    assert moved["location"]["book_id"] == narrow
    assert get(admin_client, f"/pages/{from_wide}")["book_id"] == narrow


# -- 5b. a chapter move may not take pages whose entry lacks u ------------------------


async def test_chapter_move_refused_for_a_page_entry_without_u(
    bookstack: BookStackInstance, admin_client: httpx2.Client, make: Maker
) -> None:
    source = make.book("a")
    target = make.book("b")
    chapter = make.chapter(source, "c")
    kept = make.page("p", chapter_id=chapter)
    make.page("q", chapter_id=chapter)

    async with _mcp(bookstack, f"book:{source}=rcu,book:{target}=rcu,page:{kept}=r") as mcp:
        refused = await error(mcp, "update_item", kind="chapter", id=chapter, book_id=target)

    assert refused.startswith(
        f"Chapter {chapter} cannot be moved: page {kept} inside it has a grant entry without u "
        f"(page:{kept}=r). Nothing was written"
    )
    assert get(admin_client, f"/chapters/{chapter}")["book_id"] == source
    assert get(admin_client, f"/pages/{kept}")["book_id"] == source


# -- 6. a delete may not take items whose entry lacks d --------------------------------


async def test_book_delete_refused_for_a_page_entry_without_d(
    bookstack: BookStackInstance, admin_client: httpx2.Client, make: Maker
) -> None:
    book = make.book("b")
    kept = make.page("p", book_id=book)
    make.page("q", book_id=book)

    async with _mcp(bookstack, f"book:{book}=rcud,page:{kept}=r") as mcp:
        assert "delete_item" in {t.name for t in await mcp.list_tools()}
        dry_run = await error(mcp, "delete_item", kind="book", id=book)
        real = await error(mcp, "delete_item", kind="book", id=book, dry_run=False, confirm=True)
        page = await error(mcp, "delete_item", kind="page", id=kept)

    assert dry_run.startswith(
        f"Book {book} cannot be deleted: page {kept} inside it has a grant entry without d "
        f"(page:{kept}=r). Nothing was deleted"
    )
    assert real.startswith(
        f"Book {book} cannot be deleted: page {kept} inside it has a grant entry without d "
        f"(page:{kept}=r). Nothing was deleted"
    )
    assert page.startswith(
        f"Page {kept} does not allow delete on this server: its grant gives r, not d. "
        "Nothing was deleted"
    )
    assert api(admin_client, "GET", f"/books/{book}").status_code == 200
    assert api(admin_client, "GET", f"/pages/{kept}").status_code == 200


# -- 7. create_book on a shelf the grant allows c on -----------------------------------


async def test_create_book_on_a_shelf_with_c(
    bookstack: BookStackInstance, admin_client: httpx2.Client, make: Maker
) -> None:
    shelf = make.shelf("s")
    name = f"Grant {make.word} created"
    try:
        async with _mcp(bookstack, f"shelf:{shelf}=rc") as mcp:
            assert "create_book" in {t.name for t in await mcp.list_tools()}
            unplaced = await error(mcp, "create_book", name=name)
            created = await call(mcp, "create_book", name=name, shelf_id=shelf)
            listed = await call(mcp, "browse", shelf_id=shelf)
    finally:
        # Never fails, so an error above is not masked: a book left over is only clutter.
        response = api(admin_client, "GET", "/books", params={"filter[name]": name})
        found = response.json().get("data", []) if response.status_code == 200 else []
        make.books += [int(b["id"]) for b in found]

    assert unplaced.startswith("Give shelf_id")
    assert (created["shelf_id"], created["notes"]) == (shelf, [])
    assert [b["id"] for b in get(admin_client, f"/shelves/{shelf}")["books"]] == [
        created["book_id"]
    ]
    assert [b["id"] for b in listed["books"]["items"]] == [created["book_id"]]
    assert [int(b["id"]) for b in found] == [created["book_id"]]
