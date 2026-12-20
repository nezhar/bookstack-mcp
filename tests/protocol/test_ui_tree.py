"""The tree picker: `ui.tree.tree_level` through a picker scope, and the browse panel of the
grant editor on the real HTTP app, with BookStack reads through `fake_bookstack`."""

from __future__ import annotations

from typing import Any

import httpx2
import pytest

from bookstack_mcp.accounts.throttle import ReadLimit
from bookstack_mcp.client import BookStackClient, BookStackNotFound
from bookstack_mcp.client.http import MAX_COUNT
from bookstack_mcp.config import parse_grant
from bookstack_mcp.scope import GrantLayer, Scope
from bookstack_mcp.ui.tree import PAGE_SIZE, SCAN_REQUESTS, Reads, TooManyReads, tree_level

from .conftest import FakeBookStack
from .http_helpers import jwks_client, jwks_requests, realm_key  # noqa: F401 - fixtures by name
from .test_ui_grants import PASSWORD, new_grant, signed_in, version
from .ui_helpers import UiClient, make_user, ui  # noqa: F401 - fixtures by name


def as_user(client: BookStackClient, allowance: str, env: str | None = None) -> Scope:
    """A user's picker scope: the env grant (none: unscoped) narrowed to `allowance`."""
    env_scope = Scope(parse_grant(env) if env is not None else None, client)
    return env_scope.narrowed([GrantLayer(parse_grant(allowance), source="allowance")])


def paged(rows: list[dict[str, Any]]) -> Any:
    """A list endpoint's answer to the request's `offset` and `count`, as BookStack pages."""

    def answer(request: httpx2.Request) -> dict[str, Any]:
        offset = int(request.url.params.get("offset", "0"))
        count = int(request.url.params.get("count", "100"))
        return {"data": rows[offset : offset + count], "total": len(rows)}

    return answer


def requested(fake: FakeBookStack, path: str) -> list[httpx2.Request]:
    return [r for r in fake.requests if r.url.path == path]


HANDBOOK: dict[str, Any] = {
    "id": 1,
    "name": "Handbook",
    "contents": [
        {"type": "chapter", "id": 7, "name": "Pay", "pages": [{"id": 9, "name": "Grid"}]},
        {"type": "page", "id": 5, "name": "Intro"},
        {"type": "page", "id": 6, "name": "Hidden"},
    ],
}


# -- tree_level ------------------------------------------------------------------------


async def test_root_lists_only_readable_shelves_and_books(
    bookstack_client: BookStackClient, fake_bookstack: FakeBookStack
) -> None:
    fake_bookstack.add(
        "GET",
        "/api/shelves",
        {"data": [{"id": 3, "name": "Team"}, {"id": 4, "name": "HR"}], "total": 2},
    )
    fake_bookstack.add(
        "GET",
        "/api/books",
        {"data": [{"id": 1, "name": "Handbook"}, {"id": 2, "name": "Salaries"}], "total": 2},
    )
    fake_bookstack.add("GET", "/api/shelves/3", {"id": 3, "books": [{"id": 1}]})
    scope = Scope(parse_grant("shelf:3=r"), bookstack_client)
    level = await tree_level(bookstack_client, scope)
    assert [(r.kind, r.id) for r in level.rows] == [("shelf", 3), ("book", 1)]
    assert [r.rights for r in level.rows] == ["r", "r"]
    assert "Salaries" not in repr(level) and "HR" not in repr(level)
    assert level.more is None and level.notes == []
    shelves = requested(fake_bookstack, "/api/shelves")[0]
    assert shelves.url.params["count"] == str(MAX_COUNT)
    assert shelves.url.params["offset"] == "0"
    assert shelves.url.params["sort"] == "name"


async def test_a_hidden_book_does_not_open(
    bookstack_client: BookStackClient, fake_bookstack: FakeBookStack
) -> None:
    book = {**HANDBOOK, "id": 2, "name": "Salaries"}
    fake_bookstack.add("GET", "/api/books/2", book)
    scope = Scope(parse_grant("book:1=r"), bookstack_client)
    with pytest.raises(BookStackNotFound):
        await tree_level(bookstack_client, scope, book=2)
    assert not requested(fake_bookstack, "/api/books/2")


async def test_book_level_hides_carved_out_pages(
    bookstack_client: BookStackClient, fake_bookstack: FakeBookStack
) -> None:
    fake_bookstack.add("GET", "/api/books/1", HANDBOOK)
    scope = Scope(parse_grant("book:1=r,page:6=,chapter:7="), bookstack_client)
    level = await tree_level(bookstack_client, scope, book=1)
    assert [(r.kind, r.id) for r in level.rows] == [("page", 5)]
    assert level.title == "Book Handbook"
    assert "Hidden" not in repr(level) and "Pay" not in repr(level) and "Grid" not in repr(level)


async def test_book_level_lists_chapters_that_open(
    bookstack_client: BookStackClient, fake_bookstack: FakeBookStack
) -> None:
    fake_bookstack.add("GET", "/api/books/1", HANDBOOK)
    level = await tree_level(
        bookstack_client, Scope(parse_grant("book:1=ru"), bookstack_client), book=1
    )
    assert [(r.kind, r.id, r.opens) for r in level.rows] == [
        ("chapter", 7, True),
        ("page", 5, False),
        ("page", 6, False),
    ]
    assert [r.rights for r in level.rows] == ["ru", "ru", "ru"]
    assert level.up == "browse=1"


async def test_a_book_reachable_only_through_a_page_entry_keeps_its_name_hidden(
    bookstack_client: BookStackClient, fake_bookstack: FakeBookStack
) -> None:
    fake_bookstack.add("GET", "/api/books/1", HANDBOOK)
    scope = as_user(bookstack_client, "page:9=r,page:5=r")
    level = await tree_level(bookstack_client, scope, book=1)
    # Page 9 sits in chapter 7, which the allowance hides: it is listed in the book itself.
    assert [(r.kind, r.id) for r in level.rows] == [("page", 9), ("page", 5)]
    assert level.title == "Book 1"
    assert "Handbook" not in repr(level) and "Pay" not in repr(level)


async def test_a_hidden_book_with_nothing_readable_looks_missing(
    bookstack_client: BookStackClient, fake_bookstack: FakeBookStack
) -> None:
    fake_bookstack.add("GET", "/api/books/2", {**HANDBOOK, "id": 2})
    scope = as_user(bookstack_client, "page:99=r")
    with pytest.raises(BookStackNotFound):
        await tree_level(bookstack_client, scope, book=2)


async def test_without_a_grant_everything_shows(
    bookstack_client: BookStackClient, fake_bookstack: FakeBookStack
) -> None:
    fake_bookstack.add("GET", "/api/shelves", {"data": [{"id": 4, "name": "HR"}], "total": 1})
    fake_bookstack.add("GET", "/api/books", {"data": [{"id": 2, "name": "Salaries"}], "total": 1})
    level = await tree_level(bookstack_client, Scope(None, bookstack_client))
    assert [(r.kind, r.id) for r in level.rows] == [("shelf", 4), ("book", 2)]


async def test_root_skips_lists_the_scope_cannot_read(
    bookstack_client: BookStackClient, fake_bookstack: FakeBookStack
) -> None:
    level = await tree_level(bookstack_client, as_user(bookstack_client, "page:9="))
    assert level.rows == []
    assert not fake_bookstack.requests


def hidden_books(count: int) -> list[dict[str, Any]]:
    return [{"id": 1000 + n, "name": f"Hidden {n:05}"} for n in range(count)]


@pytest.mark.parametrize("offset", [0, PAGE_SIZE, 2 * PAGE_SIZE])
async def test_hidden_rows_do_not_change_the_page(
    bookstack_client: BookStackClient, fake_bookstack: FakeBookStack, offset: int
) -> None:
    scope = Scope(parse_grant("book:2=r,book:3=r"), bookstack_client)
    granted = [{"id": 2, "name": "Wiki"}, {"id": 3, "name": "Wiki 2"}]
    fake_bookstack.add("GET", "/api/books", paged(granted))
    alone = await tree_level(bookstack_client, scope, offset=offset)
    many = hidden_books(150)
    fake_bookstack.add("GET", "/api/books", paged([*many[:70], granted[0], *many[70:], granted[1]]))
    among_hidden = await tree_level(bookstack_client, scope, offset=offset)
    assert alone == among_hidden
    assert alone.more is None and alone.notes == []
    expected = [("book", 2), ("book", 3)] if offset == 0 else []
    assert [(r.kind, r.id) for r in alone.rows] == expected


async def test_a_granted_book_among_many_hidden_shows_on_the_first_page(
    bookstack_client: BookStackClient, fake_bookstack: FakeBookStack
) -> None:
    rows = [*hidden_books(3 * MAX_COUNT // 2), {"id": 2, "name": "Wiki"}]
    fake_bookstack.add("GET", "/api/books", paged(rows))
    level = await tree_level(bookstack_client, Scope(parse_grant("book:2=r"), bookstack_client))
    assert [(r.kind, r.id) for r in level.rows] == [("book", 2)]
    assert level.more is None and level.notes == []
    assert "Hidden" not in repr(level)


async def test_pages_count_the_rows_the_grant_keeps(
    bookstack_client: BookStackClient, fake_bookstack: FakeBookStack
) -> None:
    kept = [{"id": n, "name": f"Book {n:04}"} for n in range(1, PAGE_SIZE + 6)]
    rows = [row for pair in zip(hidden_books(len(kept)), kept, strict=True) for row in pair]
    fake_bookstack.add("GET", "/api/books", paged(rows))
    grant = ",".join(f"book:{row['id']}=r" for row in kept)
    scope = Scope(parse_grant(grant), bookstack_client)
    first = await tree_level(bookstack_client, scope)
    assert [r.id for r in first.rows] == [row["id"] for row in kept[:PAGE_SIZE]]
    assert first.more == PAGE_SIZE and first.notes == []
    second = await tree_level(bookstack_client, scope, offset=PAGE_SIZE)
    assert [r.id for r in second.rows] == [row["id"] for row in kept[PAGE_SIZE:]]
    assert second.more is None


async def test_a_list_cut_short_says_so_and_never_counts(
    bookstack_client: BookStackClient, fake_bookstack: FakeBookStack
) -> None:
    rows = hidden_books(SCAN_REQUESTS * MAX_COUNT + 10)
    fake_bookstack.add("GET", "/api/books", paged(rows))
    level = await tree_level(bookstack_client, Scope(parse_grant("book:2=r"), bookstack_client))
    assert level.rows == [] and level.more is None
    assert len(level.notes) == 1
    note = level.notes[0]
    assert f"first {SCAN_REQUESTS * MAX_COUNT} books" in note and "shelves" not in note
    assert str(len(rows)) not in note
    assert len(requested(fake_bookstack, "/api/books")) == SCAN_REQUESTS


async def test_unscoped_paging_names_the_lists_it_read(
    bookstack_client: BookStackClient, fake_bookstack: FakeBookStack
) -> None:
    rows = [{"id": n, "name": f"Book {n}"} for n in range(1, PAGE_SIZE + 1)]
    fake_bookstack.add("GET", "/api/shelves", {"data": [], "total": 0})
    fake_bookstack.add("GET", "/api/books", {"data": rows, "total": 4321})
    level = await tree_level(bookstack_client, Scope(None, bookstack_client), offset=200)
    assert level.more == 200 + PAGE_SIZE
    assert level.notes and "next page" in level.notes[0]
    assert "books" in level.notes[0] and "shelves" not in level.notes[0]
    assert "4321" not in repr(level)
    assert requested(fake_bookstack, "/api/books")[0].url.params["offset"] == "200"


async def test_shelf_level_lists_only_readable_books(
    bookstack_client: BookStackClient, fake_bookstack: FakeBookStack
) -> None:
    shelf = {
        "id": 3,
        "name": "Team",
        "books": [{"id": 1, "name": "Handbook"}, {"id": 2, "name": "Salaries"}],
    }
    fake_bookstack.add("GET", "/api/shelves/3", shelf)
    scope = Scope(parse_grant("shelf:3=r,book:2="), bookstack_client)
    level = await tree_level(bookstack_client, scope, shelf=3)
    assert [(r.kind, r.id, r.opens) for r in level.rows] == [("book", 1, True)]
    assert level.title == "Shelf Team"
    assert "Salaries" not in repr(level)


async def test_a_hidden_shelf_is_not_read(
    bookstack_client: BookStackClient, fake_bookstack: FakeBookStack
) -> None:
    scope = Scope(parse_grant("book:1=r"), bookstack_client)
    with pytest.raises(BookStackNotFound):
        await tree_level(bookstack_client, scope, shelf=3)
    assert not fake_bookstack.requests


async def test_chapter_level_hides_carved_out_pages(
    bookstack_client: BookStackClient, fake_bookstack: FakeBookStack
) -> None:
    chapter = {
        "id": 7,
        "book_id": 1,
        "name": "Pay",
        "pages": [
            {"id": 9, "name": "Grid"},
            {"id": 10, "name": "Bonus"},
            {"id": 11, "name": "D", "draft": True},
        ],
    }
    fake_bookstack.add("GET", "/api/chapters/7", chapter)
    scope = Scope(parse_grant("book:1=r,page:10="), bookstack_client)
    level = await tree_level(bookstack_client, scope, chapter=7)
    assert [(r.kind, r.id) for r in level.rows] == [("page", 9)]
    assert level.up == "book=1"
    assert "Bonus" not in repr(level)


async def test_a_hidden_chapter_looks_missing(
    bookstack_client: BookStackClient, fake_bookstack: FakeBookStack
) -> None:
    fake_bookstack.add(
        "GET", "/api/chapters/7", {"id": 7, "book_id": 1, "name": "Pay", "pages": []}
    )
    with pytest.raises(BookStackNotFound):
        await tree_level(
            bookstack_client, Scope(parse_grant("book:1=r,chapter:7="), bookstack_client), chapter=7
        )


async def test_root_lists_the_allowances_own_items(
    bookstack_client: BookStackClient, fake_bookstack: FakeBookStack
) -> None:
    fake_bookstack.add(
        "GET", "/api/pages/9", {"id": 9, "book_id": 1, "chapter_id": 7, "name": "Grid"}
    )
    fake_bookstack.add(
        "GET", "/api/pages/8", {"id": 8, "book_id": 2, "chapter_id": 0, "name": "Secret"}
    )
    allowance = "page:9=r,page:8=r"
    scope = as_user(bookstack_client, allowance, env="book:1=r")
    level = await tree_level(bookstack_client, scope, own_entries=parse_grant(allowance))
    # Page 8's book is outside the env grant: neither its name nor its id shows.
    assert [(r.kind, r.id, r.name) for r in level.rows] == [("page", 9, "Grid")]
    assert "Secret" not in repr(level) and ", 8" not in repr(level)


async def test_an_unreadable_own_item_is_skipped_with_a_note(
    bookstack_client: BookStackClient, fake_bookstack: FakeBookStack
) -> None:
    fake_bookstack.add(
        "GET", "/api/pages/9", {"id": 9, "book_id": 1, "chapter_id": 7, "name": "Grid"}
    )
    fake_bookstack.add("GET", "/api/pages/8", {"error": {"message": "No"}}, status=403)
    fake_bookstack.add("GET", "/api/books", paged([]))
    allowance = "page:8=r,page:9=r,book:1=r"
    scope = as_user(bookstack_client, allowance)
    level = await tree_level(bookstack_client, scope, own_entries=parse_grant(allowance))
    assert [(r.kind, r.id) for r in level.rows] == [("page", 9)]
    assert any("could not be read" in note for note in level.notes)


async def test_a_chapter_with_a_bad_book_id_goes_up_to_the_library(
    bookstack_client: BookStackClient, fake_bookstack: FakeBookStack
) -> None:
    fake_bookstack.add(
        "GET", "/api/chapters/7", {"id": 7, "book_id": True, "name": "Pay", "pages": []}
    )
    level = await tree_level(bookstack_client, Scope(None, bookstack_client), chapter=7)
    assert level.up == "browse=1"


async def test_names_are_cut(
    bookstack_client: BookStackClient, fake_bookstack: FakeBookStack
) -> None:
    fake_bookstack.add("GET", "/api/shelves", {"data": [], "total": 0})
    fake_bookstack.add("GET", "/api/books", {"data": [{"id": 1, "name": "x" * 500}], "total": 1})
    level = await tree_level(bookstack_client, Scope(None, bookstack_client))
    assert len(level.rows[0].name) == 200


async def test_reads_count_against_the_limit(
    bookstack_client: BookStackClient, fake_bookstack: FakeBookStack
) -> None:
    fake_bookstack.add("GET", "/api/shelves", {"data": [], "total": 0})
    fake_bookstack.add("GET", "/api/books", {"data": [], "total": 0})
    left = [1]

    def take() -> bool:
        left[0] -= 1
        return left[0] >= 0

    with pytest.raises(TooManyReads):
        await tree_level(
            bookstack_client, Scope(None, bookstack_client), reads=Reads(bookstack_client, take)
        )
    assert len(fake_bookstack.requests) == 1


# -- the editor's browse panel ---------------------------------------------------------


async def test_the_editor_browses_with_the_issuers_allowance(
    ui: UiClient, fake_bookstack: FakeBookStack
) -> None:
    await signed_in(ui, allowance="book:1=r")
    fake_bookstack.add("GET", "/api/books/1", HANDBOOK)
    fake_bookstack.add("GET", "/api/books/2", {**HANDBOOK, "id": 2, "name": "Salaries"})
    grant_id = await new_grant(ui)
    page = await ui.http.get(f"/admin/grants/{grant_id}?book=2")
    assert page.status_code == 200
    assert "No such item, or outside what you may grant." in page.text
    assert "Salaries" not in page.text and "Intro" not in page.text
    assert not requested(fake_bookstack, "/api/books/2")
    page = await ui.http.get(f"/admin/grants/{grant_id}?book=1")
    assert "Handbook" in page.text and "Intro" in page.text and "Pay" in page.text
    assert f'href="/admin/grants/{grant_id}?chapter=7#browse"' in page.text
    assert 'name="at" value="book=1"' in page.text


async def test_the_editor_hides_what_the_env_grant_hides(
    ui: UiClient, fake_bookstack: FakeBookStack
) -> None:
    ui.app.env_scope = Scope(parse_grant("book:2=r"), ui.app.client)
    await signed_in(ui, allowance="book:1=r,book:2=r")
    fake_bookstack.add(
        "GET",
        "/api/books",
        {"data": [{"id": 1, "name": "Handbook"}, {"id": 2, "name": "Wiki"}], "total": 2},
    )
    fake_bookstack.add("GET", "/api/books/1", HANDBOOK)
    grant_id = await new_grant(ui)
    root = await ui.http.get(f"/admin/grants/{grant_id}?browse=1")
    assert "Wiki" in root.text and "Handbook" not in root.text
    hidden = await ui.http.get(f"/admin/grants/{grant_id}?book=1")
    assert "Handbook" not in hidden.text and "Intro" not in hidden.text
    assert "No such item, or outside what you may grant." in hidden.text


async def test_the_editor_hides_carve_outs_in_the_allowance(
    ui: UiClient, fake_bookstack: FakeBookStack
) -> None:
    await signed_in(ui, allowance="book:1=r,page:6=,chapter:7=")
    fake_bookstack.add("GET", "/api/books/1", HANDBOOK)
    grant_id = await new_grant(ui)
    page = await ui.http.get(f"/admin/grants/{grant_id}?book=1")
    assert "Intro" in page.text
    assert "Hidden" not in page.text and "Pay" not in page.text and "Grid" not in page.text


async def test_names_are_escaped(ui: UiClient, fake_bookstack: FakeBookStack) -> None:
    await signed_in(ui, allowance="book:1=r")
    evil = '<script>alert("x")</script><img src=x onerror=alert(1)>'
    fake_bookstack.add("GET", "/api/books", {"data": [{"id": 1, "name": evil}], "total": 1})
    grant_id = await new_grant(ui)
    page = await ui.http.get(f"/admin/grants/{grant_id}?browse=1")
    assert "<script>" not in page.text and "<img" not in page.text
    assert "&lt;script&gt;" in page.text


async def test_the_editor_pages_on_and_says_the_list_goes_on(
    ui: UiClient, fake_bookstack: FakeBookStack
) -> None:
    await make_user(ui.store, "root", PASSWORD, role="admin")
    await ui.login("root", PASSWORD)
    rows = [{"id": n, "name": f"Book {n}"} for n in range(1, PAGE_SIZE + 1)]
    fake_bookstack.add("GET", "/api/shelves", {"data": [], "total": 0})
    fake_bookstack.add("GET", "/api/books", {"data": rows, "total": 9999})
    grant_id = await new_grant(ui)
    page = await ui.http.get(f"/admin/grants/{grant_id}?browse=1")
    assert f'href="/admin/grants/{grant_id}?browse=1&amp;offset={PAGE_SIZE}#browse"' in page.text
    assert "next page" in page.text and "9999" not in page.text
    await ui.http.get(f"/admin/grants/{grant_id}?browse=1&offset={PAGE_SIZE}")
    assert requested(fake_bookstack, "/api/books")[-1].url.params["offset"] == str(PAGE_SIZE)


async def test_browsing_counts_against_the_read_limit(
    ui: UiClient, fake_bookstack: FakeBookStack
) -> None:
    ui.app.reads = ReadLimit(per_window=1)
    await signed_in(ui, allowance="book:1=r")
    fake_bookstack.add("GET", "/api/books", {"data": [{"id": 1, "name": "Handbook"}], "total": 1})
    fake_bookstack.add("GET", "/api/books/1", HANDBOOK)
    grant_id = await new_grant(ui)
    assert "Handbook" in (await ui.http.get(f"/admin/grants/{grant_id}?browse=1")).text
    refused = await ui.http.get(f"/admin/grants/{grant_id}?book=1")
    assert refused.status_code == 200 and "Too many BookStack reads" in refused.text
    assert not requested(fake_bookstack, "/api/books/1")


async def test_the_editor_reads_nothing_until_asked_to_browse(
    ui: UiClient, fake_bookstack: FakeBookStack
) -> None:
    await signed_in(ui)
    grant_id = await new_grant(ui)
    page = await ui.http.get(f"/admin/grants/{grant_id}")
    assert f'href="/admin/grants/{grant_id}?browse=1#browse"' in page.text
    assert not fake_bookstack.requests


@pytest.mark.parametrize(
    "query",
    [
        "book=1&chapter=2",
        "book=0",
        "book=x",
        "offset=-1&browse=1",
        "book=1&offset=100",
        "browse=1&offset=150",
    ],
)
async def test_a_bad_level_is_400(ui: UiClient, query: str) -> None:
    await signed_in(ui)
    grant_id = await new_grant(ui)
    assert (await ui.http.get(f"/admin/grants/{grant_id}?{query}")).status_code == 400


async def test_browsing_changes_nothing(ui: UiClient, fake_bookstack: FakeBookStack) -> None:
    await signed_in(ui, allowance="book:1=r")
    fake_bookstack.add("GET", "/api/books/1", HANDBOOK)
    grant_id = await new_grant(ui)
    before = await ui.store.grant(grant_id)
    await ui.http.get(f"/admin/grants/{grant_id}?book=1")
    assert await ui.store.grant(grant_id) == before


async def test_add_from_a_level_returns_to_it(ui: UiClient, fake_bookstack: FakeBookStack) -> None:
    await signed_in(ui, allowance="book:1=r")
    fake_bookstack.add("GET", "/api/books/1", HANDBOOK)
    fake_bookstack.add(
        "GET", "/api/pages/5", {"id": 5, "book_id": 1, "chapter_id": 0, "name": "Intro"}
    )
    grant_id = await new_grant(ui)
    form = {"kind": "page", "id": "5", "version": await version(ui, grant_id), "at": "book=1"}
    added = await ui.post(
        f"/admin/grants/{grant_id}/add", form, from_page=f"/admin/grants/{grant_id}"
    )
    assert added.status_code == 303
    assert added.headers["location"] == f"/admin/grants/{grant_id}?book=1#browse"
    grant = await ui.store.grant(grant_id)
    assert grant is not None and [str(e) for e in grant.entries] == ["page:5=r"]


@pytest.mark.parametrize("at", ["https://evil.example/", "book=1&chapter=2", "//evil", "book=0"])
async def test_add_ignores_a_bad_return_level(
    ui: UiClient, fake_bookstack: FakeBookStack, at: str
) -> None:
    await signed_in(ui, allowance="book:1=r")
    fake_bookstack.add("GET", "/api/books/1", HANDBOOK)
    grant_id = await new_grant(ui)
    form = {"kind": "book", "id": "1", "version": await version(ui, grant_id), "at": at}
    added = await ui.post(
        f"/admin/grants/{grant_id}/add", form, from_page=f"/admin/grants/{grant_id}"
    )
    assert added.headers["location"] == f"/admin/grants/{grant_id}"


async def test_rows_already_in_the_grant_have_no_add_button(
    ui: UiClient, fake_bookstack: FakeBookStack
) -> None:
    await signed_in(ui, allowance="book:1=r")
    fake_bookstack.add("GET", "/api/books/1", HANDBOOK)
    fake_bookstack.add(
        "GET", "/api/pages/5", {"id": 5, "book_id": 1, "chapter_id": 0, "name": "Intro"}
    )
    grant_id = await new_grant(ui)
    form = {"kind": "page", "id": "5", "version": await version(ui, grant_id)}
    await ui.post(f"/admin/grants/{grant_id}/add", form, from_page=f"/admin/grants/{grant_id}")
    page = await ui.http.get(f"/admin/grants/{grant_id}?book=1")
    assert 'aria-label="Add page 5"' not in page.text
    assert 'aria-label="Add page 6"' in page.text
