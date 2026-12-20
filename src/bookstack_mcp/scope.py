"""The grant at run time (`BOOKSTACK_MCP_GRANT`, or `BOOKSTACK_MCP_SCOPE`): which shelves,
books, chapters and pages this server may read, create in, update or delete.

`BOOKSTACK_MCP_GRANT` lists entries with rights `r` (read), `c` (create inside), `u` (update)
and `d` (delete) (`config.parse_grant`). `BOOKSTACK_MCP_SCOPE` lists shelves and books, each
`read`, `write` or `delete` (`config.parse_scope`), shorthand for the rights `r`, `rcu` and
`rcud`; `config.LADDER` maps them. Refusals suggest entries in the form of the setting in use.

A book entry covers that book. A shelf entry covers the
books on the shelf, as `GET /api/shelves/{id}` lists them; shelves are read at startup and again
on the first check after `SHELF_REFRESH_S`, so a book added to a shelf is covered after the next
refresh. A shelf this server changes itself is refreshed right after the change
(`refresh_shelf`), and one it deletes covers no books from then on (`shelf_deleted`). Before a
real delete, the shelf entries with `d` holding the book are read again (`require(fresh=True)`),
and all shelves before a page or chapter moves (`require_move_item`). A book's rights:

1. A book entry decides for its book, whatever shelves the book is on.
2. Otherwise the book gets the union of the rights of the shelf entries it is on.
3. Otherwise the book is outside the grant.

`BOOKSTACK_MCP_READ_ONLY=true` turns every entry into `r`. A chapter or page entry (rights as on
a book) decides for that item and, for a chapter, the pages in it; the most specific entry
decides: a page's own entry, else its chapter's, else its book's rights as above. A page or
chapter without an entry gets the rights of its book. A shelf is in the grant only when it
is listed itself; deleting the shelf needs its own entry to have `d`.

Without a grant, deletes are allowed only with `BOOKSTACK_MCP_ALLOW_DELETE=true` and never in
read-only mode; with one, `BOOKSTACK_MCP_ALLOW_DELETE` changes nothing.

A shelf that cannot be read covers no books (fail closed) until a later read succeeds; after a
failure that shelf alone is read again on the first check after `SHELF_RETRY_S`.

Tools reach the grant as `Deps.scope`; see "Writing a tool" in AGENTS.md. Without a grant
(`active` is false) every check passes without a request.
"""

from __future__ import annotations

import asyncio
import logging
import math
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from bookstack_mcp.client import BookStackClient, BookStackError, BookStackNotFound
from bookstack_mcp.client.endpoints import CHAPTERS_READ, PAGES_READ, SHELVES_READ
from bookstack_mcp.client.http import MAX_COUNT, ParamValue
from bookstack_mcp.config import (
    LADDER,
    GrantEntry,
    GrantKind,
    GrantVariable,
    Right,
    Rights,
    Settings,
    format_rights,
)

__all__ = [
    "NOT_FOUND_MESSAGES",
    "SCAN_MAX_REQUESTS",
    "SHELF_REFRESH_S",
    "SHELF_RETRY_S",
    "ItemKind",
    "ScanResult",
    "Scope",
    "ScopeError",
    "ShelfIndex",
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

_ALL: Rights = frozenset({"r", "c", "u", "d"})
_RCU: Rights = frozenset({"r", "c", "u"})
_RIGHT_WORDS: Mapping[Right, tuple[str, str]] = {
    "r": ("read", "read"),
    "c": ("create", "created"),
    "u": ("update", "written"),
    "d": ("delete", "deleted"),
}
"""Each right as a verb, and what "Nothing was ..." says when it is missing."""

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
    """A create, update or delete the grant does not allow. The message says why, and that
    nothing was written or deleted."""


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
    and rows in the grant after those are missing. Never give BookStack's total for the
    list: it counts rows outside the grant, and comparing it across requests would count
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
        "a shelf in the grant could not be read; it covers no books until it can be",
        extra={"shelf_id": shelf_id, "status": exc.status},
    )


class ShelfIndex:
    """The books on each shelf a grant names, read through `client`; one per process, shared by
    the grants that name shelves.

    Every shelf it reads is read again together once `refresh_s` has passed since the last full
    read. A shelf that could not be read covers no books (fail closed) and is tried again on
    its own on the first use after `retry_s`, until a read succeeds. `pin` names shelves always
    read (the env grant's); other shelves are read on their first use and, at a full read, only
    if asked for since the previous one. One lock orders every read and change of the cache.
    """

    def __init__(
        self,
        client: BookStackClient,
        *,
        refresh_s: float = SHELF_REFRESH_S,
        retry_s: float = SHELF_RETRY_S,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._client = client
        self._refresh_s = refresh_s
        self._retry_s = min(retry_s, refresh_s)
        self._clock = clock
        self._pinned: dict[int, None] = {}
        """Shelves every full read reads, in the order they were pinned."""
        self._asked: set[int] = set()
        """Shelves asked for since the last full read began."""
        self._asked_late: set[int] = set()
        """Shelves asked for since the running (or last) full read began."""
        self._tried: set[int] = set()
        """Shelves read, or tried, since the last full read."""
        self._retry_at: dict[int, float] = {}
        """Shelves whose last read failed, and when to try each again."""
        self._books: dict[int, frozenset[int]] = {}
        self._next_refresh = -math.inf
        self._lock = asyncio.Lock()

    def pin(self, shelf_ids: Iterable[int]) -> None:
        """Read `shelf_ids` at every full read, whether asked for or not."""
        self._pinned.update(dict.fromkeys(shelf_ids))

    @property
    def cached(self) -> Mapping[int, frozenset[int]]:
        """The books of every shelf read so far, without reading anything."""
        return self._books

    def _due(self) -> bool:
        return self._clock() >= self._next_refresh

    def _stale(self, shelf_ids: Iterable[int]) -> list[int]:
        """Those of `shelf_ids` never tried since the last full read, or failed and due for
        another try."""
        now = self._clock()
        return sorted(
            shelf_id
            for shelf_id in shelf_ids
            if shelf_id not in self._tried or self._retry_at.get(shelf_id, math.inf) <= now
        )

    def _full_read_ids(self) -> list[int]:
        return [*self._pinned, *sorted(self._asked - self._pinned.keys())]

    def _known(self, shelf_id: int) -> bool:
        return shelf_id in self._tried or shelf_id in self._asked or shelf_id in self._pinned

    def _failed(self, shelf_id: int) -> None:
        self._retry_at[shelf_id] = self._clock() + self._retry_s

    async def _read(self, shelf_id: int) -> frozenset[int]:
        return _shelf_book_ids(shelf_id, await self._client.get_json(SHELVES_READ.path(shelf_id)))

    async def _read_shelves(
        self, shelf_ids: Sequence[int]
    ) -> tuple[dict[int, frozenset[int]], list[ShelfStatus]]:
        statuses: list[ShelfStatus] = []
        shelf_books: dict[int, frozenset[int]] = {}
        for shelf_id in shelf_ids:
            try:
                ids = await self._read(shelf_id)
            except BookStackError as exc:
                _log_unreadable(shelf_id, exc)
                statuses.append(ShelfStatus(shelf_id, None, str(exc)))
                continue
            shelf_books[shelf_id] = ids
            statuses.append(ShelfStatus(shelf_id, len(ids)))
            logger.debug(
                "read a shelf in the grant",
                extra={"shelf_id": shelf_id, "count": len(ids)},
            )
        return shelf_books, statuses

    async def _full_read(self, shelf_ids: Sequence[int], asked: Iterable[int]) -> list[ShelfStatus]:
        """Read `shelf_ids` (every shelf a full read reads) and replace the cache with them;
        `asked` are the shelves of the call that started the read. Hold the lock."""
        self._asked_late = set()
        shelf_books, statuses = await self._read_shelves(shelf_ids)
        self._books = shelf_books
        self._tried = set(shelf_ids)
        self._retry_at = {}
        for status in statuses:
            if status.books is None:
                self._failed(status.shelf_id)
        # Shelves asked for while the read ran stay asked for, even if asked before it too.
        self._asked = set(asked) | self._asked_late
        self._next_refresh = self._clock() + self._refresh_s
        return statuses

    async def _partial_read(self, shelf_ids: Sequence[int]) -> list[ShelfStatus]:
        """Read `shelf_ids` into the cache; a failure drops the shelf until its retry, `retry_s`
        later. Hold the lock."""
        shelf_books, statuses = await self._read_shelves(shelf_ids)
        books = dict(self._books)
        for shelf_id in shelf_ids:
            if shelf_id in shelf_books:
                books[shelf_id] = shelf_books[shelf_id]
                self._retry_at.pop(shelf_id, None)
            else:
                books.pop(shelf_id, None)
                self._failed(shelf_id)
        self._books = books
        self._tried.update(shelf_ids)
        return statuses

    def _ask(self, shelf_ids: Iterable[int]) -> None:
        self._asked.update(shelf_ids)
        self._asked_late.update(shelf_ids)

    async def books(self, shelf_ids: frozenset[int]) -> Mapping[int, frozenset[int]]:
        """The cached books of `shelf_ids` (a shelf that could not be read is left out), after a
        full read when one is due, or a read of those never tried since the last one or due for
        a retry."""
        self._ask(shelf_ids)
        if self._due() or self._stale(shelf_ids):
            async with self._lock:
                if self._due():
                    await self._full_read(self._full_read_ids(), shelf_ids)
                elif stale := self._stale(shelf_ids):
                    await self._partial_read(stale)
        books = self._books
        return {shelf: books[shelf] for shelf in shelf_ids if shelf in books}

    async def refresh(self, shelf_ids: Iterable[int]) -> list[ShelfStatus]:
        """Read `shelf_ids` now, in order, and return how each went. When they cover every shelf
        a full read would read, this is a full read (the next one `refresh_s` later);
        otherwise only these are read. A shelf that failed is tried again `retry_s` later."""
        ids = list(dict.fromkeys(shelf_ids))
        async with self._lock:
            if set(self._full_read_ids()) <= set(ids):
                return await self._full_read(ids, ids)
            self._ask(ids)
            return await self._partial_read(ids)

    async def reread_for_delete(self, book_id: int, shelf_ids: Iterable[int]) -> None:
        """Before a real delete of book `book_id`, read again those of `shelf_ids` (the shelves
        whose rights let it be deleted) whose cached list holds the book, picked under the lock
        so that no read changes the lists in between: a full read when one is due (with
        `shelf_ids` too), else just these, a failure dropping the shelf until its retry."""
        candidates = set(shelf_ids)
        async with self._lock:
            if self._due():
                full = self._full_read_ids()
                extra = sorted(candidates - set(full))
                self._ask(candidates)
                await self._full_read([*full, *extra], candidates)
                return
            picked = [
                shelf_id
                for shelf_id, held in self._books.items()
                if shelf_id in candidates and book_id in held
            ]
            await self._partial_read(picked)

    async def update(self, shelf_id: int, shelf: object) -> None:
        """Take the books of `shelf`, shelf `shelf_id` as `GET /api/shelves/{id}` returned it
        after this server changed it, or `None` when it could not be read: then the shelf
        covers no books until a read succeeds, tried `retry_s` later. A shelf this index has
        never been asked for is ignored."""
        async with self._lock:
            if not self._known(shelf_id):
                return
            books = dict(self._books)
            try:
                books[shelf_id] = _shelf_book_ids(shelf_id, shelf)
                self._retry_at.pop(shelf_id, None)
            except BookStackError as exc:
                _log_unreadable(shelf_id, exc)
                books.pop(shelf_id, None)
                self._failed(shelf_id)
            self._books = books
            self._tried.add(shelf_id)

    async def forget(self, shelf_id: int) -> None:
        """Drop the books of shelf `shelf_id` after this server deleted it: it covers no books
        until the next full read. A shelf this index has never been asked for is ignored."""
        async with self._lock:
            if not self._known(shelf_id):
                return
            books = dict(self._books)
            books.pop(shelf_id, None)
            self._books = books
            self._tried.add(shelf_id)
            self._retry_at.pop(shelf_id, None)


class Scope:
    """The shelves, books, chapters and pages this server may reach: the most specific entry decides
    (page, its chapter, its book, the union of its shelves). Build it with `Scope.from_settings`.

    `refresh_s`, `retry_s` and `clock` decide when shelves are read again; tests pass a fake
    clock to force a refresh. `shelves` shares a process-wide `ShelfIndex` (which then ignores
    those three); without it the scope builds its own and pins its shelf entries on it.
    `variable` names the setting the entries come from, so that a refusal suggests an entry in
    its form (`book:5=write` for `BOOKSTACK_MCP_SCOPE`, `book:5=ru` for `BOOKSTACK_MCP_GRANT`).
    """

    def __init__(
        self,
        entries: Sequence[GrantEntry] | None,
        client: BookStackClient,
        *,
        read_only: bool = False,
        allow_delete: bool = False,
        refresh_s: float = SHELF_REFRESH_S,
        retry_s: float = SHELF_RETRY_S,
        clock: Callable[[], float] = time.monotonic,
        variable: GrantVariable = "BOOKSTACK_MCP_GRANT",
        shelves: ShelfIndex | None = None,
    ) -> None:
        self._active = entries is not None
        self._variable: GrantVariable = variable
        self._unscoped: Rights = _ALL if allow_delete and not read_only else _RCU
        """The rights on every item without a grant."""
        self._entries = tuple(e.read_only() if read_only else e for e in entries or ())
        self._books: dict[int, Rights] = {e.id: e.rights for e in self._entries if e.kind == "book"}
        self._shelves: dict[int, Rights] = {
            e.id: e.rights for e in self._entries if e.kind == "shelf"
        }
        self._readable_shelf_ids = frozenset(
            shelf for shelf, rights in self._shelves.items() if "r" in rights
        )
        self._chapters: dict[int, Rights] = {
            e.id: e.rights for e in self._entries if e.kind == "chapter"
        }
        self._pages: dict[int, Rights] = {e.id: e.rights for e in self._entries if e.kind == "page"}
        self._client = client
        if shelves is None:
            shelves = ShelfIndex(client, refresh_s=refresh_s, retry_s=retry_s, clock=clock)
            shelves.pin(self._shelves)
        self._index = shelves

    @classmethod
    def from_settings(cls, settings: Settings, client: BookStackClient, **kwargs: Any) -> Scope:
        """The grant `settings` configure (`access_entries`, `read_only` and `allow_delete`)."""
        return cls(
            settings.access_entries,
            client,
            read_only=settings.read_only,
            allow_delete=settings.allow_delete,
            variable=settings.access_variable,
            **kwargs,
        )

    # -- configuration -----------------------------------------------------------------

    @property
    def active(self) -> bool:
        """Whether `BOOKSTACK_MCP_GRANT` or `BOOKSTACK_MCP_SCOPE` is set. Without either nothing
        is limited."""
        return self._active

    @property
    def variable(self) -> GrantVariable:
        """The setting the entries come from: `BOOKSTACK_MCP_GRANT` or `BOOKSTACK_MCP_SCOPE`."""
        return self._variable

    def _suggest(self, kind: GrantKind, item_id: object, rights: Rights) -> str:
        """An entry giving `rights` on an item, in the form of the setting in use, named: for
        `BOOKSTACK_MCP_SCOPE` (shelves and books only) the narrowest mode holding `rights`, else
        letters for `BOOKSTACK_MCP_GRANT`."""
        entry = f"{kind}:{item_id}={format_rights(rights)} in BOOKSTACK_MCP_GRANT"
        if self._variable != "BOOKSTACK_MCP_SCOPE":
            return entry
        if kind in ("shelf", "book"):
            mode = next(mode for mode, held in LADDER.items() if rights <= held)
            return f"{kind}:{item_id}={mode} in BOOKSTACK_MCP_SCOPE"
        # Not reached today: `BOOKSTACK_MCP_SCOPE` has no chapter or page entries, and its
        # refusals name books and shelves. Should one get here, the two variables cannot be set
        # together, so say the grant must replace the scope.
        return f"{entry} (in place of BOOKSTACK_MCP_SCOPE)"

    @property
    def grants_write(self) -> bool:
        """Whether any entry allows creating or updating (always true without a grant)."""
        return not self._active or any(e.rights & {"c", "u"} for e in self._entries)

    @property
    def grants_delete(self) -> bool:
        """Whether any entry allows deleting; without a grant, whether
        `BOOKSTACK_MCP_ALLOW_DELETE=true` allows it outside read-only mode."""
        if not self._active:
            return "d" in self._unscoped
        return any("d" in e.rights for e in self._entries)

    @property
    def shelf_ids(self) -> frozenset[int]:
        """The shelves listed in the grant."""
        return frozenset(self._shelves)

    def describe(self) -> list[str]:
        """The entries as `kind:id=rights`, with read-only mode applied: ids and rights only."""
        return [str(entry) for entry in self._entries]

    # -- shelves -----------------------------------------------------------------------

    async def refresh(self) -> list[ShelfStatus]:
        """Read every shelf entry now and return how each went."""
        return await self._index.refresh(self._shelves)

    async def refresh_shelf(self, shelf_id: int, shelf: object) -> None:
        """Refresh the cached books of shelf entry `shelf_id` after this server changed the shelf.

        `shelf` is the shelf as `GET /api/shelves/{id}` returned it after the change, or `None`
        when it could not be read: then the shelf covers no books until it is read again,
        `SHELF_RETRY_S` later. The shelf index is shared, so this applies to every grant naming
        the shelf, whether or not this one does.
        """
        await self._index.update(shelf_id, shelf)

    async def shelf_deleted(self, shelf_id: int) -> None:
        """Forget the books of shelf entry `shelf_id` after this server deleted the shelf: it
        covers no books from now on. Should someone restore the shelf from the recycle bin,
        the next regular read of the shelves (`SHELF_REFRESH_S`) finds its books again. Applies
        to every grant sharing the shelf index."""
        await self._index.forget(shelf_id)

    async def _reread_delete_shelves(self, book: int) -> None:
        """Read again the shelf entries with `d` whose cached list holds book `book`, before a
        real delete: those lists alone can make the book deletable, and they may be minutes
        old. A shelf that cannot be read covers no books, as in `refresh`; when the lists are
        due anyway, all shelves are read."""
        await self._index.reread_for_delete(
            book, (shelf_id for shelf_id, rights in self._shelves.items() if "d" in rights)
        )

    async def _current_shelf_books(self) -> Mapping[int, frozenset[int]]:
        """The books on each shelf entry, read again first when the lists are too old."""
        if not self._shelves:
            return {}
        return await self._index.books(frozenset(self._shelves))

    # -- checks ------------------------------------------------------------------------

    async def book_rights(self, book_id: object) -> Rights | None:
        """What the grant allows on book `book_id`: its book entry's rights, else the union of
        the shelf entries holding it; `None` when no entry covers it. Without a grant, the
        unscoped rights. An id that is not an integer is outside the grant."""
        if not self._active:
            return self._unscoped
        book = _id(book_id)
        if book is None:
            return None
        if book in self._books:
            return self._books[book]
        shelf_books = await self._current_shelf_books()
        held = [self._shelves[shelf] for shelf, books in shelf_books.items() if book in books]
        return frozenset().union(*held) if held else None

    def book_entry(self, book_id: int) -> Rights | None:
        """The rights of book `book_id`'s own book entry; `None` without one."""
        return self._books.get(book_id)

    async def can_read(self, book_id: object) -> bool:
        """Whether the grant allows reading book `book_id` (always, without a grant)."""
        rights = await self.book_rights(book_id)
        return rights is not None and "r" in rights

    async def can_delete(self, book_id: object) -> bool:
        """Whether the grant allows deleting book `book_id` (without a grant, only when deletes
        are allowed)."""
        rights = await self.book_rights(book_id)
        return rights is not None and "d" in rights

    async def readable_books(self) -> frozenset[int]:
        """Every book the grant may read. Empty without a grant: check `active`."""
        rights = await self.book_rights_map()
        return frozenset(book for book, held in rights.items() if "r" in held)

    async def book_rights_map(self) -> Mapping[int, Rights]:
        """The rights of every book a book or shelf entry covers (carve-outs included, as
        empty rights). Empty without a grant: check `active`."""
        shelf_books = await self._current_shelf_books()
        rights: dict[int, Rights] = {}
        for shelf, books in shelf_books.items():
            for book in books:
                rights[book] = rights.get(book, frozenset()) | self._shelves[shelf]
        rights.update(self._books)
        return rights

    async def require(
        self,
        book_id: object,
        *,
        need: Right = "r",
        via: ItemKind | None = None,
        fresh: bool = False,
    ) -> None:
        """Pass when the grant allows `need` on book `book_id` (`r` reading it; `c` creating
        chapters or pages in it; `u` changing it; `d` deleting it).

        `fresh` with `need="d"`, before a real delete: unless a book entry decides for the
        book, first read again the shelf entries with `d` it is on.

        - `via` names the item `book_id` was read from, or `book` for the book itself; outside
          the grant that item looks missing.
        - Without `via` the caller named the book: outside the grant a read fails like a missing
          book; anything else raises `ScopeError` saying the book is not in the grant.
        - With `r` but not `need`: `ScopeError` naming the missing right.
        """
        book = _id(book_id)
        if fresh and need == "d" and self._active and book is not None and book not in self._books:
            await self._reread_delete_shelves(book)
        rights = await self.book_rights(book_id)
        if rights is None or "r" not in rights:
            if need != "r" and via is None:
                verb, done = _RIGHT_WORDS[need]
                raise ScopeError(
                    f"Book {book_id} is not in this server's grant ({self._variable}), so it "
                    f"cannot {verb} there. Nothing was {done}; use a book the grant allows {verb} "
                    "in, or ask the server's operator to add this one."
                )
            raise not_found(via or "book")
        if need not in rights:
            raise self._lacks(f"Book {book_id}", need, rights, ("book", book_id))

    def _lacks(
        self, item: str, need: Right, rights: Rights, entry: tuple[GrantKind, object]
    ) -> ScopeError:
        """The error for `need` missing where the grant gives `rights`."""
        verb, done = _RIGHT_WORDS[need]
        if not self._active and need == "d":
            # Without a grant the unscoped rights always hold r, c and u, so only `d` can be
            # missing; any other right falls through to the general message.
            return ScopeError(
                "Deletes are off on this server: without a grant they need "
                "BOOKSTACK_MCP_ALLOW_DELETE=true, and BOOKSTACK_MCP_READ_ONLY=true turns them "
                "off. Nothing was deleted; ask the server's operator to allow deletes."
            )
        return ScopeError(
            f"{item} does not allow {verb} on this server: its grant gives "
            f"{format_rights(rights)}, not {need}. Nothing was {done}; ask the server's "
            f"operator for an entry such as {self._suggest(*entry, rights | {need})} if that "
            "should be allowed."
        )

    def require_shelf(self, shelf_id: int, *, need: Right = "r") -> None:
        """Pass when shelf `shelf_id` has its own entry with `need` (any shelf without a grant;
        `d` then only when deletes are allowed). Outside the grant a read fails like a missing
        shelf; anything else raises `ScopeError` saying the shelf is not in the grant."""
        if not self._active:
            if need not in self._unscoped:
                raise self._lacks(f"Shelf {shelf_id}", need, self._unscoped, ("shelf", shelf_id))
            return
        rights = self._shelves.get(shelf_id)
        if rights is None or "r" not in rights:
            if need != "r":
                verb, done = _RIGHT_WORDS[need]
                raise ScopeError(
                    f"Shelf {shelf_id} is not in this server's grant ({self._variable}), so it "
                    f"cannot {verb} it. Nothing was {done}; use a shelf the grant allows that "
                    "on, or ask the server's operator to add this one."
                )
            raise not_found("shelf")
        if need not in rights:
            raise self._lacks(f"Shelf {shelf_id}", need, rights, ("shelf", shelf_id))

    async def require_join(self, book_id: int, shelf_id: int) -> None:
        """Pass when book `book_id` may join shelf `shelf_id`: `u` on the book, and unless a book
        entry decides for it, the shelf's rights must already be the book's (on the shelf it
        gets their union, and no write may widen what a book allows). Leaving needs `u` only."""
        await self.require(book_id, need="u")
        shelf_rights = self._shelves.get(shelf_id)
        if not self._active or shelf_rights is None or book_id in self._books:
            return
        current = await self.book_rights(book_id) or frozenset()
        if extra := shelf_rights - current:
            raise ScopeError(
                f"Book {book_id} cannot join shelf {shelf_id}: on it, the grant would allow "
                f"{format_rights(current | extra)} in the book, where it allows only "
                f"{format_rights(current)} now. Nothing was written; leave the book off this "
                "shelf, or ask the server's operator for an entry such as "
                f"{self._suggest('book', book_id, current | extra)} if that should be allowed."
            )

    async def require_move_item(
        self,
        kind: Literal["page", "chapter"],
        item: Mapping[str, Any],
        *,
        to_book: object,
        to_chapter: Mapping[str, Any] | None,
        to_via: ItemKind | None = None,
    ) -> None:
        """Pass when page or chapter `item` (as read) may move to `to_book`, into `to_chapter`
        (a page only; as read) when given: `u` on the item, `c` on the destination (the
        chapter, else the book), and the item's rights there no wider than now, judged on
        freshly read shelves. Nothing moves, and nothing is checked, when the book and the
        chapter stay the same. Outside the grant the item looks missing; the destination does
        too with `to_via`, else `ScopeError` says it is not in the grant. `to_chapter` is for a
        page only (`ValueError` otherwise)."""
        if to_chapter is not None and kind != "page":
            raise ValueError("only a page moves into a chapter")
        if not self._active:
            return
        if to_chapter is not None and _id(to_chapter.get("id")) is None:
            raise not_found("chapter")
        same_book = _book_id(item) == _id(to_book)
        to_chapter_id = _id((to_chapter or {}).get("id")) or 0
        if same_book and (kind == "chapter" or to_chapter_id == (_id(item.get("chapter_id")) or 0)):
            return
        if not same_book or self.has_item_entries:
            await self.refresh()
        await self.require_item(kind, item, need="u")
        if to_chapter is not None:
            await self.require_item("chapter", to_chapter, need="c", via=to_via)
        else:
            await self.require(to_book, need="c", via=to_via)
        before = await self.item_rights(kind, item) or frozenset()
        moved = {**item, "book_id": to_book}
        if kind == "page":
            moved["chapter_id"] = to_chapter_id
        after = await self.item_rights(kind, moved) or frozenset()
        if extra := after - before:
            from_book = _book_id(item)
            from_chapter = _id(item.get("chapter_id")) if kind == "page" else None
            source = (
                f"chapter {from_chapter} in book {from_book}"
                if from_chapter
                else f"book {from_book}"
            )
            target = (
                f"chapter {to_chapter_id} in book {to_book}" if to_chapter_id else f"book {to_book}"
            )
            if self._variable == "BOOKSTACK_MCP_SCOPE":
                # Shelf and book entries only: the source book's mode would have to widen.
                label = self._suggest("book", from_book, before | extra)
            else:
                # The item's own entry travels with it and keeps its rights as they are; a page
                # entry never holds c.
                kept = before - {"c"} if kind == "page" else before
                label = self._suggest(kind, item.get("id"), kept)
            raise ScopeError(
                f"{kind.capitalize()} {item.get('id')} cannot move from {source} to {target}: "
                f"the grant allows {format_rights(extra)} more in {target} than in {source}. "
                "Nothing was written; copy the content into the new place instead, or ask the "
                f"server's operator for an entry such as {label} if moving should be allowed."
            )

    @property
    def has_item_entries(self) -> bool:
        """Whether any chapter or page entry exists. Then a book's contents can differ from the
        book's own rights, so no list or search inside a book may be passed through unfiltered."""
        return bool(self._chapters or self._pages)

    def _item_entry(
        self, kind: Literal["page", "chapter"], item: Mapping[str, Any]
    ) -> tuple[Literal["page", "chapter"], int, Rights] | None:
        """The page or chapter entry that decides for `item` (as read from BookStack, with its
        `id` and, for a page, `chapter_id`): its own entry, else (a page) its chapter's."""
        item_id = _id(item.get("id"))
        if kind == "page" and item_id in self._pages:
            return "page", item_id, self._pages[item_id]
        chapter_id = item_id if kind == "chapter" else _id(item.get("chapter_id"))
        if chapter_id is not None and chapter_id in self._chapters:
            return "chapter", chapter_id, self._chapters[chapter_id]
        return None

    async def item_rights(
        self, kind: Literal["page", "chapter"], item: Mapping[str, Any]
    ) -> Rights | None:
        """What the grant allows on page or chapter `item` (as read from BookStack, with its
        `id`, `book_id` and, for a page, `chapter_id`): its own entry, else (a page) its
        chapter's, else its book's rights. `None` when nothing covers it."""
        if not self._active:
            return self._unscoped
        if entry := self._item_entry(kind, item):
            return entry[2]
        return await self.book_rights(_book_id(item))

    async def item_readable(
        self, kind: Literal["page", "chapter"], item: Mapping[str, Any]
    ) -> bool:
        """Whether the grant allows reading page or chapter `item` (always, without a grant)."""
        rights = await self.item_rights(kind, item)
        return rights is not None and "r" in rights

    async def require_item(
        self,
        kind: Literal["page", "chapter"],
        item: Mapping[str, Any],
        *,
        need: Right = "r",
        via: ItemKind | None = None,
        fresh: bool = False,
    ) -> None:
        """Pass when the grant allows `need` on page or chapter `item`. Without `r` it looks
        missing (as `via`, else as `kind`); with `r` but not `need`, `ScopeError`.
        `fresh` with `need="d"`: re-read the `d` shelf entries first, unless an entry on the
        item, its chapter or its book decides."""
        book = _book_id(item)
        if (
            fresh
            and need == "d"
            and self._active
            and book is not None
            and book not in self._books
            and self._item_entry(kind, item) is None
        ):
            await self._reread_delete_shelves(book)
        rights = await self.item_rights(kind, item)
        if rights is None or "r" not in rights:
            raise not_found(via or kind)
        if need not in rights:
            label: tuple[GrantKind, object]
            if entry := self._item_entry(kind, item):
                entry_kind, entry_id, _ = entry
                name, label = f"{entry_kind.capitalize()} {entry_id}", (entry_kind, entry_id)
            else:  # the book's rights decide: name the book, as `require` does
                name, label = f"Book {book}", ("book", book)
            raise self._lacks(name, need, rights, label)

    async def require_contents(
        self,
        kind: Literal["book", "chapter"],
        item_id: int,
        contents: Sequence[Mapping[str, Any]],
        *,
        need: Literal["u", "d"],
    ) -> None:
        """Pass when every chapter and page in `contents` (dicts with `type`, `id`, `book_id`,
        `chapter_id`) that a page or chapter entry decides for allows `need`: `d` before
        deleting the book or chapter, `u` before moving a chapter (and its pages) to another
        book. Items without such an entry follow the container's own rights, which the caller
        checked. An item the grant hides (an entry with empty rights, its own or its
        chapter's) blocks it too, and the refusal names neither it nor its id; a visible one is
        named, and checked first. Reads nothing; passes at once without chapter or page
        entries."""
        if not self._active or not self.has_item_entries:
            return
        if need == "d":
            action, done, carried, instead = (
                "deleted",
                "deleted",
                "delete with it",
                "delete the other items one by one",
            )
        else:
            action, done, carried, instead = (
                "moved",
                "written",
                "move with it",
                "move the other pages one by one",
            )
        hidden = False
        for row in contents:
            row_kind = row.get("type", "page")
            if row_kind not in ("page", "chapter"):
                continue
            entry = self._item_entry(row_kind, row)
            if entry is None or need in entry[2]:
                continue
            rights = entry[2]
            if "r" not in rights:
                hidden = True
                continue
            raise ScopeError(
                f"{kind.capitalize()} {item_id} cannot be {action}: {row_kind} {row.get('id')} "
                f"inside it has a grant entry without {need} ({entry[0]}:{entry[1]}="
                f"{format_rights(rights)}). Nothing was {done}; {instead}, or ask the "
                f"server's operator for {need} there (an entry such as "
                f"{self._suggest(entry[0], entry[1], rights | {need})})."
            )
        if hidden:
            raise ScopeError(
                f"{kind.capitalize()} {item_id} cannot be {action}: it holds an item the grant "
                f"hides, which BookStack would {carried}. Nothing was {done}; {instead}, or "
                "ask the server's operator to change the grant."
            )

    async def page(
        self, page_id: int, *, need: Right = "r", fresh: bool = False
    ) -> Mapping[str, Any]:
        """`GET /pages/{page_id}`, then check `need` on it (`fresh` before a real delete)."""
        page = await self._client.get_json(PAGES_READ.path(page_id))
        item: Mapping[str, Any] = page if isinstance(page, Mapping) else {}
        await self.require_item("page", item, need=need, fresh=fresh)
        return item

    async def chapter(
        self, chapter_id: int, *, need: Right = "r", fresh: bool = False
    ) -> Mapping[str, Any]:
        """`GET /chapters/{chapter_id}`, then check `need` on it."""
        chapter = await self._client.get_json(CHAPTERS_READ.path(chapter_id))
        item: Mapping[str, Any] = chapter if isinstance(chapter, Mapping) else {}
        await self.require_item("chapter", item, need=need, fresh=fresh)
        return item

    @property
    def readable_shelf_ids(self) -> frozenset[int]:
        """The shelves with their own entry allowing `r`."""
        return self._readable_shelf_ids

    def row_readable(
        self, kind: object, row: Mapping[str, Any], books: Mapping[int, Rights]
    ) -> bool:
        """Whether a list row or search hit of `kind` (`page`, `chapter`, `book`, `bookshelf` or
        `shelf`) may be shown, given `book_rights_map()`. A page row without a `chapter_id`
        field is left out while chapter entries exist and no page entry decides for it (it
        cannot be resolved without a read)."""
        if kind in ("bookshelf", "shelf"):
            return _id(row.get("id")) in self.readable_shelf_ids
        if kind == "book":
            return "r" in books.get(_id(row.get("id")) or 0, frozenset())
        if kind not in ("page", "chapter"):
            return False
        if entry := self._item_entry(kind, row):
            return "r" in entry[2]
        if kind == "page" and "chapter_id" not in row and self._chapters:
            return False
        return "r" in books.get(_book_id(row) or 0, frozenset())

    def search_hit_in_scope(self, hit: Mapping[str, Any], books: Mapping[int, Rights]) -> bool:
        """Whether a `/api/search` hit is in the grant, given `book_rights_map()`."""
        return self.row_readable(hit.get("type"), hit, books)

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
            "stopped reading a list for the grant; later items are left out",
            extra={"path": path, "count": read},
        )
        return ScanResult(rows, complete=False, read=read)
