"""`BOOKSTACK_MCP_SCOPE` at run time: which books this server may read, write or delete in.

The setting lists shelves and books, each `read`, `write` or `delete` (`config.parse_scope`);
each mode includes the ones before it. A book entry covers that book. A shelf entry covers the
books on the shelf, as `GET /api/shelves/{id}` lists them; shelves are read at startup and again
on the first check after `SHELF_REFRESH_S`, so a book added to a shelf is covered after the next
refresh. A shelf this server changes itself is refreshed right after the change
(`refresh_shelf`), and one it deletes covers no books from then on (`shelf_deleted`). Before a
real delete, the `delete` shelf entries holding the book are read again (`require(fresh=True)`),
and all shelves before a page or chapter moves to another book (`require_move`). A book's mode:

1. A book entry decides for its book, whatever shelves the book is on.
2. Otherwise the book gets the widest mode of the shelf entries it is on: `delete` over `write`
   over `read`.
3. Otherwise the book is outside the scope.

`BOOKSTACK_MCP_READ_ONLY=true` turns every entry into `read`. Pages and chapters belong to the
scope of their book. A shelf is in the scope only when it is listed itself; deleting the shelf
needs its own entry to be `delete`.

Without a scope, deletes are allowed only with `BOOKSTACK_MCP_ALLOW_DELETE=true` and never in
read-only mode; with one, `BOOKSTACK_MCP_ALLOW_DELETE` changes nothing.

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

ItemKind = Literal["page", "chapter", "book", "shelf", "attachment", "image"]

_MODEL_NOT_FOUND = "The requested resource could not be found."

_RANK: Mapping[AccessMode, int] = {"read": 0, "write": 1, "delete": 2}
"""The modes from narrowest to widest; each allows what the ones before it allow."""

NOT_FOUND_MESSAGES: Mapping[ItemKind, str] = {
    "page": "Page not found.",
    "chapter": _MODEL_NOT_FOUND,
    "book": _MODEL_NOT_FOUND,
    "shelf": "Shelf not found.",
    "attachment": _MODEL_NOT_FOUND,
    "image": _MODEL_NOT_FOUND,
}
"""BookStack's API messages for a missing item, in 26.05 and 26.09 alike. Pages and shelves
raise `NotFoundException` (`lang/en/errors.php` plus the period
`PrettyException::getMessageForApi` adds); books, chapters, attachments and images raise Eloquent's
`ModelNotFoundException`, which `Handler::renderApiException` answers with a fixed text."""


class ScopeError(Exception):
    """A write or delete the scope does not allow. The message says why, and that nothing was
    written or deleted."""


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


def _allows(mode: AccessMode | None, needed: AccessMode) -> bool:
    return mode is not None and _RANK[mode] >= _RANK[needed]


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
        allow_delete: bool = False,
        refresh_s: float = SHELF_REFRESH_S,
        retry_s: float = SHELF_RETRY_S,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._active = entries is not None
        self._unscoped: AccessMode = "delete" if allow_delete and not read_only else "write"
        """The mode of every book without a scope."""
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
        """The scope `settings` configure (`scope`, `read_only` and `allow_delete`)."""
        return cls(
            settings.scope,
            client,
            read_only=settings.read_only,
            allow_delete=settings.allow_delete,
            **kwargs,
        )

    # -- configuration -----------------------------------------------------------------

    @property
    def active(self) -> bool:
        """Whether `BOOKSTACK_MCP_SCOPE` is set. Without it nothing is limited."""
        return self._active

    @property
    def grants_write(self) -> bool:
        """Whether any entry allows writing (always true without a scope)."""
        return not self._active or any(_allows(e.mode, "write") for e in self._entries)

    @property
    def grants_delete(self) -> bool:
        """Whether any entry allows deleting; without a scope, whether
        `BOOKSTACK_MCP_ALLOW_DELETE=true` allows it outside read-only mode."""
        if not self._active:
            return self._unscoped == "delete"
        return any(e.mode == "delete" for e in self._entries)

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

    async def shelf_deleted(self, shelf_id: int) -> None:
        """Forget the books of shelf entry `shelf_id` after this server deleted the shelf: it
        covers no books from now on. Should someone restore the shelf from the recycle bin,
        the next regular read of the shelves (`SHELF_REFRESH_S`) finds its books again. A shelf
        that is not a scope entry is ignored."""
        if shelf_id not in self._shelves:
            return
        async with self._lock:
            books = dict(self._shelf_books)
            books.pop(shelf_id, None)
            self._shelf_books = books

    async def _reread_delete_shelves(self, book: int) -> None:
        """Read again the `delete` shelf entries whose cached list holds book `book`, before a
        real delete: those lists alone can make the book deletable, and they may be minutes
        old. A shelf that cannot be read covers no books, as in `refresh`; when the lists are
        due anyway, all shelves are read."""
        async with self._lock:
            if self._clock() >= self._next_refresh:
                await self._refresh()
                return
            books = dict(self._shelf_books)
            for shelf_id, held in self._shelf_books.items():
                if self._shelves[shelf_id] != "delete" or book not in held:
                    continue
                try:
                    books[shelf_id] = _shelf_book_ids(
                        shelf_id, await self._client.get_json(SHELVES_READ.path(shelf_id))
                    )
                except BookStackError as exc:
                    _log_unreadable(shelf_id, exc)
                    books.pop(shelf_id)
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
        """What the scope allows on book `book_id`, `None` outside it. Without a scope:
        `delete` when `BOOKSTACK_MCP_ALLOW_DELETE=true` allows deletes, otherwise `write`.

        An id that is not an integer is outside the scope.
        """
        if not self._active:
            return self._unscoped
        book = _id(book_id)
        if book is None:
            return None
        if book in self._books:
            return self._books[book]
        shelf_books = await self._current_shelf_books()
        modes = [self._shelves[shelf] for shelf, books in shelf_books.items() if book in books]
        return max(modes, key=_RANK.__getitem__, default=None)

    async def can_read(self, book_id: object) -> bool:
        return await self.mode(book_id) is not None

    async def can_write(self, book_id: object) -> bool:
        return _allows(await self.mode(book_id), "write")

    async def can_delete(self, book_id: object) -> bool:
        return _allows(await self.mode(book_id), "delete")

    async def readable_books(self) -> frozenset[int]:
        """Every book in the scope, whatever its mode. Empty without a scope: check `active`."""
        shelf_books = await self._current_shelf_books()
        return frozenset(self._books).union(*shelf_books.values())

    async def require(
        self,
        book_id: object,
        *,
        write: bool = False,
        delete: bool = False,
        via: ItemKind | None = None,
        fresh: bool = False,
    ) -> None:
        """Pass when the scope allows reading book `book_id`, with `write` writing it, with
        `delete` deleting it or items in it (which includes writing).

        `fresh` with `delete`, before a real delete: unless a book entry decides for the book,
        first read again the `delete` shelf entries it is on, so a grant does not come from a
        list minutes old.

        - `via` names the item `book_id` was read from (a page or chapter), or `book` for the
          book itself. Outside the scope that item looks missing: this raises the error
          BookStack gives for a missing one.
        - Without `via` the caller named the book. Outside the scope a read fails like a
          missing book; a write or delete raises `ScopeError` saying the book is not in the
          scope, which says nothing about whether it exists.
        - A write to a `read` book raises `ScopeError` saying it is read-only; a delete in a book
          without `delete` raises `ScopeError` saying it allows no deletes.
        """
        book = _id(book_id)
        if fresh and delete and self._active and book is not None and book not in self._books:
            await self._reread_delete_shelves(book)
        mode = await self.mode(book_id)
        if mode is None:
            if (write or delete) and via is None:
                action, done = ("delete", "deleted") if delete else ("write", "written")
                raise ScopeError(
                    f"Book {book_id} is not in this server's scope (BOOKSTACK_MCP_SCOPE), so "
                    f"it cannot {action} there. Nothing was {done}; use a book the scope makes "
                    f"{'deletable' if delete else 'writable'}, or ask the server's operator to "
                    "add this one."
                )
            raise not_found(via or "book")
        if delete and mode != "delete":
            raise self._no_delete(f"Book {book_id}", mode, f"book:{book_id}=delete")
        if write and mode == "read":
            raise ScopeError(
                f"Book {book_id} is read-only for this server: BOOKSTACK_MCP_SCOPE lets it read "
                "the book but not change it. Nothing was written; use a book the scope makes "
                "writable, or ask the server's operator to allow writing here."
            )

    async def require_join(self, book_id: int, shelf_id: int) -> None:
        """Pass when book `book_id` may join shelf `shelf_id`: it needs `write`, and the shelf
        entry's mode unless a book entry decides for the book, because on the shelf the book
        gets that mode. No write may widen what the scope allows on a book, so a `write` book
        cannot join a `delete` shelf. Leaving a shelf needs `write` only (`require`)."""
        await self.require(book_id, write=True)
        shelf_mode = self._shelves.get(shelf_id)
        if not self._active or shelf_mode is None or book_id in self._books:
            return
        mode = await self.mode(book_id)
        if mode is not None and _RANK[shelf_mode] > _RANK[mode]:
            raise ScopeError(
                f"Book {book_id} cannot join shelf {shelf_id}: on it, BOOKSTACK_MCP_SCOPE would "
                f"allow {shelf_mode} in the book, where it allows only {mode} now. Nothing was "
                "written; leave the book off this shelf, or ask the server's operator for an "
                f"entry such as book:{book_id}={shelf_mode} if that should be allowed."
            )

    async def require_move(
        self,
        kind: Literal["page", "chapter"],
        item_id: int,
        from_book: object,
        to_book: object,
        *,
        to_via: ItemKind | None = None,
    ) -> None:
        """Pass when page or chapter `item_id` may move from book `from_book` to book `to_book`:
        `write` on both, and in the new book the scope may not allow more on it than in its
        own, so moving into a `delete` book needs `delete` on the current one. Copying or
        creating content needs no more than `write`.

        A move between books reads the shelf entries again first (`refresh`): on lists minutes
        old, a move could take content out of a book that lost its grant, or into one that
        gained `delete`, without the fresh read a real delete makes. Outside the scope the
        item looks missing (`kind`); the new book does too with `to_via` (the chapter it was
        named by), or else `ScopeError` says it is not in the scope.
        """
        if not self._active or from_book == to_book:
            return
        await self.refresh()
        await self.require(from_book, write=True, via=kind)
        await self.require(to_book, write=True, via=to_via)
        # Both books allow writing now, so only `delete` can be wider.
        if await self.can_delete(to_book) and not await self.can_delete(from_book):
            raise ScopeError(
                f"{kind.capitalize()} {item_id} cannot move from book {from_book} to book "
                f"{to_book}: BOOKSTACK_MCP_SCOPE allows deletes in book {to_book} but not in book "
                f"{from_book}. Nothing was written; copy the content into the new book instead, "
                f"or ask the server's operator for an entry such as book:{from_book}=delete if "
                "moving should be allowed."
            )

    def require_shelf(self, shelf_id: int, *, write: bool = False, delete: bool = False) -> None:
        """Pass for a shelf listed in the scope (any shelf without one), with `write` only for a
        `write` or `delete` entry, with `delete` only for a `delete` entry (without a scope, only
        when deletes are allowed).

        Outside the scope a read fails like a missing shelf; a write or delete raises
        `ScopeError` saying the shelf is not in the scope, which says nothing about whether it
        exists. A write to a `read` shelf raises `ScopeError` saying it is read-only, a delete of
        a shelf whose entry is not `delete` one saying it allows no deletes.
        """
        if not self._active:
            if delete and self._unscoped != "delete":
                raise self._no_delete(f"Shelf {shelf_id}", self._unscoped, "")
            return
        mode = self._shelves.get(shelf_id)
        if mode is None:
            if write or delete:
                action, done = ("delete", "deleted") if delete else ("change", "written")
                raise ScopeError(
                    f"Shelf {shelf_id} is not in this server's scope (BOOKSTACK_MCP_SCOPE), so "
                    f"it cannot {action} it. Nothing was {done}; use a shelf the scope makes "
                    f"{'deletable' if delete else 'writable'}, or ask the server's operator to "
                    "add this one."
                )
            raise not_found("shelf")
        if delete and mode != "delete":
            raise self._no_delete(f"Shelf {shelf_id}", mode, f"shelf:{shelf_id}=delete")
        if write and mode == "read":
            raise ScopeError(
                f"Shelf {shelf_id} is read-only for this server: BOOKSTACK_MCP_SCOPE lets it read "
                "the shelf but not change it. Nothing was written; ask the server's operator to "
                "allow writing here."
            )

    def _no_delete(self, item: str, mode: AccessMode, entry: str) -> ScopeError:
        """The error for a delete where `mode` allows none."""
        if not self._active:
            return ScopeError(
                "Deletes are off on this server: without BOOKSTACK_MCP_SCOPE they need "
                "BOOKSTACK_MCP_ALLOW_DELETE=true, and BOOKSTACK_MCP_READ_ONLY=true turns them "
                "off. Nothing was deleted; ask the server's operator to allow deletes."
            )
        return ScopeError(
            f"{item} allows no deletes on this server: BOOKSTACK_MCP_SCOPE grants {mode}, not "
            f"delete. Nothing was deleted; ask the server's operator for an entry such as "
            f"{entry} if deletes should be allowed there."
        )

    async def page(
        self, page_id: int, *, write: bool = False, delete: bool = False, fresh: bool = False
    ) -> Mapping[str, Any]:
        """`GET /pages/{page_id}`, then `require` its book (`write` for a write, `delete` for a
        delete, `fresh` before a real one)."""
        page = await self._client.get_json(PAGES_READ.path(page_id))
        await self.require(_book_id(page), write=write, delete=delete, via="page", fresh=fresh)
        return page if isinstance(page, Mapping) else {}

    async def chapter(
        self, chapter_id: int, *, write: bool = False, delete: bool = False, fresh: bool = False
    ) -> Mapping[str, Any]:
        """`GET /chapters/{chapter_id}`, then `require` its book (`write` for a write, `delete`
        for a delete, `fresh` before a real one)."""
        chapter = await self._client.get_json(CHAPTERS_READ.path(chapter_id))
        await self.require(
            _book_id(chapter), write=write, delete=delete, via="chapter", fresh=fresh
        )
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
