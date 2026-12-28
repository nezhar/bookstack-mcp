"""BOOKSTACK_MCP_GRANT: parsing the setting, rights and grant entries (BOOKSTACK_MCP_SCOPE's
too), and how chapter and page entries decide."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import httpx2
import pytest
from pydantic import ValidationError

from bookstack_mcp.client import BookStackClient, BookStackNotFound, RetryPolicy
from bookstack_mcp.config import (
    LADDER,
    ConfigError,
    GrantEntry,
    Settings,
    format_rights,
    parse_grant,
    parse_scope,
)
from bookstack_mcp.scope import Scope, ScopeError


def grant(kind: str, item_id: int, rights: str) -> GrantEntry:
    return GrantEntry.model_validate({"kind": kind, "id": item_id, "rights": set(rights)})


def test_ladder_maps_modes_to_rights() -> None:
    assert format_rights(LADDER["read"]) == "r"
    assert format_rights(LADDER["write"]) == "rcu"
    assert format_rights(LADDER["delete"]) == "rcud"


def test_rights_print_in_fixed_order() -> None:
    assert format_rights(frozenset({"d", "r", "u"})) == "rud"
    assert format_rights(frozenset()) == ""


def test_write_rights_imply_read() -> None:
    assert grant("book", 1, "cu").rights == frozenset({"r", "c", "u"})


def test_empty_rights_stay_empty() -> None:
    assert grant("page", 4, "").rights == frozenset()


def test_entries_print_as_kind_id_rights() -> None:
    assert str(grant("chapter", 7, "ur")) == "chapter:7=ru"
    assert str(grant("page", 42, "")) == "page:42="


def test_create_on_a_page_is_refused() -> None:
    with pytest.raises(ValidationError, match="nothing is created inside a page"):
        grant("page", 42, "rc")


def test_read_only_keeps_only_read() -> None:
    assert grant("shelf", 3, "rcud").read_only().rights == frozenset({"r"})
    assert grant("page", 3, "").read_only().rights == frozenset()


def test_parse_scope_gives_grant_entries() -> None:
    assert parse_scope("shelf:3=read,book:12=write,book:14=delete") == (
        grant("shelf", 3, "r"),
        grant("book", 12, "rcu"),
        grant("book", 14, "rcud"),
    )


def test_parse_grant_reads_every_kind() -> None:
    assert parse_grant("shelf:3=rcud, book:12=r,chapter:7=ucr,page:42=") == (
        grant("shelf", 3, "rcud"),
        grant("book", 12, "r"),
        grant("chapter", 7, "rcu"),
        grant("page", 42, ""),
    )


def test_parse_grant_ignores_case_spaces_and_empty_items() -> None:
    assert parse_grant(" Shelf : 3 = RD , ,book:012=u, PAGE:4 = ") == (
        grant("shelf", 3, "rd"),
        grant("book", 12, "ru"),
        grant("page", 4, ""),
    )


@pytest.mark.parametrize(
    ("raw", "message"),
    [
        ("", "must list at least one entry"),
        (" , ", "must list at least one entry"),
        ("book:12", "entry 1 is not of the form"),
        ("book:12=read", "entry 1 may only use the letters r, c, u and d"),
        ("book:x=r", "entry 1 is not of the form"),
        ("book:12=rx", "entry 1 may only use the letters r, c, u and d"),
        ("book:12=rr", "entry 1 names a right twice"),
        ("folder:1=r", "entry 1 must start with shelf, book, chapter or page"),
        ("book:0=r", "entry 1 needs an id that is a whole number from 1 up"),
        ("book:" + "9" * 19 + "=r", "entry 1 needs an id"),
        ("page:4=rc", "entry 1: c is not allowed on a page"),
        ("book:1=r,book:01=u", "entries 1 and 2 name the same book"),
        ("page:1=r,book:1=u", None),
    ],
)
def test_parse_grant_refuses(raw: str, message: str | None) -> None:
    if message is None:
        assert len(parse_grant(raw)) == 2
        return
    with pytest.raises(ValueError, match=message):
        parse_grant(raw)


def test_parse_grant_lists_every_problem_without_values() -> None:
    with pytest.raises(ValueError) as info:
        parse_grant("book:4242=r,nope,page:4243=rc")
    assert str(info.value) == (
        "entry 2 is not of the form <shelf|book|chapter|page>:<id>=<rights>, rights from r, c, "
        "u, d (empty hides it); entry 3: c is not allowed on a page, as nothing is created inside "
        "one"
    )


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    for name in list(os.environ):
        if name.upper().startswith("BOOKSTACK_"):
            monkeypatch.delenv(name)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("BOOKSTACK_URL", "https://docs.example.com")
    monkeypatch.setenv("BOOKSTACK_TOKEN_ID", "id")
    monkeypatch.setenv("BOOKSTACK_TOKEN_SECRET", "secret")


def refused() -> str:
    with pytest.raises(ConfigError) as info:
        Settings.load()
    return str(info.value)


@pytest.mark.usefixtures("env")
def test_grant_setting_is_unset_by_default() -> None:
    settings = Settings.load()
    assert (settings.grant, settings.access_entries) == (None, None)


@pytest.mark.usefixtures("env")
def test_grant_setting_is_parsed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BOOKSTACK_MCP_GRANT", "book:12=r,page:42=")
    settings = Settings.load()
    assert settings.grant == (grant("book", 12, "r"), grant("page", 42, ""))
    assert settings.access_entries == settings.grant


@pytest.mark.usefixtures("env")
def test_invalid_grant_stops_startup_without_its_value(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BOOKSTACK_MCP_GRANT", "book:4242=r,page:4243=rc")
    message = refused()
    assert message == (
        "invalid configuration: BOOKSTACK_MCP_GRANT: entry 2: c is not allowed on a page, as "
        "nothing is created inside one"
    )
    assert "4243" not in message


@pytest.mark.usefixtures("env")
def test_grant_and_scope_together_stop_startup(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BOOKSTACK_MCP_GRANT", "book:1=r")
    monkeypatch.setenv("BOOKSTACK_MCP_SCOPE", "book:1=read")
    assert refused() == (
        "invalid configuration: set BOOKSTACK_MCP_GRANT or BOOKSTACK_MCP_SCOPE, not both: "
        "BOOKSTACK_MCP_SCOPE is a shorthand for shelf and book entries of BOOKSTACK_MCP_GRANT"
    )


@pytest.mark.usefixtures("env")
def test_scope_in_the_environment_and_grant_in_the_env_file_stop_startup(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    (tmp_path / "grant.env").write_text("BOOKSTACK_MCP_GRANT=page:42=\n", encoding="utf-8")
    monkeypatch.setenv("BOOKSTACK_MCP_ENV_FILE", str(tmp_path / "grant.env"))
    monkeypatch.setenv("BOOKSTACK_MCP_SCOPE", "book:1=read")
    assert refused().startswith(
        "invalid configuration: set BOOKSTACK_MCP_GRANT or BOOKSTACK_MCP_SCOPE, not both"
    )


BLANK_GRANT_REFUSED = (
    "invalid configuration: BOOKSTACK_MCP_GRANT: must list at least one entry of the form "
    "<shelf|book|chapter|page>:<id>=<rights>, rights from r, c, u, d (empty hides it); for no "
    "limit (everything the API token's user can reach), unset the variable instead of leaving "
    "it empty"
)


@pytest.mark.usefixtures("env")
@pytest.mark.parametrize("blank", ["", " ", "\t"])
def test_blank_grant_stops_startup(monkeypatch: pytest.MonkeyPatch, blank: str) -> None:
    # As `BOOKSTACK_MCP_GRANT=${VAR}` in a Compose file gives it with VAR unset.
    monkeypatch.setenv("BOOKSTACK_MCP_GRANT", blank)
    assert refused() == BLANK_GRANT_REFUSED


@pytest.mark.usefixtures("env")
@pytest.mark.parametrize("line", ["BOOKSTACK_MCP_GRANT=", "bookstack_mcp_grant= "])
def test_blank_grant_in_the_env_file_stops_startup(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, line: str
) -> None:
    (tmp_path / "grant.env").write_text(f"{line}\n", encoding="utf-8")
    monkeypatch.setenv("BOOKSTACK_MCP_ENV_FILE", "grant.env")
    assert refused() == BLANK_GRANT_REFUSED


@pytest.mark.usefixtures("env")
def test_blank_grant_and_scope_name_both(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BOOKSTACK_MCP_GRANT", "")
    monkeypatch.setenv("BOOKSTACK_MCP_SCOPE", "")
    message = refused()
    assert "BOOKSTACK_MCP_GRANT: must list" in message
    assert "BOOKSTACK_MCP_SCOPE: must list" in message


@pytest.mark.usefixtures("env")
def test_grant_from_the_named_env_file(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    (tmp_path / "grant.env").write_text("BOOKSTACK_MCP_GRANT=chapter:7=ru\n", encoding="utf-8")
    monkeypatch.setenv("BOOKSTACK_MCP_ENV_FILE", "grant.env")
    assert Settings.load().grant == (grant("chapter", 7, "ru"),)


@pytest.mark.usefixtures("env")
@pytest.mark.parametrize("line", ["BOOKSTACK_MCP_GRANT=", "BOOKSTACK_MCP_GRANT=book:1=r"])
def test_grant_in_an_unnamed_env_file_stops_startup_unread(tmp_path: Path, line: str) -> None:
    (tmp_path / ".env").write_text(f"{line}\n", encoding="utf-8")
    assert refused().startswith(
        f"invalid configuration: {tmp_path / '.env'} sets BOOKSTACK_MCP_GRANT, which the "
        "environment leaves unset, but was not read"
    )


@pytest.mark.usefixtures("env")
def test_access_entries_prefers_the_set_variable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BOOKSTACK_MCP_SCOPE", "book:1=write")
    settings = Settings.load()
    assert [str(e) for e in settings.access_entries or ()] == ["book:1=rcu"]


BASE_URL = "https://docs.example.com"


def make_scope(
    entries: list[GrantEntry],
    shelves: dict[int, list[int]] | None = None,
    requests: list[str] | None = None,
) -> Scope:
    shelves = shelves or {}

    def handler(request: httpx2.Request) -> httpx2.Response:
        if requests is not None:
            requests.append(request.url.path)
        shelf_id = int(request.url.path.rsplit("/", 1)[1])
        books = [{"id": b} for b in shelves.get(shelf_id, [])]
        return httpx2.Response(200, json={"id": shelf_id, "books": books})

    client = BookStackClient(
        BASE_URL, "id", "secret", transport=httpx2.MockTransport(handler), retry=RetryPolicy(0)
    )
    return Scope(entries, client)


def page(page_id: int, book_id: int, chapter_id: int = 0) -> dict[str, Any]:
    return {"id": page_id, "book_id": book_id, "chapter_id": chapter_id}


async def test_page_entry_beats_its_book() -> None:
    scope = make_scope([grant("book", 12, "rcud"), grant("page", 42, "r")])
    assert await scope.item_rights("page", page(42, 12)) == frozenset({"r"})
    assert await scope.item_rights("page", page(43, 12)) == frozenset({"r", "c", "u", "d"})


async def test_chapter_entry_beats_book_for_its_pages() -> None:
    scope = make_scope([grant("book", 12, "r"), grant("chapter", 7, "ru")])
    assert await scope.item_rights("page", page(42, 12, chapter_id=7)) == frozenset({"r", "u"})
    assert await scope.item_rights("chapter", {"id": 7, "book_id": 12}) == frozenset({"r", "u"})
    assert await scope.item_rights("page", page(43, 12)) == frozenset({"r"})


async def test_page_entry_beats_its_chapter() -> None:
    scope = make_scope([grant("chapter", 7, "rcud"), grant("page", 42, "")])
    assert await scope.item_rights("page", page(42, 12, chapter_id=7)) == frozenset()


async def test_shelf_reaches_pages_through_their_book() -> None:
    scope = make_scope([grant("shelf", 3, "ru")], shelves={3: [12]})
    assert await scope.item_rights("page", page(42, 12)) == frozenset({"r", "u"})


async def test_page_alone_in_an_ungranted_book() -> None:
    scope = make_scope([grant("page", 42, "ru")])
    assert await scope.item_rights("page", page(42, 99)) == frozenset({"r", "u"})
    assert await scope.item_rights("page", page(43, 99)) is None


async def test_carved_out_page_looks_missing() -> None:
    scope = make_scope([grant("book", 12, "rcu"), grant("page", 42, "")])
    with pytest.raises(BookStackNotFound, match=r"Page not found\."):
        await scope.require_item("page", page(42, 12))


async def test_read_only_page_in_a_writable_book_refuses_update() -> None:
    scope = make_scope([grant("book", 12, "rcu"), grant("page", 42, "r")])
    with pytest.raises(ScopeError, match=r"Page 42 does not allow update.*page:42=ru"):
        await scope.require_item("page", page(42, 12), need="u")


async def test_require_item_via_names_the_missing_kind() -> None:
    scope = make_scope([grant("page", 42, "")])
    with pytest.raises(BookStackNotFound, match="could not be found"):
        await scope.require_item("page", page(42, 12), via="attachment")


async def test_has_item_entries() -> None:
    assert not make_scope([grant("book", 1, "r")]).has_item_entries
    assert make_scope([grant("chapter", 1, "r")]).has_item_entries
    assert make_scope([grant("page", 1, "")]).has_item_entries


async def test_rights_from_the_book_name_the_book_when_refusing() -> None:
    scope = make_scope([grant("book", 12, "r"), grant("page", 7, "ru")])
    with pytest.raises(ScopeError, match=r"Book 12 does not allow update.*book:12=ru"):
        await scope.require_item("page", page(42, 12), need="u")


async def test_chapter_entry_is_named_when_it_decides() -> None:
    scope = make_scope([grant("book", 12, "rcu"), grant("chapter", 7, "r")])
    with pytest.raises(ScopeError, match=r"Chapter 7 does not allow update.*chapter:7=ru"):
        await scope.require_item("page", page(43, 12, chapter_id=7), need="u")
    with pytest.raises(ScopeError, match=r"Chapter 7 does not allow update.*chapter:7=ru"):
        await scope.require_item("chapter", {"id": 7, "book_id": 12}, need="u")


async def test_fresh_delete_reads_no_shelf_when_an_item_entry_decides() -> None:
    gets: list[str] = []
    entries = [grant("shelf", 3, "rcud"), grant("page", 42, "rd"), grant("chapter", 7, "rd")]
    scope = make_scope(entries, shelves={3: [12]}, requests=gets)
    await scope.refresh()
    gets.clear()
    await scope.require_item("page", page(42, 12), need="d", fresh=True)
    await scope.require_item("page", page(43, 12, chapter_id=7), need="d", fresh=True)
    await scope.require_item("chapter", {"id": 7, "book_id": 12}, need="d", fresh=True)
    assert gets == []


async def test_fresh_delete_reads_the_shelf_when_the_shelf_decides() -> None:
    gets: list[str] = []
    scope = make_scope([grant("shelf", 3, "rcud")], shelves={3: [12]}, requests=gets)
    await scope.refresh()
    gets.clear()
    await scope.require_item("page", page(43, 12), need="d", fresh=True)
    assert gets == ["/api/shelves/3"]


async def test_row_readable_resolves_pages_chapters_books() -> None:
    scope = make_scope(
        [
            grant("book", 12, "r"),
            grant("chapter", 7, ""),
            grant("page", 44, ""),
            grant("page", 50, "r"),
        ]
    )
    books = await scope.book_rights_map()
    assert scope.row_readable("page", page(42, 12), books)
    assert not scope.row_readable("page", page(43, 12, chapter_id=7), books)
    assert not scope.row_readable("page", page(44, 12), books)
    assert scope.row_readable("page", page(50, 99), books)
    assert not scope.row_readable("chapter", {"id": 7, "book_id": 12}, books)
    assert scope.row_readable("book", {"id": 12}, books)


async def test_page_row_without_chapter_id_fails_closed_when_chapters_have_entries() -> None:
    scope = make_scope([grant("book", 12, "r"), grant("chapter", 7, "")])
    books = await scope.book_rights_map()
    assert not scope.row_readable("page", {"id": 42, "book_id": 12}, books)


async def test_search_hits_use_their_type() -> None:
    scope = make_scope([grant("book", 12, "r"), grant("page", 42, "")])
    books = await scope.book_rights_map()
    hit = {"type": "page", "id": 42, "book_id": 12, "chapter_id": 0}
    assert not scope.search_hit_in_scope(hit, books)
    assert scope.search_hit_in_scope({"type": "book", "id": 12}, books)


async def test_search_hit_without_chapter_id_is_at_the_top_of_its_book() -> None:
    """BookStack's search leaves out fields that are null (`ApiEntityListFormatter`)."""
    scope = make_scope([grant("book", 12, "r"), grant("chapter", 7, "")])
    books = await scope.book_rights_map()
    hit = {"type": "page", "id": 42, "book_id": 12}
    assert scope.search_hit_in_scope(hit, books)
    assert not scope.search_hit_in_scope({**hit, "chapter_id": 7}, books)
    assert not scope.search_hit_in_scope({**hit, "book_id": 13}, books)
    # Never seen from BookStack: in a chapter, but without its id.
    assert not scope.search_hit_in_scope({**hit, "chapter": {"id": 7}}, books)


async def test_carved_out_book_is_not_readable() -> None:
    scope = make_scope([grant("shelf", 3, "r"), grant("book", 12, "")], shelves={3: [12, 13]})
    assert await scope.readable_books() == frozenset({13})


async def test_move_of_a_read_only_page_into_a_writable_book_keeps_its_entry() -> None:
    # The page's own entry decides before and after: no widening, but it lacks u.
    scope = make_scope([grant("book", 12, "rcu"), grant("book", 13, "rcu"), grant("page", 42, "r")])
    with pytest.raises(ScopeError, match="Page 42 does not allow update"):
        await scope.require_move_item("page", page(42, 12), to_book=13, to_chapter=None)


async def test_move_out_of_a_narrow_chapter_into_a_wider_book_is_refused() -> None:
    scope = make_scope(
        [grant("book", 12, "rcud"), grant("chapter", 7, "rcu"), grant("book", 13, "rcud")]
    )
    with pytest.raises(ScopeError, match="allows d more"):
        await scope.require_move_item(
            "page", page(42, 12, chapter_id=7), to_book=13, to_chapter=None
        )


async def test_move_between_write_books_is_allowed() -> None:
    scope = make_scope([grant("book", 12, "rcu"), grant("book", 13, "rcu")])
    await scope.require_move_item("page", page(42, 12), to_book=13, to_chapter=None)


async def test_move_into_a_chapter_needs_create_there() -> None:
    scope = make_scope([grant("book", 12, "rcu"), grant("chapter", 7, "ru")])
    with pytest.raises(ScopeError, match="does not allow create"):
        await scope.require_move_item(
            "page", page(42, 12), to_book=12, to_chapter={"id": 7, "book_id": 12}
        )


async def test_move_out_of_a_narrower_chapter_to_the_top_level_is_refused() -> None:
    scope = make_scope([grant("book", 12, "rcud"), grant("chapter", 7, "rcu")])
    with pytest.raises(ScopeError) as info:
        await scope.require_move_item(
            "page", page(42, 12, chapter_id=7), to_book=12, to_chapter=None
        )
    assert str(info.value) == (
        "Page 42 cannot move from chapter 7 in book 12 to book 12: the grant allows d more in "
        "book 12 than in chapter 7 in book 12. Nothing was written; copy the content into the "
        "new place instead, or ask the server's operator for an entry such as page:42=ru in "
        "BOOKSTACK_MCP_GRANT if moving should be allowed."
    )


async def test_move_into_a_wider_chapter_is_refused() -> None:
    scope = make_scope([grant("book", 12, "rcu"), grant("chapter", 8, "rcud")])
    with pytest.raises(ScopeError) as info:
        await scope.require_move_item(
            "page", page(42, 12), to_book=12, to_chapter={"id": 8, "book_id": 12}
        )
    assert str(info.value) == (
        "Page 42 cannot move from book 12 to chapter 8 in book 12: the grant allows d more in "
        "chapter 8 in book 12 than in book 12. Nothing was written; copy the content into the "
        "new place instead, or ask the server's operator for an entry such as page:42=ru in "
        "BOOKSTACK_MCP_GRANT if moving should be allowed."
    )


async def test_refused_chapter_move_suggests_the_chapters_own_entry() -> None:
    scope = make_scope([grant("book", 12, "rcu"), grant("book", 13, "rcud")])
    with pytest.raises(ScopeError, match=r"such as chapter:7=rcu in BOOKSTACK_MCP_GRANT"):
        await scope.require_move_item(
            "chapter", {"id": 7, "book_id": 12}, to_book=13, to_chapter=None
        )


def test_item_suggestion_under_the_scope_setting_says_to_replace_it() -> None:
    scope = Scope([grant("book", 12, "r")], None, variable="BOOKSTACK_MCP_SCOPE")  # type: ignore[arg-type]
    assert scope._suggest("page", 42, frozenset({"r", "u"})) == (
        "page:42=ru in BOOKSTACK_MCP_GRANT (in place of BOOKSTACK_MCP_SCOPE)"
    )
    assert (
        scope._suggest("book", 12, frozenset({"r", "u"})) == "book:12=write in BOOKSTACK_MCP_SCOPE"
    )


async def test_move_into_a_chapter_is_for_pages_only() -> None:
    scope = make_scope([grant("book", 12, "rcu")])
    with pytest.raises(ValueError, match="only a page"):
        await scope.require_move_item(
            "chapter", {"id": 7, "book_id": 12}, to_book=12, to_chapter={"id": 8}
        )


async def test_move_that_changes_nothing_checks_nothing() -> None:
    requests: list[str] = []
    scope = make_scope([grant("shelf", 3, "ru")], shelves={3: [12]}, requests=requests)
    await scope.require_move_item(
        "page", page(42, 12, chapter_id=7), to_book=12, to_chapter={"id": 7, "book_id": 12}
    )
    await scope.require_move_item("chapter", {"id": 7, "book_id": 12}, to_book=12, to_chapter=None)
    assert requests == []


async def test_same_book_chapter_change_with_item_entries_reads_the_shelves_again() -> None:
    requests: list[str] = []
    scope = make_scope(
        [grant("shelf", 3, "rcu"), grant("chapter", 7, "rcu")], shelves={3: [12]}, requests=requests
    )
    await scope.require_move_item(
        "page", page(42, 12), to_book=12, to_chapter={"id": 7, "book_id": 12}
    )
    assert requests == ["/api/shelves/3"]


async def test_contents_without_delete_block_the_container() -> None:
    scope = make_scope([grant("book", 12, "rcud"), grant("page", 42, "r")])
    contents = [page(41, 12), page(42, 12)]
    with pytest.raises(ScopeError, match="Book 12 cannot be deleted: page 42 inside"):
        await scope.require_contents("book", 12, contents, need="d")
    await scope.require_contents("book", 12, [page(41, 12)], need="d")


async def test_a_chapter_entry_without_delete_blocks_its_book() -> None:
    scope = make_scope([grant("book", 12, "rcud"), grant("chapter", 7, "rcu")])
    rows = [{"type": "chapter", "id": 7, "book_id": 12}, page(43, 12, 7)]
    with pytest.raises(ScopeError, match="Book 12 cannot be deleted: chapter 7 inside"):
        await scope.require_contents("book", 12, rows, need="d")
    with pytest.raises(ScopeError, match="Book 12 cannot be deleted: page 43 inside"):
        await scope.require_contents("book", 12, [page(43, 12, 7)], need="d")


async def test_a_hidden_chapter_does_not_hide_a_page_entry_without_delete() -> None:
    scope = make_scope([grant("book", 12, "rcud"), grant("chapter", 7, ""), grant("page", 43, "r")])
    rows = [{"type": "chapter", "id": 7, "book_id": 12}, page(43, 12, 7)]
    with pytest.raises(ScopeError, match="Book 12 cannot be deleted: page 43 inside") as info:
        await scope.require_contents("book", 12, rows, need="d")
    assert "delete the other items one by one" in str(info.value)
    assert "an entry such as page:43=rd in BOOKSTACK_MCP_GRANT" in str(info.value)


async def test_a_page_entry_with_delete_in_a_chapter_without_it_passes() -> None:
    scope = make_scope(
        [grant("book", 12, "rcud"), grant("chapter", 7, "rcu"), grant("page", 43, "rud")]
    )
    await scope.require_contents("chapter", 7, [page(43, 12, 7)], need="d")


async def test_hidden_contents_block_the_container_without_being_named() -> None:
    scope = make_scope([grant("book", 12, "rcud"), grant("page", 42, "")])
    with pytest.raises(ScopeError) as info:
        await scope.require_contents("book", 12, [page(41, 12), page(42, 12)], need="d")
    message = str(info.value)
    assert message.startswith("Book 12 cannot be deleted: it holds an item the grant hides")
    assert "Nothing was deleted" in message
    assert "42" not in message
    await make_scope([grant("book", 12, "rcud")]).require_contents(
        "book", 12, [page(42, 12)], need="d"
    )


async def test_a_hidden_chapter_blocks_its_book_and_its_pages_too() -> None:
    scope = make_scope([grant("book", 12, "rcud"), grant("chapter", 7, "")])
    for rows in ([{"type": "chapter", "id": 7, "book_id": 12}], [page(43, 12, 7)]):
        with pytest.raises(ScopeError, match="it holds an item the grant hides") as info:
            await scope.require_contents("book", 12, rows, need="d")
        assert "7" not in str(info.value).replace("Book 12", "")
        assert "43" not in str(info.value)
