"""BOOKSTACK_MCP_SCOPE: parsing the setting, and which books the scope lets the server reach.

Shelves are read through a real `BookStackClient` on a mock transport; what BookStack's shelf
endpoint returns is proven in tests/integration/test_scope.py.
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

import httpx2
import pytest

from bookstack_mcp.client import BookStackClient, BookStackNotFound, RetryPolicy
from bookstack_mcp.config import (
    LADDER,
    AccessMode,
    ConfigError,
    GrantEntry,
    GrantKind,
    Settings,
    parse_scope,
)
from bookstack_mcp.scope import SHELF_REFRESH_S, SHELF_RETRY_S, Scope, ScopeError

BASE_URL = "https://docs.example.com"
MODEL_NOT_FOUND = "The requested resource could not be found."

# -- parsing ---------------------------------------------------------------------------


def entry(kind: GrantKind, item_id: int, mode: AccessMode) -> GrantEntry:
    return GrantEntry(kind=kind, id=item_id, rights=LADDER[mode])


async def mode_of(scope: Scope, book_id: object) -> AccessMode | None:
    """The ladder mode a book's rights stand for, `None` outside the grant."""
    rights = await scope.book_rights(book_id)
    if rights is None:
        return None
    for mode, ladder_rights in LADDER.items():
        if ladder_rights == rights:
            return mode
    raise AssertionError(f"rights {sorted(rights)} are not a ladder mode")


async def can_write(scope: Scope, book_id: object) -> bool:
    rights = await scope.book_rights(book_id)
    return rights is not None and {"c", "u"} <= rights


def test_parse_scope_reads_shelves_and_books() -> None:
    assert parse_scope("shelf:3=read,book:12=write,shelf:4=delete,book:13=delete") == (
        entry("shelf", 3, "read"),
        entry("book", 12, "write"),
        entry("shelf", 4, "delete"),
        entry("book", 13, "delete"),
    )


def test_parse_scope_ignores_case_spaces_and_empty_items() -> None:
    assert parse_scope(" Shelf : 3 = READ , ,book:012=Write, BOOK:4 = Delete") == (
        entry("shelf", 3, "read"),
        entry("book", 12, "write"),
        entry("book", 4, "delete"),
    )


def test_entries_print_as_ids_and_modes() -> None:
    assert [str(e) for e in parse_scope("shelf:3=read,book:12=write,shelf:5=delete")] == [
        "shelf:3=r",
        "book:12=rcu",
        "shelf:5=rcud",
    ]


@pytest.mark.parametrize(
    ("raw", "message"),
    [
        (" , ", "must list at least one entry"),
        ("shelf3=read", "entry 1 is not of the form shelf:<id>=read|write|delete"),
        ("book:12", "entry 1 is not of the form"),
        ("book:-1=read", "entry 1 is not of the form"),
        ("book:1.5=read", "entry 1 is not of the form"),
        ("book:handbook=read", "entry 1 is not of the form"),
        ("shelf:12-team-docs=read", "entry 1 is not of the form"),
        ("book:12=write,page:4=read", "entry 2 must start with shelf or book"),
        ("bookshelf:4=read", "entry 1 must start with shelf or book"),
        ("book:0=read", "entry 1 needs an id that is a whole number from 1 up"),
        ("book:" + "9" * 19 + "=read", "entry 1 needs an id"),
        ("book:" + "0" * 5000 + "=read", "entry 1 needs an id"),
        ("book:12=admin", "entry 1 must end in =read, =write or =delete"),
        ("book:12=deletes", "entry 1 must end in =read, =write or =delete"),
        ("book:12=read,shelf:12=read,book:12=write", "entries 1 and 3 name the same book"),
    ],
)
def test_parse_scope_rejects(raw: str, message: str) -> None:
    with pytest.raises(ValueError, match="^.*" + message.replace("|", r"\|")):
        parse_scope(raw)


def test_parse_scope_lists_every_problem() -> None:
    with pytest.raises(ValueError) as info:
        parse_scope("book:1=read,nope,book:2=maybe")
    assert str(info.value) == (
        "entry 2 is not of the form shelf:<id>=read|write|delete or book:<id>=read|write|delete; "
        "entry 3 must end in =read, =write or =delete"
    )


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    for name in list(os.environ):
        if name.startswith("BOOKSTACK_"):
            monkeypatch.delenv(name)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("BOOKSTACK_URL", BASE_URL)
    monkeypatch.setenv("BOOKSTACK_TOKEN_ID", "id")
    monkeypatch.setenv("BOOKSTACK_TOKEN_SECRET", "secret")


@pytest.mark.usefixtures("env")
def test_setting_is_unset_by_default() -> None:
    assert Settings.load().scope is None


@pytest.mark.usefixtures("env")
def test_setting_is_parsed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BOOKSTACK_MCP_SCOPE", "shelf:3=read,book:12=write")
    assert Settings.load().scope == (entry("shelf", 3, "read"), entry("book", 12, "write"))


@pytest.mark.usefixtures("env")
def test_invalid_setting_stops_startup_without_its_value(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BOOKSTACK_MCP_SCOPE", "book:4242=read,shelf:4243=everything")
    with pytest.raises(ConfigError) as info:
        Settings.load()
    message = str(info.value)
    assert message == (
        "invalid configuration: BOOKSTACK_MCP_SCOPE: entry 2 must end in =read, =write or =delete"
    )
    assert "4243" not in message and "everything" not in message


BLANK_REFUSED = (
    "invalid configuration: BOOKSTACK_MCP_SCOPE: must list at least one entry of the form "
    "shelf:<id>=read|write|delete or book:<id>=read|write|delete; for no limit (everything the "
    "API token's user can reach), unset the variable instead of leaving it empty"
)


def refused() -> str:
    with pytest.raises(ConfigError) as info:
        Settings.load()
    return str(info.value)


@pytest.mark.usefixtures("env")
@pytest.mark.parametrize("blank", ["", "   ", "\t"])
def test_blank_setting_stops_startup(monkeypatch: pytest.MonkeyPatch, blank: str) -> None:
    # As `BOOKSTACK_MCP_SCOPE=${VAR}` in a Compose file gives it with VAR unset.
    monkeypatch.setenv("BOOKSTACK_MCP_SCOPE", blank)
    assert refused() == BLANK_REFUSED


@pytest.mark.usefixtures("env")
@pytest.mark.parametrize(
    "line", ["BOOKSTACK_MCP_SCOPE=", 'BOOKSTACK_MCP_SCOPE=""', "bookstack_mcp_scope= "]
)
def test_blank_setting_in_the_env_file_stops_startup(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, line: str
) -> None:
    (tmp_path / ".env").write_text(f"{line}\n", encoding="utf-8")
    monkeypatch.setenv("BOOKSTACK_MCP_ENV_FILE", ".env")
    assert refused() == BLANK_REFUSED


@pytest.mark.usefixtures("env")
def test_blank_setting_in_the_environment_is_not_filled_from_the_env_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    (tmp_path / ".env").write_text("BOOKSTACK_MCP_SCOPE=book:1=read\n", encoding="utf-8")
    monkeypatch.setenv("BOOKSTACK_MCP_ENV_FILE", ".env")
    monkeypatch.setenv("BOOKSTACK_MCP_SCOPE", "")
    assert refused() == BLANK_REFUSED


@pytest.mark.usefixtures("env")
def test_setting_in_the_environment_wins_over_a_blank_one_in_the_env_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    (tmp_path / ".env").write_text("BOOKSTACK_MCP_SCOPE=\n", encoding="utf-8")
    monkeypatch.setenv("BOOKSTACK_MCP_ENV_FILE", ".env")
    monkeypatch.setenv("BOOKSTACK_MCP_SCOPE", "book:1=read")
    assert Settings.load().scope == (entry("book", 1, "read"),)


@pytest.mark.usefixtures("env")
@pytest.mark.parametrize("line", ["BOOKSTACK_MCP_SCOPE=", "BOOKSTACK_MCP_SCOPE=book:1=read"])
def test_setting_in_an_unnamed_env_file_stops_startup_unread(tmp_path: Path, line: str) -> None:
    # Without BOOKSTACK_MCP_ENV_FILE no file is read, and a scope left in ./.env, where the
    # server used to find it, stops startup rather than silently lifting every limit.
    (tmp_path / ".env").write_text(f"{line}\n", encoding="utf-8")
    dotenv = tmp_path / ".env"
    assert refused() == (
        f"invalid configuration: {dotenv} sets BOOKSTACK_MCP_SCOPE, which the environment "
        "leaves unset, but was not read: the server reads an env file only when "
        f"BOOKSTACK_MCP_ENV_FILE names it. Set BOOKSTACK_MCP_ENV_FILE={dotenv} to use it, set "
        f"BOOKSTACK_MCP_ENV_FILE={os.devnull} to read no env file, or remove those settings "
        "from it"
    )


@pytest.mark.usefixtures("env")
def test_setting_comes_from_the_env_file_the_variable_names(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    (tmp_path / "scoped.env").write_text("BOOKSTACK_MCP_SCOPE=book:1=read\n", encoding="utf-8")
    monkeypatch.setenv("BOOKSTACK_MCP_ENV_FILE", str(tmp_path / "scoped.env"))
    assert Settings.load().scope == (entry("book", 1, "read"),)


@pytest.mark.usefixtures("env")
def test_other_blank_settings_still_mean_their_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BOOKSTACK_MCP_READ_ONLY", "")
    monkeypatch.setenv("BOOKSTACK_MCP_SCOPE", "book:1=read")
    settings = Settings.load()
    assert (settings.read_only, settings.scope) == (False, (entry("book", 1, "read"),))


# -- resolution ------------------------------------------------------------------------


class Shelves:
    """A fake `GET /api/shelves/{id}`: the books per shelf, or an error status."""

    def __init__(self, **shelves: list[int] | int) -> None:
        self.shelves: dict[int, list[int] | int] = {
            int(k.removeprefix("s")): v for k, v in shelves.items()
        }
        self.requests: list[str] = []

    def handler(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(request.url.path)
        shelf_id = int(request.url.path.rsplit("/", 1)[1])
        books = self.shelves.get(shelf_id, 404)
        if isinstance(books, int):
            return httpx2.Response(books, json={"error": {"code": books, "message": "No"}})
        return httpx2.Response(
            200,
            json={
                "id": shelf_id,
                "books": [{"id": b, "name": f"B{b}", "slug": "b"} for b in books],
            },
        )


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
async def make_scope() -> AsyncIterator[Callable[..., Scope]]:
    clients: list[BookStackClient] = []

    def factory(raw: str | None, shelves: Shelves | None = None, **kwargs: Any) -> Scope:
        fake = shelves or Shelves()
        client = BookStackClient(
            BASE_URL,
            "id",
            "secret",
            transport=httpx2.MockTransport(fake.handler),
            retry=RetryPolicy(max_attempts=1),
        )
        clients.append(client)
        entries = parse_scope(raw) if raw is not None else None
        kwargs.setdefault("variable", "BOOKSTACK_MCP_SCOPE")
        return Scope(entries, client, **kwargs)

    yield factory
    for client in clients:
        await client.aclose()


async def test_no_scope_allows_everything_without_requests(make_scope: Any) -> None:
    shelves = Shelves()
    scope = make_scope(None, shelves)
    assert not scope.active
    assert scope.grants_write
    assert not scope.grants_delete
    assert await mode_of(scope, 5) == "write"
    await scope.require(5, need="u")
    await scope.require(None, need="u", via="page")
    scope.require_shelf(9)
    assert await scope.refresh() == []
    assert shelves.requests == []


async def test_no_scope_deletes_only_with_allow_delete(make_scope: Any) -> None:
    off = make_scope(None)
    assert not await off.can_delete(5)
    for check in (
        off.require(5, need="d"),
        off.require(5, need="d", via="book"),
        off.require(None, need="d", via="page"),
    ):
        with pytest.raises(ScopeError, match=r"^Deletes are off on this server: without"):
            await check
    with pytest.raises(ScopeError, match=r"^Deletes are off on this server"):
        off.require_shelf(9, need="d")

    on = make_scope(None, allow_delete=True)
    assert on.grants_delete
    assert await mode_of(on, 5) == "delete"
    assert await can_write(on, 5) and await on.can_delete(5)
    await on.require(5, need="d", via="book")
    on.require_shelf(9, need="d")

    read_only = make_scope(None, allow_delete=True, read_only=True)
    assert not read_only.grants_delete
    with pytest.raises(ScopeError, match=r"^Deletes are off on this server"):
        await read_only.require(5, need="d")
    with pytest.raises(ScopeError, match=r"^Deletes are off on this server"):
        read_only.require_shelf(9, need="d")


async def test_book_entries(make_scope: Any) -> None:
    scope = make_scope("book:1=read,book:2=write,book:4=delete")
    assert scope.active
    assert [await mode_of(scope, b) for b in (1, 2, 3, 4)] == ["read", "write", None, "delete"]
    assert await scope.can_read(1) and not await can_write(scope, 1)
    assert await can_write(scope, 2) and not await scope.can_delete(2)
    assert not await scope.can_read(3)
    assert await scope.can_read(4) and await can_write(scope, 4) and await scope.can_delete(4)
    assert await scope.readable_books() == {1, 2, 4}


async def test_odd_book_ids_are_outside(make_scope: Any) -> None:
    scope = make_scope("book:1=write")
    for odd in (None, "1", True, 1.0):
        assert await mode_of(scope, odd) is None


async def test_shelf_covers_its_books(make_scope: Any) -> None:
    scope = make_scope("shelf:7=read", Shelves(s7=[1, 2]))
    assert [await mode_of(scope, b) for b in (1, 2, 3)] == ["read", "read", None]
    assert await scope.readable_books() == {1, 2}
    assert scope.shelf_ids == {7}


async def test_book_entry_wins_over_shelf_entry(make_scope: Any) -> None:
    shelves = Shelves(s7=[1, 2], s8=[3, 4])
    scope = make_scope("shelf:7=write,book:1=read,shelf:8=read,book:3=write", shelves)
    assert [await mode_of(scope, b) for b in (1, 2, 3, 4)] == ["read", "write", "write", "read"]


async def test_write_wins_between_shelves(make_scope: Any) -> None:
    scope = make_scope("shelf:7=read,shelf:8=write", Shelves(s7=[1, 2], s8=[2]))
    assert await mode_of(scope, 1) == "read"
    assert await mode_of(scope, 2) == "write"


async def test_delete_wins_between_shelves(make_scope: Any) -> None:
    shelves = Shelves(s7=[1, 2, 3], s8=[2, 3, 4], s9=[3])
    scope = make_scope("shelf:7=read,shelf:8=delete,shelf:9=write", shelves)
    assert [await mode_of(scope, b) for b in (1, 2, 3, 4, 5)] == [
        "read",
        "delete",
        "delete",
        "delete",
        None,
    ]


async def test_book_entry_decides_over_a_delete_shelf(make_scope: Any) -> None:
    scope = make_scope("shelf:7=delete,book:1=write,book:2=read", Shelves(s7=[1, 2, 3]))
    assert [await mode_of(scope, b) for b in (1, 2, 3)] == ["write", "read", "delete"]


async def test_read_only_turns_every_entry_into_read(make_scope: Any) -> None:
    raw = "shelf:7=write,book:2=write,book:3=delete,shelf:8=delete"
    scope = make_scope(raw, Shelves(s7=[1], s8=[4]), read_only=True, allow_delete=True)
    assert scope.describe() == ["shelf:7=r", "book:2=r", "book:3=r", "shelf:8=r"]
    assert not scope.grants_write
    assert not scope.grants_delete
    assert [await mode_of(scope, b) for b in (1, 2, 3, 4)] == ["read"] * 4


async def test_grants_write(make_scope: Any) -> None:
    assert not make_scope("shelf:7=read,book:1=read").grants_write
    assert make_scope("shelf:7=read,book:1=write").grants_write
    assert make_scope("shelf:7=write").grants_write
    assert make_scope("shelf:7=read,book:1=delete").grants_write


async def test_grants_delete(make_scope: Any) -> None:
    assert not make_scope("shelf:7=write,book:1=write").grants_delete
    assert make_scope("shelf:7=read,book:1=delete").grants_delete
    assert make_scope("shelf:7=delete").grants_delete
    # With a scope, BOOKSTACK_MCP_ALLOW_DELETE does not widen it.
    assert not make_scope("book:1=write", allow_delete=True).grants_delete


async def test_shelves_are_read_again_after_the_interval(make_scope: Any) -> None:
    shelves = Shelves(s7=[1])
    clock = Clock()
    scope = make_scope("shelf:7=read", shelves, clock=clock)
    assert not await scope.can_read(2)
    shelves.shelves[7] = [1, 2]  # a book is added to the shelf
    clock.now += SHELF_REFRESH_S - 1
    assert not await scope.can_read(2)
    assert shelves.requests == ["/api/shelves/7"]
    clock.now += 1
    assert await scope.can_read(2)
    assert shelves.requests == ["/api/shelves/7"] * 2


async def test_refresh_interval_is_injectable(make_scope: Any) -> None:
    shelves = Shelves(s7=[1])
    scope = make_scope("shelf:7=read", shelves, refresh_s=0)
    await mode_of(scope, 1)
    await mode_of(scope, 1)
    assert len(shelves.requests) == 2


async def test_book_entries_need_no_shelf_request(make_scope: Any) -> None:
    shelves = Shelves(s7=[1])
    scope = make_scope("shelf:7=read,book:2=write", shelves)
    assert await mode_of(scope, 2) == "write"
    assert shelves.requests == []


async def test_unreadable_shelf_covers_no_books_and_is_retried_soon(
    make_scope: Any, caplog: pytest.LogCaptureFixture
) -> None:
    shelves = Shelves(s7=[1], s8=503)
    clock = Clock()
    scope = make_scope("shelf:7=read,shelf:8=write", shelves, clock=clock)
    statuses = await scope.refresh()
    assert [(s.shelf_id, s.books) for s in statuses] == [(7, 1), (8, None)]
    assert "HTTP 503" in (statuses[1].error or "")
    assert await mode_of(scope, 1) == "read"
    [warning] = [r for r in caplog.records if r.levelname == "WARNING"]
    assert warning.shelf_id == 8  # type: ignore[attr-defined]

    shelves.shelves[8] = [1]
    clock.now += SHELF_RETRY_S
    assert await mode_of(scope, 1) == "write"


async def test_failed_refresh_drops_the_books_it_had(make_scope: Any) -> None:
    shelves = Shelves(s7=[1])
    clock = Clock()
    scope = make_scope("shelf:7=write", shelves, clock=clock)
    assert await can_write(scope, 1)
    shelves.shelves[7] = 404
    clock.now += SHELF_REFRESH_S
    assert not await scope.can_read(1)


async def test_concurrent_checks_read_the_shelves_once(make_scope: Any) -> None:
    shelves = Shelves(s7=[1], s8=[2])
    scope = make_scope("shelf:7=read,shelf:8=read", shelves)
    await asyncio.gather(*(mode_of(scope, 1) for _ in range(5)))
    assert sorted(shelves.requests) == ["/api/shelves/7", "/api/shelves/8"]


async def test_require_outside_looks_missing(make_scope: Any) -> None:
    scope = make_scope("book:1=read")
    for via, message in (
        ("page", "Page not found."),
        ("chapter", "The requested resource could not be found."),
    ):
        for write in (False, True):
            with pytest.raises(BookStackNotFound) as info:
                await scope.require(9, need="u" if write else "r", via=via)
            assert (info.value.message, info.value.status, info.value.code) == (message, 404, 404)
    with pytest.raises(
        BookStackNotFound, match=r"^HTTP 404: The requested resource could not be found\. Hint"
    ):
        await scope.require(9)


async def test_require_write_on_a_book_named_outside_the_scope(make_scope: Any) -> None:
    scope = make_scope("book:1=write")
    with pytest.raises(ScopeError) as info:
        await scope.require(9, need="u")
    assert str(info.value) == (
        "Book 9 is not in this server's grant (BOOKSTACK_MCP_SCOPE), so it cannot update there. "
        "Nothing was written; use a book the grant allows update in, or ask the server's "
        "operator to add this one."
    )


async def test_require_delete(make_scope: Any) -> None:
    scope = make_scope("book:1=read,book:2=write,book:3=delete", allow_delete=True)
    await scope.require(3, need="d")
    await scope.require(3, need="d", via="page")
    for book_id, letters in ((1, "r"), (2, "rcu")):
        for via in (None, "page", "chapter", "book"):
            with pytest.raises(ScopeError) as info:
                await scope.require(book_id, need="d", via=via)
            assert str(info.value) == (
                f"Book {book_id} does not allow delete on this server: its grant gives "
                f"{letters}, not d. Nothing was deleted; ask the server's operator for an entry "
                f"such as book:{book_id}=delete in BOOKSTACK_MCP_SCOPE if that should be allowed."
            )
    with pytest.raises(ScopeError, match=r"^Book 9 is not in this server's grant .* delete"):
        await scope.require(9, need="d")
    for via, message in (("page", "Page not found."), ("book", MODEL_NOT_FOUND)):
        with pytest.raises(BookStackNotFound) as found:
            await scope.require(9, need="d", via=via)
        assert found.value.message == message


async def test_require_join_keeps_a_book_from_getting_a_wider_mode(make_scope: Any) -> None:
    shelves = Shelves(s6=[1], s7=[2], s8=[3])
    scope = make_scope("shelf:6=write,shelf:7=delete,shelf:8=read,book:4=write", shelves)
    await scope.require_join(2, 6)  # delete stays delete on a write shelf
    await scope.require_join(4, 7)  # a book entry decides whatever the shelf
    with pytest.raises(ScopeError) as info:
        await scope.require_join(1, 7)
    assert str(info.value).startswith(
        "Book 1 cannot join shelf 7: on it, the grant would allow rcud in the book, "
        "where it allows only rcu now. Nothing was written"
    )
    assert "an entry such as book:1=delete in BOOKSTACK_MCP_SCOPE" in str(info.value)
    with pytest.raises(ScopeError, match=r"^Book 3 does not allow update"):
        await scope.require_join(3, 6)
    with pytest.raises(ScopeError, match=r"such as book:3=write in BOOKSTACK_MCP_SCOPE"):
        await scope.require_join(3, 6)
    with pytest.raises(ScopeError, match=r"^Book 9 is not in this server's grant"):
        await scope.require_join(9, 6)
    unscoped = make_scope(None, allow_delete=True)
    await unscoped.require_join(1, 7)


def item(item_id: int, book_id: int) -> dict[str, Any]:
    return {"id": item_id, "book_id": book_id, "chapter_id": 0}


async def test_require_move_keeps_content_from_getting_a_wider_mode(make_scope: Any) -> None:
    scope = make_scope("book:1=write,book:2=delete,book:3=delete,book:4=read")
    await scope.require_move_item("page", item(10, 2), to_book=3, to_chapter=None)
    await scope.require_move_item("page", item(10, 2), to_book=1, to_chapter=None)
    await scope.require_move_item("chapter", item(11, 1), to_book=1, to_chapter=None)
    with pytest.raises(ScopeError) as info:
        await scope.require_move_item("chapter", item(11, 1), to_book=2, to_chapter=None)
    assert str(info.value).startswith(
        "Chapter 11 cannot move from book 1 to book 2: the grant allows d more in book 2 "
        "than in book 1. Nothing was written; copy the content into the new place instead"
    )
    assert "an entry such as book:1=delete in BOOKSTACK_MCP_SCOPE" in str(info.value)
    with pytest.raises(ScopeError, match=r"^Book 4 does not allow update on this server"):
        await scope.require_move_item("page", item(10, 4), to_book=1, to_chapter=None)
    unscoped = make_scope(None, allow_delete=True)
    await unscoped.require_move_item("page", item(10, 1), to_book=2, to_chapter=None)


async def test_refusals_under_the_grant_setting_suggest_letters(make_scope: Any) -> None:
    scope = make_scope("book:1=read,shelf:6=write", variable="BOOKSTACK_MCP_GRANT")
    with pytest.raises(ScopeError) as info:
        await scope.require(1, need="u")
    assert "an entry such as book:1=ru in BOOKSTACK_MCP_GRANT" in str(info.value)
    with pytest.raises(ScopeError) as info:
        scope.require_shelf(6, need="d")
    assert "an entry such as shelf:6=rcud in BOOKSTACK_MCP_GRANT" in str(info.value)
    with pytest.raises(ScopeError, match=r"grant \(BOOKSTACK_MCP_GRANT\), so it cannot"):
        await scope.require(9, need="c")
    with pytest.raises(ScopeError, match=r"grant \(BOOKSTACK_MCP_GRANT\), so it cannot"):
        scope.require_shelf(9, need="u")


async def test_shelf_refusals_under_the_scope_setting_name_a_mode(make_scope: Any) -> None:
    scope = make_scope("shelf:6=read")
    with pytest.raises(ScopeError) as info:
        scope.require_shelf(6, need="c")
    assert "an entry such as shelf:6=write in BOOKSTACK_MCP_SCOPE" in str(info.value)
    with pytest.raises(ScopeError, match=r"grant \(BOOKSTACK_MCP_SCOPE\), so it cannot"):
        scope.require_shelf(9, need="u")


def test_from_settings_names_the_variable_in_use() -> None:
    client: Any = None  # not used to build the scope
    base = Settings(url=BASE_URL, token_id="id", token_secret="secret")  # noqa: S106
    for update, variable in (
        ({"scope": parse_scope("book:1=read")}, "BOOKSTACK_MCP_SCOPE"),
        ({"grant": parse_scope("book:1=read")}, "BOOKSTACK_MCP_GRANT"),
        ({}, "BOOKSTACK_MCP_GRANT"),
    ):
        assert Scope.from_settings(base.model_copy(update=update), client).variable == variable


async def test_refused_move_from_a_shelf_book_suggests_a_book_entry_in_ladder_form(
    make_scope: Any,
) -> None:
    scope = make_scope("shelf:6=write,book:2=delete", Shelves(s6=[1]))
    with pytest.raises(ScopeError) as info:
        await scope.require_move_item("page", item(10, 1), to_book=2, to_chapter=None)
    message = str(info.value)
    assert message.startswith("Page 10 cannot move from book 1 to book 2: the grant allows d more")
    assert "an entry such as book:1=delete in BOOKSTACK_MCP_SCOPE if moving" in message
    parse_scope("book:1=delete")  # the suggestion is a valid entry


async def test_require_fresh_reads_again_the_delete_shelves_holding_the_book(
    make_scope: Any,
) -> None:
    shelves = Shelves(s6=[1, 2], s7=[1], s8=[2], s9=[1])
    clock = Clock()
    raw = "shelf:6=delete,shelf:7=delete,shelf:8=delete,shelf:9=write,book:3=delete"
    scope = make_scope(raw, shelves, clock=clock)
    # Due lists are read once, all of them, not once more for the delete.
    await scope.require(1, need="d", fresh=True)
    assert sorted(shelves.requests) == [f"/api/shelves/{s}" for s in (6, 7, 8, 9)]
    shelves.requests.clear()
    await scope.require(1, need="d")  # a dry run reads nothing
    await scope.require(3, need="d", fresh=True)  # nor a book entry's delete
    assert shelves.requests == []
    await scope.require(1, need="d", fresh=True)
    assert shelves.requests == ["/api/shelves/6", "/api/shelves/7"]

    # A list that cannot be read covers no books: book 2 had shelf 6 and 8, now only 8.
    shelves.requests.clear()
    shelves.shelves[6] = 500
    shelves.shelves[8] = [5]
    with pytest.raises(BookStackNotFound):
        await scope.require(2, need="d", fresh=True, via="book")
    assert shelves.requests == ["/api/shelves/6", "/api/shelves/8"]
    assert await mode_of(scope, 1) == "delete"  # still on shelf 7, which was not read again
    clock.now += SHELF_RETRY_S
    assert await mode_of(scope, 1) == "delete"
    assert shelves.requests[2:] == ["/api/shelves/6"]  # retried soon: the failed shelf alone


async def test_require_move_reads_the_shelves_again(make_scope: Any) -> None:
    shelves = Shelves(s6=[2, 3], s7=[4])
    scope = make_scope("shelf:6=write,shelf:7=delete,book:1=write", shelves)
    await scope.require_move_item("page", item(10, 2), to_book=3, to_chapter=None)
    assert sorted(shelves.requests) == ["/api/shelves/6", "/api/shelves/7"]
    # No move between books: nothing to read.
    await scope.require_move_item("page", item(10, 2), to_book=2, to_chapter=None)
    assert len(shelves.requests) == 2

    shelves.shelves[7] = [4, 3]  # book 3 joins the delete shelf
    with pytest.raises(ScopeError, match=r"^Page 10 cannot move from book 2 to book 3: "):
        await scope.require_move_item("page", item(10, 2), to_book=3, to_chapter=None)
    assert len(shelves.requests) == 4

    shelves.shelves[6] = [3]  # book 2 leaves the scope: its page looks missing
    with pytest.raises(BookStackNotFound) as found:
        await scope.require_move_item("page", item(10, 2), to_book=1, to_chapter=None)
    assert found.value.message == "Page not found."

    shelves.shelves[6], shelves.shelves[7] = [2], [4]  # book 3 leaves the scope
    with pytest.raises(BookStackNotFound) as found:
        await scope.require_move_item(
            "page", item(10, 2), to_book=3, to_chapter=None, to_via="chapter"
        )
    assert found.value.message == MODEL_NOT_FOUND
    with pytest.raises(ScopeError, match=r"^Book 3 is not in this server's grant"):
        await scope.require_move_item("chapter", item(11, 2), to_book=3, to_chapter=None)


async def test_require_write_on_a_read_book(make_scope: Any) -> None:
    scope = make_scope("book:1=read,book:2=write")
    await scope.require(1)
    await scope.require(2, need="u", via="page")
    with pytest.raises(ScopeError, match=r"^Book 1 does not allow update on this server"):
        await scope.require(1, need="u", via="page")


async def test_require_shelf(make_scope: Any) -> None:
    scope = make_scope("shelf:7=read,book:1=write")
    scope.require_shelf(7)
    with pytest.raises(BookStackNotFound, match=r"^HTTP 404: Shelf not found\. Hint"):
        scope.require_shelf(8)


async def test_require_shelf_write(make_scope: Any) -> None:
    scope = make_scope("shelf:7=read,shelf:8=write")
    scope.require_shelf(8, need="u")
    with pytest.raises(ScopeError, match=r"^Shelf 7 does not allow update on this server"):
        scope.require_shelf(7, need="u")
    with pytest.raises(ScopeError, match=r"^Shelf 9 is not in this server's grant"):
        scope.require_shelf(9, need="u")
    make_scope(None).require_shelf(9, need="u")
    read_only = make_scope("shelf:8=write", read_only=True)
    with pytest.raises(ScopeError, match=r"^Shelf 8 does not allow update"):
        read_only.require_shelf(8, need="u")


async def test_require_shelf_delete(make_scope: Any) -> None:
    scope = make_scope("shelf:6=delete,shelf:7=read,shelf:8=write", allow_delete=True)
    scope.require_shelf(6, need="d")
    scope.require_shelf(6, need="u")
    for shelf_id, letters in ((7, "r"), (8, "rcu")):
        with pytest.raises(ScopeError) as info:
            scope.require_shelf(shelf_id, need="d")
        assert str(info.value).startswith(
            f"Shelf {shelf_id} does not allow delete on this server: its grant gives "
            f"{letters}, not d. Nothing was deleted"
        )
    with pytest.raises(ScopeError, match=r"^Shelf 9 is not in this server's grant .* delete"):
        scope.require_shelf(9, need="d")


async def test_shelf_deleted_covers_no_books_until_the_next_refresh(make_scope: Any) -> None:
    shelves = Shelves(s7=[1, 2], s8=[2])
    clock = Clock()
    scope = make_scope("shelf:7=delete,shelf:8=read", shelves, clock=clock)
    assert [await mode_of(scope, b) for b in (1, 2)] == ["delete", "delete"]
    await scope.shelf_deleted(7)
    await scope.shelf_deleted(9)  # not a scope entry
    assert [await mode_of(scope, b) for b in (1, 2)] == [None, "read"]
    assert sorted(shelves.requests) == ["/api/shelves/7", "/api/shelves/8"]

    clock.now += SHELF_REFRESH_S  # the shelf was restored from the recycle bin
    assert await mode_of(scope, 1) == "delete"


async def test_refresh_shelf_takes_the_books_read_after_a_change(make_scope: Any) -> None:
    shelves = Shelves(s7=[1, 2], s8=[3])
    scope = make_scope("shelf:7=write,shelf:8=read", shelves)
    assert await can_write(scope, 1)
    await scope.refresh_shelf(7, {"id": 7, "books": [{"id": 2}, {"id": 5}]})
    assert [await mode_of(scope, b) for b in (1, 2, 3, 5)] == [None, "write", "read", "write"]
    await scope.refresh_shelf(9, {"id": 9, "books": [{"id": 6}]})  # not a scope entry
    assert await mode_of(scope, 6) is None
    assert sorted(shelves.requests) == ["/api/shelves/7", "/api/shelves/8"]


async def test_refresh_shelf_without_an_answer_drops_its_books(make_scope: Any) -> None:
    shelves = Shelves(s7=[1], s8=[3])
    clock = Clock()
    scope = make_scope("shelf:7=write,shelf:8=read", shelves, clock=clock)
    assert await can_write(scope, 1)
    await scope.refresh_shelf(7, None)
    assert await mode_of(scope, 1) is None
    assert await mode_of(scope, 3) == "read"
    clock.now += SHELF_RETRY_S
    assert await can_write(scope, 1)
    assert shelves.requests[2:] == ["/api/shelves/7"]  # the failed shelf alone


async def test_search_hits(make_scope: Any) -> None:
    scope = make_scope("shelf:7=read,book:1=write", Shelves(s7=[2]))
    readable = await scope.book_rights_map()
    assert {b for b, r in readable.items() if "r" in r} == {1, 2}

    def hit(kind: str, item_id: int, **fields: Any) -> dict[str, Any]:
        return {"type": kind, "id": item_id, **fields}

    kept = [
        hit("page", 10, book_id=2),
        hit("page", 11, book={"id": 1, "name": "B"}),
        hit("chapter", 12, book_id=1),
        hit("book", 2),
        hit("bookshelf", 7),
    ]
    dropped = [
        hit("page", 20, book_id=3),
        hit("page", 21),
        hit("chapter", 22, book_id=3),
        hit("book", 3),
        hit("bookshelf", 8),
        hit("attachment", 1, book_id=1),
    ]
    assert all(scope.search_hit_in_scope(h, readable) for h in kept)
    assert not any(scope.search_hit_in_scope(h, readable) for h in dropped)


async def test_page_and_chapter_are_read_and_checked() -> None:
    items = {
        "/api/pages/10": {"id": 10, "book_id": 1, "name": "Read"},
        "/api/pages/20": {"id": 20, "book_id": 2, "name": "Write"},
        "/api/pages/90": {"id": 90, "book_id": 9, "name": "Outside"},
        "/api/chapters/91": {"id": 91, "book_id": 9, "name": "Outside"},
        "/api/chapters/11": {"id": 11, "book_id": 1, "name": "Read"},
    }

    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, json=items[request.url.path])

    async with BookStackClient(
        BASE_URL, "id", "secret", transport=httpx2.MockTransport(handler)
    ) as client:
        scope = Scope(parse_scope("book:1=read,book:2=write"), client)
        assert (await scope.page(10))["name"] == "Read"
        assert (await scope.page(20, need="u"))["name"] == "Write"
        with pytest.raises(ScopeError, match=r"^Book 2 does not allow delete"):
            await scope.page(20, need="d")
        with pytest.raises(ScopeError, match=r"^Book 1 does not allow delete"):
            await scope.chapter(11, need="d")
        assert (await scope.chapter(11))["name"] == "Read"
        with pytest.raises(ScopeError, match=r"^Book 1 does not allow update"):
            await scope.page(10, need="u")
        with pytest.raises(ScopeError, match=r"^Book 1 does not allow update"):
            await scope.chapter(11, need="u")
        with pytest.raises(BookStackNotFound, match=r"^HTTP 404: Page not found\. "):
            await scope.page(90)
        with pytest.raises(
            BookStackNotFound, match=r"^HTTP 404: The requested resource could not be found\. "
        ):
            await scope.chapter(91, need="u")


async def test_need_names_the_missing_right(make_scope: Any) -> None:
    scope = make_scope("book:12=read")
    with pytest.raises(ScopeError, match=r"Book 12 does not allow update.*grant gives r"):
        await scope.require(12, need="u")


async def test_write_book_allows_create_and_update_not_delete(make_scope: Any) -> None:
    scope = make_scope("book:12=write")
    await scope.require(12, need="c")
    await scope.require(12, need="u")
    with pytest.raises(ScopeError, match="does not allow delete"):
        await scope.require(12, need="d")


async def test_book_rights_union_across_shelves(make_scope: Any) -> None:
    scope = make_scope("shelf:3=read,shelf:4=write", Shelves(s3=[12], s4=[12]))
    assert await scope.book_rights(12) == frozenset({"r", "c", "u"})


async def test_unscoped_rights_follow_allow_delete(make_scope: Any) -> None:
    assert await make_scope(None).book_rights(1) == frozenset({"r", "c", "u"})
    assert await make_scope(None, allow_delete=True).book_rights(1) == frozenset(
        {"r", "c", "u", "d"}
    )
