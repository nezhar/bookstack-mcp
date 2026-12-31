"""The editors' search: `ui.search` through a picker scope, and the search panel on the real
HTTP app, with BookStack reads through `fake_bookstack`."""

from __future__ import annotations

import html
import re
from typing import Any
from urllib.parse import parse_qs

import httpx2
import pytest

from bookstack_mcp.accounts.throttle import ReadLimit
from bookstack_mcp.client import BookStackClient
from bookstack_mcp.client.http import MAX_COUNT
from bookstack_mcp.config import parse_grant
from bookstack_mcp.scope import Scope
from bookstack_mcp.ui.search import Search, SearchPage, parse_search, search_items
from bookstack_mcp.ui.tree import SCAN_REQUESTS, Reads

from .conftest import FakeBookStack
from .http_helpers import jwks_client, jwks_requests, realm_key  # noqa: F401 - fixtures by name
from .test_ui_grants import PASSWORD, new_grant, signed_in, version
from .test_ui_tree import as_user, requested
from .ui_helpers import UiClient, make_user, ui  # noqa: F401 - fixtures by name

SECRET = "Salaries"  # noqa: S105 - an item name that must not leak


def row(item_id: int, name: str, day: int = 1, **fields: Any) -> dict[str, Any]:
    return {
        "id": item_id,
        "name": name,
        "created_at": f"2026-01-{day:02}T08:00:00.000000Z",
        "updated_at": f"2026-02-{29 - day:02}T08:00:00.000000Z",
        **fields,
    }


def listing(rows: list[dict[str, Any]]) -> Any:
    """A list endpoint: the name filter, one sort field, `offset` and `count`, with a total
    that counts every match."""

    def answer(request: httpx2.Request) -> dict[str, Any]:
        params = request.url.params
        term = params.get("filter[name:like]", "%%")[1:-1].replace("\\", "").casefold()
        field = params.get("sort", "name")
        found = [r for r in rows if term in r["name"].casefold()]
        found.sort(key=lambda r: r[field.lstrip("-")], reverse=field.startswith("-"))
        offset, count = int(params["offset"]), int(params["count"])
        return {"data": found[offset : offset + count], "total": len(found)}

    return answer


@pytest.fixture
def wiki(fake_bookstack: FakeBookStack) -> FakeBookStack:
    """Shelf 3 (book 1) and shelf 4; books 1 and 2; a chapter and pages in each."""
    lists = {
        "shelves": [row(3, "Pay shelf", 1), row(4, f"Pay {SECRET} shelf", 2)],
        "books": [row(1, "Handbook", 3), row(2, f"Pay {SECRET}", 4)],
        "chapters": [
            row(7, "Pay chapter", 5, book_id=1),
            row(8, f"Pay {SECRET} chapter", 6, book_id=2),
        ],
        "pages": [
            row(5, "pay grid", 7, book_id=1, chapter_id=7),
            row(6, "Payroll", 8, book_id=1, chapter_id=0),
            row(9, "Pay in book two", 9, book_id=2, chapter_id=0),
            row(10, "Pay draft", 10, book_id=1, chapter_id=0, draft=True),
            row(11, "Intro", 11, book_id=1, chapter_id=0),
        ],
    }
    for name, rows in lists.items():
        fake_bookstack.add("GET", f"/api/{name}", listing(rows))
    fake_bookstack.add("GET", "/api/shelves/3", {"id": 3, "books": [{"id": 1}]})
    return fake_bookstack


def ids(page: SearchPage) -> list[str]:
    return [f"{found.row.kind}:{found.row.id}" for found in page.rows]


async def run(client: BookStackClient, scope: Scope, **search: Any) -> SearchPage:
    return await search_items(scope, Search(**search), Reads(client))


# -- parse_search ----------------------------------------------------------------------


def test_the_empty_form_has_the_defaults() -> None:
    assert parse_search({"browse": ["1"]}) is None
    search = parse_search({"search": ["1"]})
    assert search == Search()
    assert search is not None
    assert (search.sort, search.then, search.show) == ("type", "name", 10)
    assert search.kinds == ("shelf", "book", "chapter", "page")


def test_a_query_string_reads_back_as_the_same_search() -> None:
    search = Search(
        term="50% & <b>ü#?",
        kinds=("book", "page"),
        sort="updated",
        descending=True,
        then="created",
        then_descending=True,
        show=25,
        page=3,
    )
    assert parse_search(parse_qs(search.query)) == search


@pytest.mark.parametrize(
    "bad",
    [
        {"type": ["comment"]},
        {"sort": ["priority"]},
        {"sort": ["name", "type"]},
        {"dir": ["up"]},
        {"then": ["-name"]},
        {"then_dir": [""]},
        {"show": ["1000"]},
        {"page": ["0"]},
        {"page": ["-1"]},
        {"page": ["²"]},
        {"page": ["99999"]},
        {"q": ["x" * 101]},
        {"q": ["a\0"]},
        {"q": ["a", "b"]},
        {"book": ["1"]},
    ],
)
def test_a_value_the_form_does_not_offer_is_refused(bad: dict[str, list[str]]) -> None:
    with pytest.raises(ValueError):
        parse_search({"search": ["1"], **bad})


# -- search_items ----------------------------------------------------------------------


async def test_finds_every_type_by_a_part_of_the_name(
    bookstack_client: BookStackClient, wiki: FakeBookStack
) -> None:
    page = await run(bookstack_client, Scope(None, bookstack_client), term="pay")
    assert ids(page) == [
        *("shelf:4", "shelf:3"),
        *("book:2", "chapter:7", "chapter:8"),
        *("page:5", "page:9", "page:6"),  # by name in any letter case; no draft
    ]
    assert page.count == 8 and page.notes == [] and page.next is None and page.previous is None
    sent = requested(wiki, "/api/pages")[0].url.params
    assert sent["filter[name:like]"] == "%pay%" and sent["filter[draft]"] == "0"
    assert sent["count"] == str(MAX_COUNT)


async def test_the_term_is_no_pattern(
    bookstack_client: BookStackClient, wiki: FakeBookStack
) -> None:
    await run(bookstack_client, Scope(None, bookstack_client), term="5%_", kinds=("book",))
    assert requested(wiki, "/api/books")[0].url.params["filter[name:like]"] == r"%5\%\_%"


async def test_only_the_ticked_types_are_read(
    bookstack_client: BookStackClient, wiki: FakeBookStack
) -> None:
    page = await run(bookstack_client, Scope(None, bookstack_client), kinds=("shelf",))
    assert ids(page) == ["shelf:4", "shelf:3"]
    assert {r.url.path for r in wiki.requests} == {"/api/shelves"}


@pytest.mark.parametrize(
    ("keys", "expected", "sent"),
    [
        ({"sort": "name"}, ["book:1", "page:11", "page:5", "page:9", "book:2", "page:6"], "name"),
        (
            {"sort": "type", "descending": True, "then": "name", "then_descending": True},
            ["page:6", "page:9", "page:5", "page:11", "book:2", "book:1"],
            "-name",
        ),
        (
            {"sort": "type", "then": "created", "then_descending": True},
            ["book:2", "book:1", "page:11", "page:9", "page:6", "page:5"],
            "-created_at",
        ),
        (
            {"sort": "updated"},
            ["page:11", "page:9", "page:6", "page:5", "book:2", "book:1"],
            "updated_at",
        ),
    ],
)
async def test_sorts_by_two_keys(
    bookstack_client: BookStackClient,
    wiki: FakeBookStack,
    keys: dict[str, Any],
    expected: list[str],
    sent: str,
) -> None:
    scope = Scope(None, bookstack_client)
    page = await run(bookstack_client, scope, kinds=("book", "page"), **keys)
    assert ids(page) == expected
    assert requested(wiki, "/api/pages")[0].url.params["sort"] == sent


async def test_the_second_key_orders_what_the_first_leaves_equal(
    bookstack_client: BookStackClient, fake_bookstack: FakeBookStack
) -> None:
    rows = [row(1, "Same", 1), row(2, "Same", 3), row(3, "Other", 2)]
    fake_bookstack.add("GET", "/api/books", listing(rows))
    scope = Scope(None, bookstack_client)
    keys: dict[str, Any] = {"kinds": ("book",), "sort": "name", "then": "created"}
    assert ids(await run(bookstack_client, scope, **keys)) == ["book:3", "book:1", "book:2"]
    page = await run(bookstack_client, scope, **keys, then_descending=True)
    assert ids(page) == ["book:3", "book:2", "book:1"]


async def test_shows_ten_a_page_and_pages_on(
    bookstack_client: BookStackClient, fake_bookstack: FakeBookStack
) -> None:
    rows = [row(n, f"Book {n:02}") for n in range(1, 24)]
    fake_bookstack.add("GET", "/api/books", listing(rows))
    scope = Scope(None, bookstack_client)
    first = await run(bookstack_client, scope, kinds=("book",))
    assert ids(first) == [f"book:{n}" for n in range(1, 11)]
    assert first.count == 23 and first.previous is None and first.next is not None
    following = parse_search(parse_qs(first.next))
    assert following is not None and following.page == 2
    last = await run(bookstack_client, scope, kinds=("book",), page=9)  # past the end
    assert ids(last) == ["book:21", "book:22", "book:23"]
    assert last.search.page == 3 and last.first == 21 and last.next is None
    assert len((await run(bookstack_client, scope, kinds=("book",), show=25)).rows) == 23


async def test_hidden_items_are_neither_shown_nor_counted(
    bookstack_client: BookStackClient, wiki: FakeBookStack
) -> None:
    page = await run(bookstack_client, as_user(bookstack_client, "shelf:3=ru"), term="pay")
    assert ids(page) == ["shelf:3", "chapter:7", "page:5", "page:6"]
    assert [found.row.rights for found in page.rows] == ["ru"] * 4
    assert page.count == 4 and SECRET not in repr(page) and "book two" not in repr(page)
    assert [found.book for found in page.rows] == ["", "Handbook", "Handbook", "Handbook"]


async def test_carve_outs_stay_hidden(
    bookstack_client: BookStackClient, wiki: FakeBookStack
) -> None:
    scope = as_user(bookstack_client, "book:1=r,chapter:7=,page:6=")
    page = await run(bookstack_client, scope, term="pay")
    assert ids(page) == [] and page.count == 0


async def test_an_item_with_its_own_entry_does_not_name_its_hidden_book(
    bookstack_client: BookStackClient, wiki: FakeBookStack
) -> None:
    page = await run(bookstack_client, as_user(bookstack_client, "page:9=r"), term="pay")
    assert ids(page) == ["page:9"]
    assert page.rows[0].book_id is None and page.rows[0].book == ""
    assert SECRET not in repr(page)
    # No shelf or book is readable: their lists are not read, not even for the book's name.
    assert not requested(wiki, "/api/shelves") and not requested(wiki, "/api/books")


async def test_a_page_row_without_its_chapter_is_left_out_under_item_entries(
    bookstack_client: BookStackClient, fake_bookstack: FakeBookStack
) -> None:
    fake_bookstack.add("GET", "/api/pages", listing([row(5, "Grid", book_id=1)]))
    scope = as_user(bookstack_client, "book:1=r,chapter:7=")
    assert ids(await run(bookstack_client, scope, kinds=("page",))) == []


async def test_a_long_list_is_cut_with_a_note_and_no_total(
    bookstack_client: BookStackClient, fake_bookstack: FakeBookStack
) -> None:
    rows = [row(n, f"Book {n:05}") for n in range(1, SCAN_REQUESTS * MAX_COUNT + 78)]
    fake_bookstack.add("GET", "/api/books", listing(rows))
    scope = Scope(None, bookstack_client)
    page = await run(bookstack_client, scope, kinds=("book",), sort="name", descending=True)
    assert len(requested(fake_bookstack, "/api/books")) == SCAN_REQUESTS
    assert ids(page)[0] == f"book:{len(rows)}"  # read from the end the sort asks for
    assert "incomplete" in page.notes[0] and "2000 matching books" in page.notes[0]
    assert str(len(rows)) not in page.notes[0] and page.count == 2000


# -- the search panel ------------------------------------------------------------------


def returns_to(page: httpx2.Response) -> str:
    found = re.search(r'name="at" value="([^"]+)"', page.text)
    assert found, page.text
    return html.unescape(found.group(1))


async def test_the_editor_searches_and_an_add_returns_to_the_search(
    ui: UiClient, wiki: FakeBookStack
) -> None:
    await signed_in(ui, allowance="shelf:3=rcu")
    wiki.add("GET", "/api/pages/5", {"id": 5, "book_id": 1, "chapter_id": 7, "name": "pay grid"})
    grant_id = await new_grant(ui)
    path = f"/admin/grants/{grant_id}"
    page = await ui.http.get(f"{path}?search=1&q=pay&type=page&type=chapter&sort=updated&dir=desc")
    assert page.status_code == 200
    assert "pay grid" in page.text and "Handbook" in page.text and "1 to 3 of 3" in page.text
    assert SECRET not in page.text and "Pay shelf" not in page.text
    assert "2026-02-22" in page.text  # the date it sorts by
    assert 'name="q" value="pay"' in page.text
    assert 'value="shelf">' in page.text and 'value="page" checked>' in page.text

    at = returns_to(page)
    form = {"kind": "page", "id": "5", "version": await version(ui, grant_id), "at": at}
    added = await ui.post(f"{path}/add", form, from_page=path)
    assert added.status_code == 303 and added.headers["location"] == f"{path}?{at}#search"
    again = await ui.http.get(f"{path}?{at}")
    assert 'aria-label="Add page 5"' not in again.text
    assert 'aria-label="Add page 6"' in again.text


async def test_the_allowance_editor_searches_too(ui: UiClient, wiki: FakeBookStack) -> None:
    await make_user(ui.store, "root", PASSWORD, role="admin")
    bob = await make_user(ui.store, "bob", PASSWORD)
    await ui.login("root", PASSWORD)
    path = f"/admin/users/{bob.id}/allowance"
    page = await ui.http.get(f"{path}?search=1&q=hand")
    assert "Handbook" in page.text and f'action="{path}#search"' in page.text
    wiki.add("GET", "/api/books/1", {"id": 1, "name": "Handbook", "contents": []})
    form = {"kind": "book", "id": "1", "version": "0", "at": returns_to(page)}
    added = await ui.post(f"{path}/add", form, from_page=path)
    assert added.headers["location"] == f"{path}?{returns_to(page)}#search"


async def test_the_term_and_the_names_are_escaped(
    ui: UiClient, fake_bookstack: FakeBookStack
) -> None:
    await signed_in(ui, allowance="book:1=r")
    evil = '"><script>alert(1)</script>'
    fake_bookstack.add("GET", "/api/books", listing([row(1, evil)]))
    grant_id = await new_grant(ui)
    query = Search(term=evil, kinds=("book",)).query
    page = await ui.http.get(f"/admin/grants/{grant_id}?{query}")
    assert "1 to 1 of 1" in page.text and "<script" not in page.text


@pytest.mark.parametrize("query", ["search=1&type=x", "search=1&book=1", "search=1&show=7"])
async def test_a_bad_search_is_400_and_returns_nowhere(
    ui: UiClient, fake_bookstack: FakeBookStack, query: str
) -> None:
    await signed_in(ui, allowance="book:1=r")
    fake_bookstack.add("GET", "/api/books/1", {"id": 1, "name": "Handbook", "contents": []})
    grant_id = await new_grant(ui)
    path = f"/admin/grants/{grant_id}"
    assert (await ui.http.get(f"{path}?{query}")).status_code == 400
    form = {"kind": "book", "id": "1", "version": await version(ui, grant_id), "at": query}
    added = await ui.post(f"{path}/add", form, from_page=path)
    assert added.headers["location"] == path


async def test_searching_counts_against_the_read_limit(ui: UiClient, wiki: FakeBookStack) -> None:
    ui.app.reads = ReadLimit(per_window=2)
    await signed_in(ui, allowance="book:1=r")
    grant_id = await new_grant(ui)
    page = await ui.http.get(f"/admin/grants/{grant_id}?search=1&q=pay")
    assert page.status_code == 200 and "Too many BookStack reads" in page.text
    assert 'name="q" value="pay"' in page.text  # the search is kept, to try again
    assert len(wiki.requests) == 2


async def test_the_search_is_not_logged(
    ui: UiClient, wiki: FakeBookStack, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("DEBUG", logger="bookstack_mcp")
    await signed_in(ui, allowance="book:1=r")
    grant_id = await new_grant(ui)
    await ui.http.get(f"/admin/grants/{grant_id}?search=1&q=payroll")
    assert caplog.records
    assert "payroll" not in " ".join(str(vars(r)) for r in caplog.records).casefold()


async def test_the_editor_says_that_an_items_own_rights_decide(
    ui: UiClient, fake_bookstack: FakeBookStack
) -> None:
    hint = "An item listed here has its own rights only"
    user = await signed_in(ui)
    grant = await ui.store.create_grant(user.id, "both")
    for text, shown in (("shelf:3=rc", False), ("shelf:3=rc,book:1=r", True)):
        now = await ui.store.grant(grant.id)
        assert now is not None
        await ui.store.set_grant_entries(grant.id, parse_grant(text), {}, version=now.version)
        page = await ui.http.get(f"/admin/grants/{grant.id}")
        assert (hint in page.text) is shown
