"""`BOOKSTACK_MCP_SCOPE` at run time: which books this server may read, and which it may write.

The setting lists shelves and books, each `read` or `write` (`config.parse_scope`). A book entry
covers that book. A shelf entry covers the books on the shelf, as `GET /api/shelves/{id}` lists
them; shelves are read at startup and again on the first check after `SHELF_REFRESH_S`, so a
book added to a shelf is covered after the next refresh. A shelf this server changes itself is
refreshed right after the change (`refresh_shelf`). A book's mode:

1. A book entry decides for its book, whatever shelves the book is on.
2. Otherwise the book gets the widest mode of the shelf entries it is on: `write` over `read`.
3. Otherwise the book is outside the scope.

`BOOKSTACK_MCP_READ_ONLY=true` turns every entry into `read`. Pages and chapters belong to the
scope of their book. A shelf is in the scope only when it is listed itself.

A shelf that cannot be read covers no books (fail closed) until a later read succeeds; after a
failure the shelves are read again on the first check after `SHELF_RETRY_S`.

Tools reach the scope as `Deps.scope`; see "Writing a tool" in AGENTS.md. Without a scope
(`active` is false) every check passes without a request.
"""

from __future__ import annotations

import asyncio
import logging
import math
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from bookstack_mcp.client import BookStackClient, BookStackError, BookStackNotFound
from bookstack_mcp.client.endpoints import CHAPTERS_READ, PAGES_READ, SHELVES_READ
from bookstack_mcp.client.http import MAX_COUNT, ParamValue
from bookstack_mcp.config import AccessMode, ScopeEntry, Settings

__all__ = [
    "NOT_FOUND_MESSAGES",
    "SCAN_MAX_REQUESTS",
    "SHELF_REFRESH_S",
    "SHELF_RETRY_S",
    "ItemKind",
    "ScanResult",
    "Scope",
    "ScopeError",
    "ShelfStatus",
    "not_found",
]

logger = logging.getLogger(__name__)

SHELF_REFRESH_S = 300.0
"""How old the shelves' book lists may get before the next check reads them again."""
SHELF_RETRY_S = 30.0
"""After a shelf could not be read, how soon the next check tries again."""
SCAN_MAX_REQUESTS = 10
"""Most requests `Scope.scan_list` sends for one list (500 rows each)."""

ItemKind = Literal["page", "chapter", "book", "shelf", "attachment"]

_MODEL_NOT_FOUND = "The requested resource could not be found."

NOT_FOUND_MESSAGES: Mapping[ItemKind, str] = {
    "page": "Page not found.",
    "chapter": _MODEL_NOT_FOUND,
    "book": _MODEL_NOT_FOUND,
    "shelf": "Shelf not found.",
    "attachment": _MODEL_NOT_FOUND,
}
"""BookStack's API messages for a missing item, in 26.05 and 26.09 alike. Pages and shelves
raise `NotFoundException` (`lang/en/errors.php` plus the period
`PrettyException::getMessageForApi` adds); books, chapters and attachments raise Eloquent's
`ModelNotFoundException`, which `Handler::renderApiException` answers with a fixed text."""


class ScopeError(Exception):
    """A write the scope does not allow. The message says why, and that nothing was written."""


def not_found(kind: ItemKind) -> BookStackNotFound:
    """The error the client raises when BookStack answers that an item of `kind` is missing."""
    return BookStackNotFound(NOT_FOUND_MESSAGES[kind], status=404, code=404)


@dataclass(frozen=True)
class ShelfStatus:
    """The outcome of reading one shelf entry: its number of books, or why it failed."""

    shelf_id: int
    books: int | None
    error: str | None = None


@dataclass(frozen=True)
class ScanResult:
    """The rows `Scope.scan_list` kept, and whether it read the list to its end.

    When it did not, tell the caller with a note: only the first `read` rows were checked,
    and rows in the scope after those are missing. Never give BookStack's total for the
    list: it counts rows outside the scope, and comparing it across requests would count
    those.
    """

    rows: list[dict[str, Any]]
    complete: bool
    read: int = 0


def _id(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _book_id(item: object) -> int | None:
    """The `book_id` of a page, chapter or search hit, or its `book.id`."""
    if not isinstance(item, Mapping):
        return None
    book_id = _id(item.get("book_id"))
    if book_id is None and isinstance(item.get("book"), Mapping):
        book_id = _id(item["book"].get("id"))
    return book_id


def _shelf_book_ids(shelf_id: int, shelf: object) -> frozenset[int]:
    """The ids of the books in `shelf`, a `GET /api/shelves/{shelf_id}` answer."""
    books = shelf.get("books") if isinstance(shelf, Mapping) else None
    if not isinstance(books, list):
        raise BookStackError(
            f"GET /api/shelves/{shelf_id} did not list the shelf's books.",
            hint="Check that BOOKSTACK_URL points at a supported BookStack.",
        )
    return frozenset(
        book_id
        for book in books
        if isinstance(book, Mapping) and (book_id := _id(book.get("id"))) is not None
    )


def _log_unreadable(shelf_id: int, exc: BookStackError) -> None:
    logger.warning(
        "a shelf in BOOKSTACK_MCP_SCOPE could not be read; it covers no books until it can be",
        extra={"shelf_id": shelf_id, "status": exc.status},
    )


class Scope:
    """The shelves and books this server may reach. Build it with `Scope.from_settings`.

    `refresh_s`, `retry_s` and `clock` decide when shelves are read again; tests pass a fake
    clock to force a refresh.
    """

    def __init__(
        self,
        entries: Sequence[ScopeEntry] | None,
        client: BookStackClient,
        *,
        read_only: bool = False,
        refresh_s: float = SHELF_REFRESH_S,
        retry_s: float = SHELF_RETRY_S,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._active = entries is not None
        self._entries = tuple(
            entry.model_copy(update={"mode": "read"}) if read_only else entry
            for entry in entries or ()
        )
        self._books: dict[int, AccessMode] = {
            e.id: e.mode for e in self._entries if e.kind == "book"
        }
        self._shelves: dict[int, AccessMode] = {
            e.id: e.mode for e in self._entries if e.kind == "shelf"
        }
        self._client = client
        self._refresh_s = refresh_s
        self._retry_s = min(retry_s, refresh_s)
        self._clock = clock
        self._shelf_books: dict[int, frozenset[int]] = {}
        self._next_refresh = -math.inf
        self._lock = asyncio.Lock()

    @classmethod
    def from_settings(cls, settings: Settings, client: BookStackClient, **kwargs: Any) -> Scope:
        """The scope `settings` configure (`scope` and `read_only`)."""
        return cls(settings.scope, client, read_only=settings.read_only, **kwargs)

    # -- configuration -----------------------------------------------------------------

    @property
    def active(self) -> bool:
        """Whether `BOOKSTACK_MCP_SCOPE` is set. Without it nothing is limited."""
        return self._active

    @property
    def grants_write(self) -> bool:
        """Whether any entry allows writing (always true without a scope)."""
        return not self._active or any(e.mode == "write" for e in self._entries)

    @property
    def shelf_ids(self) -> frozenset[int]:
        """The shelves listed in the scope."""
        return frozenset(self._shelves)

    def describe(self) -> list[str]:
        """The entries as `kind:id=mode`, with read-only mode applied: ids and modes only."""
        return [str(entry) for entry in self._entries]

    # -- shelves -----------------------------------------------------------------------

    async def refresh(self) -> list[ShelfStatus]:
        """Read every shelf entry now and return how each went."""
        async with self._lock:
            return await self._refresh()

    async def _refresh(self) -> list[ShelfStatus]:
        statuses: list[ShelfStatus] = []
        shelf_books: dict[int, frozenset[int]] = {}
        for shelf_id in self._shelves:
            try:
                ids = _shelf_book_ids(
                    shelf_id, await self._client.get_json(SHELVES_READ.path(shelf_id))
                )
            except BookStackError as exc:
                _log_unreadable(shelf_id, exc)
                statuses.append(ShelfStatus(shelf_id, None, str(exc)))
                continue
            shelf_books[shelf_id] = ids
            statuses.append(ShelfStatus(shelf_id, len(ids)))
            logger.debug(
                "read a shelf in BOOKSTACK_MCP_SCOPE",
                extra={"shelf_id": shelf_id, "count": len(ids)},
            )
        failed = any(status.books is None for status in statuses)
        self._shelf_books = shelf_books
        self._next_refresh = self._clock() + (self._retry_s if failed else self._refresh_s)
        return statuses

    async def refresh_shelf(self, shelf_id: int, shelf: object) -> None:
        """Refresh the cached books of shelf entry `shelf_id` after this server changed the shelf.

        `shelf` is the shelf as `GET /api/shelves/{id}` returned it after the change, or `None`
        when it could not be read: then the shelf covers no books until the shelves are read
        again, `SHELF_RETRY_S` later. A shelf that is not a scope entry is ignored.
        """
        if shelf_id not in self._shelves:
            return
        async with self._lock:
            books = dict(self._shelf_books)
            try:
                books[shelf_id] = _shelf_book_ids(shelf_id, shelf)
            except BookStackError as exc:
                _log_unreadable(shelf_id, exc)
                books.pop(shelf_id, None)
                self._next_refresh = min(self._next_refresh, self._clock() + self._retry_s)
            self._shelf_books = books

    async def _current_shelf_books(self) -> Mapping[int, frozenset[int]]:
        """The books on each shelf entry, read again first when the lists are too old."""
        if self._shelves and self._clock() >= self._next_refresh:
            async with self._lock:
                if self._clock() >= self._next_refresh:
                    await self._refresh()
        return self._shelf_books

    # -- checks ------------------------------------------------------------------------

    async def mode(self, book_id: object) -> AccessMode | None:
        """What the scope allows on book `book_id`: `write` without a scope, `None` outside it.

        An id that is not an integer is outside the scope.
        """
        if not self._active:
            return "write"
        book = _id(book_id)
        if book is None:
            return None
        if book in self._books:
            return self._books[book]
        shelf_books = await self._current_shelf_books()
        modes = {self._shelves[shelf] for shelf, books in shelf_books.items() if book in books}
        if "write" in modes:
            return "write"
        return "read" if modes else None

    async def can_read(self, book_id: object) -> bool:
        return await self.mode(book_id) is not None

    async def can_write(self, book_id: object) -> bool:
        return await self.mode(book_id) == "write"

    async def readable_books(self) -> frozenset[int]:
        """Every book in the scope, `read` or `write`. Empty without a scope: check `active`."""
        shelf_books = await self._current_shelf_books()
        return frozenset(self._books).union(*shelf_books.values())

    async def require(
        self, book_id: object, *, write: bool = False, via: ItemKind | None = None
    ) -> None:
        """Pass when the scope allows reading book `book_id`, or with `write`, writing it.

        - `via` names the item `book_id` was read from (a page or chapter). Outside the scope
          that item looks missing: this raises the error BookStack gives for a missing one.
        - Without `via` the caller named the book. Outside the scope a read fails like a
          missing book; a write raises `ScopeError` saying the book is not in the scope, which
          says nothing about whether it exists.
        - A write to a `read` book raises `ScopeError` saying it is read-only.
        """
        mode = await self.mode(book_id)
        if mode is None:
            if write and via is None:
                raise ScopeError(
                    f"Book {book_id} is not in this server's scope (BOOKSTACK_MCP_SCOPE), so "
                    "it cannot write there. Nothing was written; use a book the scope makes "
                    "writable, or ask the server's operator to add this one."
                )
            raise not_found(via or "book")
        if write and mode == "read":
            raise ScopeError(
                f"Book {book_id} is read-only for this server: BOOKSTACK_MCP_SCOPE lets it read "
                "the book but not change it. Nothing was written; use a book the scope makes "
                "writable, or ask the server's operator to allow writing here."
            )

    def require_shelf(self, shelf_id: int, *, write: bool = False) -> None:
        """Pass for a shelf listed in the scope (any shelf without one), with `write` only for a
        `write` entry.

        Outside the scope a read fails like a missing shelf; a write raises `ScopeError` saying
        the shelf is not in the scope, which says nothing about whether it exists. A write to a
        `read` shelf raises `ScopeError` saying it is read-only.
        """
        if not self._active:
            return
        mode = self._shelves.get(shelf_id)
        if mode is None:
            if write:
                raise ScopeError(
                    f"Shelf {shelf_id} is not in this server's scope (BOOKSTACK_MCP_SCOPE), so "
                    "it cannot change it. Nothing was written; use a shelf the scope makes "
                    "writable, or ask the server's operator to add this one."
                )
            raise not_found("shelf")
        if write and mode == "read":
            raise ScopeError(
                f"Shelf {shelf_id} is read-only for this server: BOOKSTACK_MCP_SCOPE lets it read "
                "the shelf but not change it. Nothing was written; ask the server's operator to "
                "allow writing here."
            )

    async def page(self, page_id: int, *, write: bool = False) -> Mapping[str, Any]:
        """`GET /pages/{page_id}`, then `require` its book (`write` for a write)."""
        page = await self._client.get_json(PAGES_READ.path(page_id))
        await self.require(_book_id(page), write=write, via="page")
        return page if isinstance(page, Mapping) else {}

    async def chapter(self, chapter_id: int, *, write: bool = False) -> Mapping[str, Any]:
        """`GET /chapters/{chapter_id}`, then `require` its book (`write` for a write)."""
        chapter = await self._client.get_json(CHAPTERS_READ.path(chapter_id))
        await self.require(_book_id(chapter), write=write, via="chapter")
        return chapter if isinstance(chapter, Mapping) else {}

    def search_hit_in_scope(self, hit: Mapping[str, Any], readable: frozenset[int]) -> bool:
        """Whether a `/api/search` hit is in the scope, given `readable_books()`.

        Pages and chapters by their book, books by their id, shelves only when listed.
        Anything else is left out.
        """
        kind = hit.get("type")
        if kind == "bookshelf":
            return _id(hit.get("id")) in self._shelves
        if kind == "book":
            return _id(hit.get("id")) in readable
        if kind in ("page", "chapter"):
            return _book_id(hit) in readable
        return False

    # -- lists -------------------------------------------------------------------------

    async def scan_list(
        self,
        path: str,
        *,
        keep: Callable[[dict[str, Any]], bool],
        sort: str | None = None,
        filters: Mapping[str, ParamValue] | None = None,
    ) -> ScanResult:
        """Read the list endpoint `path` 500 rows at a time and keep the rows `keep` accepts.

        For lists BookStack cannot filter by book: the tool filters, then pages the kept rows
        itself. Stops at the end of the list or after `SCAN_MAX_REQUESTS` requests; then
        `complete` is false, and the tool must say in a note what was left unchecked.
        """
        rows: list[dict[str, Any]] = []
        read = 0
        for _ in range(SCAN_MAX_REQUESTS):
            page = await self._client.list_page(
                path, count=MAX_COUNT, offset=read, sort=sort, filters=filters
            )
            rows += [row for row in page.data if keep(row)]
            read += len(page.data)
            if len(page.data) < MAX_COUNT or read >= page.total:
                return ScanResult(rows, complete=True, read=read)
        logger.warning(
            "stopped reading a list for BOOKSTACK_MCP_SCOPE; later items are left out",
            extra={"path": path, "count": read},
        )
        return ScanResult(rows, complete=False, read=read)
