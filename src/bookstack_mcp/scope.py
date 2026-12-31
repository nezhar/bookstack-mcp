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

A scope resolves over layers (`GrantLayer`): the env grant alone (or, without one, the
universal layer giving every item the rights above), or, for a request with a grant token,
`Scope.narrowed` puts the request's grant and its issuer's allowance in front of it. Each layer
resolves on its own as above; an item's rights are the intersection over the layers, and it is
outside when any layer leaves it outside (a carve-out in any layer hides it). Moves and shelf
joins may widen no layer. A refusal names the outermost layer lacking the right (env, then
allowance, then grant) and suggests an entry there only. The layers share one `ShelfIndex`.

Tools reach the grant as `Deps.scope`; see "Writing a tool" in AGENTS.md. Without a grant
(`active` is false) every check passes without a request.
"""

from __future__ import annotations

import asyncio
import copy
import logging
import math
import time
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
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
    "BookRights",
    "GrantLayer",
    "ItemKind",
    "LayerSource",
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


_DELETES_OFF_TEXT = (
    "Deletes are off on this server: without a grant they need "
    "BOOKSTACK_MCP_ALLOW_DELETE=true, and BOOKSTACK_MCP_READ_ONLY=true turns them "
    "off. Nothing was deleted; ask the server's operator to allow deletes."
)


_SERVER_REFUSES = "the server does not allow this"
"""How a request under a grant token hears of a refusal by the env layer: the server's own
settings and entries are the operator's, not the grant holder's, so it names none and suggests
no entry."""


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
    requests: int = 0
    """How many requests reading it took."""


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


LayerSource = Literal["env", "allowance", "grant"]
"""Where a layer's entries come from: the env grant (or its ceiling), the allowance of the
grant's issuer, or the grant itself."""

_BLAME_ORDER: Mapping[LayerSource, int] = {"env": 0, "allowance": 1, "grant": 2}
"""Which layer a refusal names when several lack a right: the outermost, since widening an
inner one does not help while an outer one refuses."""


@dataclass(frozen=True)
class GrantLayer:
    """One list of entries a request's rights are intersected over. `entries=None` is the
    universal layer: every item gets `everything` (the env ceiling without an env grant)."""

    entries: tuple[GrantEntry, ...] | None
    source: LayerSource
    label: str = ""
    """How refusals name the layer, such as `grant 7`."""
    everything: Rights = frozenset()


ShelfBooks = Mapping[int, frozenset[int]]


def _meet(values: Iterable[Rights | None]) -> Rights | None:
    """`None` when any value is `None` (outside a layer), else the rights all values share."""
    met: Rights | None = None
    for value in values:
        if value is None:
            return None
        met = value if met is None else met & value
    return met


class _Layer:
    """One layer, resolved with the most specific entry: a page's own entry, its chapter's, its
    book's, the union of the shelf entries holding the book. Pure: shelf lists come in."""

    def __init__(self, layer: GrantLayer, *, read_only: bool) -> None:
        self.source: LayerSource = layer.source
        self.label = layer.label
        self.universal = layer.entries is None
        self.everything: Rights = layer.everything & {"r"} if read_only else layer.everything
        self.entries = tuple(e.read_only() if read_only else e for e in layer.entries or ())
        self.books: dict[int, Rights] = {e.id: e.rights for e in self.entries if e.kind == "book"}
        self.shelves: dict[int, Rights] = {
            e.id: e.rights for e in self.entries if e.kind == "shelf"
        }
        self.chapters: dict[int, Rights] = {
            e.id: e.rights for e in self.entries if e.kind == "chapter"
        }
        self.pages: dict[int, Rights] = {e.id: e.rights for e in self.entries if e.kind == "page"}
        self.readable_shelf_ids = frozenset(
            shelf for shelf, rights in self.shelves.items() if "r" in rights
        )

    def needs_shelves(self, book: int | None) -> bool:
        """Whether resolving book `book` here needs the shelf lists."""
        return book is not None and book not in self.books and bool(self.shelves)

    def book_rights(self, book: int | None, shelf_books: ShelfBooks) -> Rights | None:
        if self.universal:
            return self.everything
        if book is None:
            return None
        if book in self.books:
            return self.books[book]
        held = [
            self.shelves[shelf]
            for shelf, books in shelf_books.items()
            if shelf in self.shelves and book in books
        ]
        return frozenset().union(*held) if held else None

    def item_entry(
        self, kind: Literal["page", "chapter"], item: Mapping[str, Any]
    ) -> tuple[Literal["page", "chapter"], int, Rights] | None:
        item_id = _id(item.get("id"))
        if kind == "page" and item_id in self.pages:
            return "page", item_id, self.pages[item_id]
        chapter_id = item_id if kind == "chapter" else _id(item.get("chapter_id"))
        if chapter_id is not None and chapter_id in self.chapters:
            return "chapter", chapter_id, self.chapters[chapter_id]
        return None

    def item_rights(
        self, kind: Literal["page", "chapter"], item: Mapping[str, Any], shelf_books: ShelfBooks
    ) -> Rights | None:
        if self.universal:
            return self.everything
        if entry := self.item_entry(kind, item):
            return entry[2]
        return self.book_rights(_book_id(item), shelf_books)

    def shelf_rights(self, shelf_id: int) -> Rights | None:
        return self.everything if self.universal else self.shelves.get(shelf_id)

    def book_map(self, shelf_books: ShelfBooks) -> dict[int, Rights] | None:
        """The rights of every book a book or shelf entry covers; `None` when universal."""
        if self.universal:
            return None
        rights: dict[int, Rights] = {}
        for shelf, books in shelf_books.items():
            if shelf not in self.shelves:
                continue
            for book in books:
                rights[book] = rights.get(book, frozenset()) | self.shelves[shelf]
        rights.update(self.books)
        return rights

    def row_rights(
        self, kind: object, row: Mapping[str, Any], books: Mapping[int, Rights] | None
    ) -> Rights | None:
        if self.universal or books is None:
            return self.everything
        if kind in ("bookshelf", "shelf"):
            return self.shelf_rights(_id(row.get("id")) or 0)
        if kind == "book":
            return books.get(_id(row.get("id")) or 0)
        if kind not in ("page", "chapter"):
            return None
        if entry := self.item_entry(kind, row):
            return entry[2]
        if kind == "page" and "chapter_id" not in row and self.chapters:
            return None
        return books.get(_book_id(row) or 0)

    def holds(self, rights: Rights) -> bool:
        """Whether any entry (everything, when universal) holds one of `rights`."""
        if self.universal:
            return bool(self.everything & rights)
        return any(e.rights & rights for e in self.entries)


class BookRights(Mapping[int, Rights]):
    """The rights of every book the scope reaches (each layer's, intersected), as
    `Scope.book_rights_map` gives them; `layers` holds each layer's own map (`None` for a
    universal layer), for `Scope.row_readable`."""

    def __init__(
        self, rights: Mapping[int, Rights], layers: tuple[Mapping[int, Rights] | None, ...]
    ) -> None:
        self._rights = dict(rights)
        self.layers = layers

    def __getitem__(self, book_id: int) -> Rights:
        return self._rights[book_id]

    def __iter__(self) -> Iterator[int]:
        return iter(self._rights)

    def __len__(self) -> int:
        return len(self._rights)


class Scope:
    """The shelves, books, chapters and pages this server may reach: the most specific entry decides
    (page, its chapter, its book, the union of its shelves). Build it with `Scope.from_settings`.

    A scope holds one or more layers (`GrantLayer`); an item's rights are the intersection of
    its rights in each, `None` (outside) when any layer leaves it outside. `Scope(...)` holds the
    env grant alone, or without one the universal layer of the unscoped rights;
    `narrowed(layers)` adds a request's grant and its issuer's allowance in front of it.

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
        self._narrowed = False
        self._variable: GrantVariable = variable
        self._read_only = read_only
        self._unscoped: Rights = _ALL if allow_delete and not read_only else _RCU
        """The rights on every item without a grant."""
        env = GrantLayer(
            None if entries is None else tuple(entries), source="env", everything=self._unscoped
        )
        self._set_layers((_Layer(env, read_only=read_only),))
        self._client = client
        if shelves is None:
            shelves = ShelfIndex(client, refresh_s=refresh_s, retry_s=retry_s, clock=clock)
            shelves.pin(self._all_shelves_ordered())
        self._index = shelves

    def _set_layers(self, layers: tuple[_Layer, ...]) -> None:
        self._layers = layers
        self._entry_layers = tuple(layer for layer in layers if not layer.universal)
        self._all_shelves = frozenset(
            shelf for layer in self._entry_layers for shelf in layer.shelves
        )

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

    def narrowed(self, layers: Sequence[GrantLayer]) -> Scope:
        """A scope for one request: `layers` (its grant, its issuer's allowance) in front of this
        scope's own, read-only mode applied to them, sharing this scope's client and shelf
        index (which does not pin their shelves). Always active."""
        scope = copy.copy(self)
        scope._active = True
        scope._narrowed = True
        own = tuple(
            _Layer(
                GrantLayer(None, source=layer.source, everything=layer.everything & {"r"}),
                read_only=False,
            )
            if layer.universal and self._read_only
            else layer
            for layer in self._layers
        )
        scope._set_layers((*(_Layer(layer, read_only=self._read_only) for layer in layers), *own))
        return scope

    # -- configuration -----------------------------------------------------------------

    @property
    def active(self) -> bool:
        """Whether a grant limits this scope: `BOOKSTACK_MCP_GRANT` or `BOOKSTACK_MCP_SCOPE` is
        set, or the scope was narrowed to a request's grant. Without one nothing is limited."""
        return self._active

    @property
    def per_request(self) -> bool:
        """Whether this is a request's scope from `narrowed` (a grant token's): its refusals
        and what it reports name nothing of the server's own settings."""
        return self._narrowed

    @property
    def variable(self) -> GrantVariable:
        """The setting the env entries come from: `BOOKSTACK_MCP_GRANT` or
        `BOOKSTACK_MCP_SCOPE`, kept by `narrowed`."""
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

    def _layer_name(self, layer: _Layer) -> str:
        """How a refusal names `layer`; the env layer of a narrowed scope as the server alone."""
        if layer.source == "env":
            return "the server" if self._narrowed else f"the server's grant ({self._variable})"
        if layer.source == "allowance":
            return "the allowance of the grant's issuer"
        return layer.label or "this grant"

    def _fix(self, layer: _Layer, kind: GrantKind, item_id: object, rights: Rights) -> str:
        """Who can widen `layer`, and an entry there giving `rights` on an item: never an entry
        of another layer, which would stay capped by this one."""
        letters = f"{kind}:{item_id}={format_rights(rights)}"
        if layer.source == "env" and self._narrowed:
            return _SERVER_REFUSES
        if layer.universal:
            if "d" in rights - layer.everything:
                return "ask the server's operator to allow deletes"
            return "ask the server's operator to turn off read-only mode"
        if layer.source == "env":
            return (
                "ask the server's operator for an entry such as "
                f"{self._suggest(kind, item_id, rights)}"
            )
        if layer.source == "allowance":
            return f"an admin can widen that allowance (an entry such as {letters})"
        return (
            f"ask whoever issued this grant ({self._layer_name(layer)}) to add an entry such as "
            f"{letters}"
        )

    def _within_outer(
        self, index: int, per_layer: Sequence[Rights | None], rights: Rights
    ) -> Rights:
        """`rights` cut to what the layers outside layer `index` give, so that a suggestion for
        that layer holds nothing an outer layer would cap (and the issuer's UI would refuse)."""
        order = _BLAME_ORDER[self._layers[index].source]
        for layer, held in zip(self._layers, per_layer, strict=True):
            if _BLAME_ORDER[layer.source] < order:
                rights = rights & (held or frozenset())
        return rights

    def _blame(self, per_layer: Sequence[Rights | None], need: Right) -> int:
        """The index of the layer a refusal for `need` names: the outermost lacking it."""
        lacking = [i for i, rights in enumerate(per_layer) if rights is None or need not in rights]
        return min(lacking, key=lambda i: _BLAME_ORDER[self._layers[i].source])

    @property
    def grants_write(self) -> bool:
        """Whether every layer allows creating or updating somewhere (always true without a
        grant)."""
        return not self._active or all(layer.holds(frozenset({"c", "u"})) for layer in self._layers)

    @property
    def grants_delete(self) -> bool:
        """Whether every layer allows deleting somewhere; without a grant, whether
        `BOOKSTACK_MCP_ALLOW_DELETE=true` allows it outside read-only mode."""
        if not self._active:
            return "d" in self._unscoped
        return all(layer.holds(frozenset({"d"})) for layer in self._layers)

    @property
    def shelf_ids(self) -> frozenset[int]:
        """The shelves listed in any layer."""
        return self._all_shelves

    def describe(self) -> list[str]:
        """The first layer's entries (the env grant's, or a request's grant) as
        `kind:id=rights`, with read-only mode applied: ids and rights only."""
        return [str(entry) for entry in self._layers[0].entries]

    # -- shelves -----------------------------------------------------------------------

    async def refresh(self) -> list[ShelfStatus]:
        """Read every shelf entry of every layer now and return how each went."""
        return await self._index.refresh(self._all_shelves_ordered())

    def _all_shelves_ordered(self) -> list[int]:
        return list(dict.fromkeys(s for layer in self._entry_layers for s in layer.shelves))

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

    async def _reread_delete_shelves(self, book: int, layers: Iterable[_Layer]) -> None:
        """Read again the shelf entries with `d` of `layers` (those where no entry on the item
        or its book decides) whose cached list holds book `book`, before a real delete: those
        lists alone can make the book deletable, and they may be minutes old. A shelf that
        cannot be read covers no books, as in `refresh`; when the lists are due anyway, all
        shelves are read."""
        await self._index.reread_for_delete(
            book,
            dict.fromkeys(
                shelf_id
                for layer in layers
                for shelf_id, rights in layer.shelves.items()
                if "d" in rights
            ),
        )

    async def _current_shelf_books(self) -> ShelfBooks:
        """The books on each shelf entry, read again first when the lists are too old."""
        if not self._all_shelves:
            return {}
        return await self._index.books(self._all_shelves)

    # -- checks ------------------------------------------------------------------------

    async def _book_layers(self, book_id: object) -> list[Rights | None]:
        """Book `book_id`'s rights in each layer."""
        book = _id(book_id)
        needed = any(layer.needs_shelves(book) for layer in self._entry_layers)
        shelf_books = await self._current_shelf_books() if needed else {}
        return [layer.book_rights(book, shelf_books) for layer in self._layers]

    async def _item_layers(
        self, kind: Literal["page", "chapter"], item: Mapping[str, Any]
    ) -> list[Rights | None]:
        """Page or chapter `item`'s rights in each layer."""
        book = _book_id(item)
        needed = any(
            layer.item_entry(kind, item) is None and layer.needs_shelves(book)
            for layer in self._entry_layers
        )
        shelf_books = await self._current_shelf_books() if needed else {}
        return [layer.item_rights(kind, item, shelf_books) for layer in self._layers]

    async def book_rights(self, book_id: object) -> Rights | None:
        """What the grant allows on book `book_id`: in each layer its book entry's rights, else
        the union of the shelf entries holding it, intersected; `None` when a layer covers it
        not. Without a grant, the unscoped rights. An id that is not an integer is outside."""
        if not self._active:
            return self._unscoped
        if _id(book_id) is None:
            return None
        return _meet(await self._book_layers(book_id))

    def book_entry(self, book_id: int) -> Rights | None:
        """The rights of book `book_id`'s own book entries, intersected over the layers having
        one; `None` without any."""
        held = [layer.books[book_id] for layer in self._entry_layers if book_id in layer.books]
        return _meet(held) if held else None

    def shelf_rights(self, shelf_id: int) -> Rights | None:
        """What the grant allows on shelf `shelf_id` itself (its own entry in each layer,
        intersected); `None` when a layer does not list it. Without a grant, the unscoped
        rights."""
        if not self._active:
            return self._unscoped
        return _meet(layer.shelf_rights(shelf_id) for layer in self._layers)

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

    async def book_rights_map(self) -> BookRights:
        """The rights of every book a book or shelf entry covers in every layer, intersected
        (carve-outs included, as empty rights), with each layer's own map. Empty without a
        grant: check `active`."""
        shelf_books = await self._current_shelf_books()
        maps = tuple(layer.book_map(shelf_books) for layer in self._layers)
        entry_maps = [m for m in maps if m is not None]
        rights: dict[int, Rights] = {}
        if entry_maps:
            for book in entry_maps[0]:
                met = _meet(
                    m.get(book) if m is not None else layer.everything
                    for layer, m in zip(self._layers, maps, strict=True)
                )
                if met is not None:
                    rights[book] = met
        return BookRights(rights, maps)

    def _not_in_grant(
        self,
        what: str,
        verb: str,
        done: str,
        other: tuple[str, str],
        per_layer: Sequence[Rights | None],
    ) -> ScopeError:
        """The error for a write to a book or shelf the caller named outside the grant, naming
        the outermost layer leaving it out (`per_layer`: its rights in each layer)."""
        layer = self._layers[self._blame(per_layer, "r")]
        if self._narrowed and layer.source == "env":
            return ScopeError(
                f"{what} is not available through this grant, so it cannot {verb} {other[0]}: "
                f"{_SERVER_REFUSES}. Nothing was {done}; use a {other[1]}."
            )
        if not self._narrowed:
            return ScopeError(
                f"{what} is not in this server's grant ({self._variable}), so it cannot {verb} "
                f"{other[0]}. Nothing was {done}; use a {other[1]}, or ask the server's operator "
                "to add this one."
            )
        if layer.source == "allowance":
            return ScopeError(
                f"{what} is not in the allowance of the grant's issuer, so it cannot {verb} "
                f"{other[0]}. Nothing was {done}; use a {other[1]}, or ask an admin to add this "
                "one to that allowance."
            )
        name = f"this grant ({layer.label})" if layer.label else "this grant"
        return ScopeError(
            f"{what} is not in {name}, so it cannot {verb} {other[0]}. Nothing was {done}; use a "
            f"{other[1]}, or ask whoever issued {name} to add this one."
        )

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
        book in every layer, first read again the shelf entries with `d` it is on.

        - `via` names the item `book_id` was read from, or `book` for the book itself; outside
          the grant that item looks missing.
        - Without `via` the caller named the book: outside the grant a read fails like a missing
          book; anything else raises `ScopeError` saying the book is not in the grant.
        - With `r` but not `need`: `ScopeError` naming the missing right and the layer lacking
          it.
        """
        book = _id(book_id)
        if fresh and need == "d" and self._active and book is not None:
            undecided = [layer for layer in self._entry_layers if book not in layer.books]
            if undecided:
                await self._reread_delete_shelves(book, undecided)
        if not self._active:
            per_layer: list[Rights | None] = [self._unscoped]
        elif book is None:
            per_layer = [None]
        else:
            per_layer = await self._book_layers(book)
        rights = _meet(per_layer)
        if rights is None or "r" not in rights:
            if need != "r" and via is None:
                verb, done = _RIGHT_WORDS[need]
                raise self._not_in_grant(
                    f"Book {book_id}",
                    verb,
                    done,
                    ("there", f"book the grant allows {verb} in"),
                    per_layer,
                )
            raise not_found(via or "book")
        if need not in rights:
            raise self._lacks(f"Book {book_id}", need, per_layer, ("book", book_id))

    def _lacks(
        self,
        item: str,
        need: Right,
        per_layer: Sequence[Rights | None],
        entry: tuple[GrantKind, object],
        entries: Sequence[tuple[GrantKind, object] | None] | None = None,
    ) -> ScopeError:
        """The error for `need` missing, naming the outermost layer lacking it; `per_layer`
        holds the item's rights in each layer (one value without a grant), `entry` the item an
        entry would name, or `entries` one per layer."""
        verb, done = _RIGHT_WORDS[need]
        if not self._active and need == "d":
            # Without a grant the unscoped rights always hold r, c and u, so only `d` can be
            # missing; any other right falls through to the general message.
            return ScopeError(_DELETES_OFF_TEXT)
        index = self._blame(per_layer, need) if self._active else 0
        layer = self._layers[index]
        rights = per_layer[index] or frozenset()
        kind, item_id = (entries[index] if entries else None) or entry
        if self._narrowed and layer.source == "env":
            return ScopeError(
                f"{item} does not allow {verb}: {_SERVER_REFUSES}. Nothing was {done}."
            )
        if layer.universal and need == "d":
            return ScopeError(_DELETES_OFF_TEXT)
        if layer.universal:  # only read-only mode takes a right from the unscoped ones
            return ScopeError(
                f"{item} does not allow {verb} on this server: it runs in read-only mode "
                f"(BOOKSTACK_MCP_READ_ONLY=true). Nothing was {done}."
            )
        if not self._narrowed:
            return ScopeError(
                f"{item} does not allow {verb} on this server: its grant gives "
                f"{format_rights(rights)}, not {need}. Nothing was {done}; ask the server's "
                f"operator for an entry such as {self._suggest(kind, item_id, rights | {need})} "
                "if that should be allowed."
            )
        where = "on this server" if layer.source == "env" else "through this grant"
        wanted = self._within_outer(index, per_layer, rights) | {need}
        return ScopeError(
            f"{item} does not allow {verb} {where}: {self._layer_name(layer)} gives "
            f"{format_rights(rights)}, not {need}. Nothing was {done}; "
            f"{self._fix(layer, kind, item_id, wanted)} if that should be allowed."
        )

    def require_shelf(self, shelf_id: int, *, need: Right = "r") -> None:
        """Pass when shelf `shelf_id` has its own entry with `need` in every layer (any shelf
        without a grant; `d` then only when deletes are allowed). Outside the grant a read fails
        like a missing shelf; anything else raises `ScopeError` saying the shelf is not in the
        grant."""
        if not self._active:
            if need not in self._unscoped:
                raise self._lacks(f"Shelf {shelf_id}", need, [self._unscoped], ("shelf", shelf_id))
            return
        per_layer = [layer.shelf_rights(shelf_id) for layer in self._layers]
        rights = _meet(per_layer)
        if rights is None or "r" not in rights:
            if need != "r":
                verb, done = _RIGHT_WORDS[need]
                raise self._not_in_grant(
                    f"Shelf {shelf_id}",
                    verb,
                    done,
                    ("it", "shelf the grant allows that on"),
                    per_layer,
                )
            raise not_found("shelf")
        if need not in rights:
            raise self._lacks(f"Shelf {shelf_id}", need, per_layer, ("shelf", shelf_id))

    async def require_join(self, book_id: int, shelf_id: int) -> None:
        """Pass when book `book_id` may join shelf `shelf_id`: `u` on the book, and in each layer
        where the shelf has an entry and no book entry decides for the book, the shelf's rights
        must already be the book's there (on the shelf it gets their union, and no write may
        widen what a book allows in any layer). Leaving needs `u` only."""
        await self.require(book_id, need="u")
        if not self._active:
            return
        layers = [
            layer
            for layer in self._entry_layers
            if shelf_id in layer.shelves and book_id not in layer.books
        ]
        if not layers:
            return
        shelf_books = await self._current_shelf_books()
        outer_rights = [layer.book_rights(book_id, shelf_books) for layer in self._layers]
        for layer in sorted(layers, key=lambda layer: _BLAME_ORDER[layer.source]):
            current = layer.book_rights(book_id, shelf_books) or frozenset()
            if not (extra := layer.shelves[shelf_id] - current):
                continue
            if not self._narrowed:
                raise ScopeError(
                    f"Book {book_id} cannot join shelf {shelf_id}: on it, the grant would allow "
                    f"{format_rights(current | extra)} in the book, where it allows only "
                    f"{format_rights(current)} now. Nothing was written; leave the book off this "
                    "shelf, or ask the server's operator for an entry such as "
                    f"{self._suggest('book', book_id, current | extra)} if that should be "
                    "allowed."
                )
            if layer.source == "env":
                raise ScopeError(
                    f"Book {book_id} cannot join shelf {shelf_id}: {_SERVER_REFUSES}. Nothing "
                    "was written; leave the book off this shelf."
                )
            # An inner layer gets the book's rights pinned by a book entry, cut to what the
            # outer layers give.
            pin = self._within_outer(self._layers.index(layer), outer_rights, current)
            raise ScopeError(
                f"Book {book_id} cannot join shelf {shelf_id}: on it, {self._layer_name(layer)} "
                f"would allow {format_rights(current | extra)} in the book, where it allows only "
                f"{format_rights(current)} now. Nothing was written; leave the book off this "
                f"shelf, or {self._fix(layer, 'book', book_id, pin)} if that should be allowed."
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
        chapter, else the book), and the item's rights there no wider than now in any layer,
        judged on freshly read shelves. Nothing moves, and nothing is checked, when the book and
        the chapter stay the same. Outside the grant the item looks missing; the destination
        does too with `to_via`, else `ScopeError` says it is not in the grant. `to_chapter` is
        for a page only (`ValueError` otherwise)."""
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
        moved = {**item, "book_id": to_book}
        if kind == "page":
            moved["chapter_id"] = to_chapter_id
        shelf_books = await self._current_shelf_books()
        for layer in sorted(self._entry_layers, key=lambda layer: _BLAME_ORDER[layer.source]):
            before = layer.item_rights(kind, item, shelf_books) or frozenset()
            after = layer.item_rights(kind, moved, shelf_books) or frozenset()
            if extra := after - before:
                raise self._widening_move(layer, kind, item, to_book, to_chapter_id, before, extra)

    def _widening_move(
        self,
        layer: _Layer,
        kind: Literal["page", "chapter"],
        item: Mapping[str, Any],
        to_book: object,
        to_chapter_id: int,
        before: Rights,
        extra: Rights,
    ) -> ScopeError:
        """The error for a move giving `item` `extra` rights in `layer`."""
        from_book = _book_id(item)
        from_chapter = _id(item.get("chapter_id")) if kind == "page" else None
        source = (
            f"chapter {from_chapter} in book {from_book}" if from_chapter else f"book {from_book}"
        )
        target = (
            f"chapter {to_chapter_id} in book {to_book}" if to_chapter_id else f"book {to_book}"
        )
        # The item's own entry travels with it and keeps its rights as they are; a page entry
        # never holds c.
        kept = before - {"c"} if kind == "page" else before
        if self._narrowed and layer.source == "env":
            return ScopeError(
                f"{kind.capitalize()} {item.get('id')} cannot move from {source} to {target}: "
                f"{_SERVER_REFUSES}. Nothing was written; copy the content into the new place "
                "instead."
            )
        if layer.source == "env" and self._variable == "BOOKSTACK_MCP_SCOPE":
            # Shelf and book entries only: the source book's mode would have to widen.
            label = self._suggest("book", from_book, before | extra)
            fix = f"ask the server's operator for an entry such as {label}"
        else:
            fix = self._fix(layer, kind, item.get("id"), kept)
        who = "the grant" if not self._narrowed else self._layer_name(layer)
        return ScopeError(
            f"{kind.capitalize()} {item.get('id')} cannot move from {source} to {target}: "
            f"{who} allows {format_rights(extra)} more in {target} than in {source}. "
            f"Nothing was written; copy the content into the new place instead, or {fix} if "
            "moving should be allowed."
        )

    @property
    def has_item_entries(self) -> bool:
        """Whether any layer has a chapter or page entry. Then a book's contents can differ from
        the book's own rights, so no list or search inside a book may be passed through
        unfiltered."""
        return any(layer.chapters or layer.pages for layer in self._entry_layers)

    async def item_rights(
        self, kind: Literal["page", "chapter"], item: Mapping[str, Any]
    ) -> Rights | None:
        """What the grant allows on page or chapter `item` (as read from BookStack, with its
        `id`, `book_id` and, for a page, `chapter_id`): in each layer its own entry, else (a
        page) its chapter's, else its book's rights, intersected. `None` when a layer covers it
        not."""
        if not self._active:
            return self._unscoped
        return _meet(await self._item_layers(kind, item))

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
        `fresh` with `need="d"`: re-read the `d` shelf entries first, of each layer where no
        entry on the item, its chapter or its book decides."""
        book = _book_id(item)
        if fresh and need == "d" and self._active and book is not None:
            undecided = [
                layer
                for layer in self._entry_layers
                if book not in layer.books and layer.item_entry(kind, item) is None
            ]
            if undecided:
                await self._reread_delete_shelves(book, undecided)
        per_layer = await self._item_layers(kind, item) if self._active else [self._unscoped]
        rights = _meet(per_layer)
        if rights is None or "r" not in rights:
            raise not_found(via or kind)
        if need not in rights:
            name = f"Book {book}"
            labels: list[tuple[GrantKind, object] | None] = []
            for layer in self._layers:
                entry = layer.item_entry(kind, item)
                labels.append((entry[0], entry[1]) if entry else None)
            index = self._blame(per_layer, need) if self._active else 0
            if (label := labels[index]) is not None:
                name = f"{label[0].capitalize()} {label[1]}"
            # Without an entry on the item, the book's rights decide: name the book, as
            # `require` does.
            raise self._lacks(name, need, per_layer, ("book", book), labels)

    async def require_contents(
        self,
        kind: Literal["book", "chapter"],
        item_id: int,
        contents: Sequence[Mapping[str, Any]],
        *,
        need: Literal["u", "d"],
    ) -> None:
        """Pass when every chapter and page in `contents` (dicts with `type`, `id`, `book_id`,
        `chapter_id`) that a page or chapter entry decides for in some layer allows `need`
        (its rights intersected over the layers): `d` before deleting the book or chapter, `u`
        before moving a chapter (and its pages) to another book. Items without such an entry
        follow the container's own rights, which the caller checked. An item the grant hides
        (an entry with empty rights in any layer, its own or its chapter's) blocks it too, and
        the refusal names neither it nor its id; a visible one is named, and checked first.
        Passes at once without chapter or page entries."""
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
        hidden: _Layer | None = None
        for row in contents:
            row_kind = row.get("type", "page")
            if row_kind not in ("page", "chapter"):
                continue
            if all(layer.item_entry(row_kind, row) is None for layer in self._entry_layers):
                continue
            per_layer = await self._item_layers(row_kind, row)
            rights = _meet(per_layer)
            if rights is None or "r" not in rights:
                hiding = self._layers[self._blame(per_layer, "r")]
                if hidden is None or _BLAME_ORDER[hiding.source] < _BLAME_ORDER[hidden.source]:
                    hidden = hiding
                continue
            if need in rights:
                continue
            index = self._blame(per_layer, need)
            layer = self._layers[index]
            held = per_layer[index] or frozenset()
            entry = layer.item_entry(row_kind, row)
            entry_kind: GrantKind = entry[0] if entry else "book"
            entry_id = entry[1] if entry else _book_id(row)
            wanted = self._within_outer(index, per_layer, held) | {need}
            if self._narrowed and layer.source == "env":
                raise ScopeError(
                    f"{kind.capitalize()} {item_id} cannot be {action}: {row_kind} "
                    f"{row.get('id')} inside it does not allow {_RIGHT_WORDS[need][0]}: "
                    f"{_SERVER_REFUSES}. Nothing was {done}; {instead}."
                )
            if not self._narrowed:
                raise ScopeError(
                    f"{kind.capitalize()} {item_id} cannot be {action}: {row_kind} "
                    f"{row.get('id')} inside it has a grant entry without {need} ({entry_kind}:"
                    f"{entry_id}={format_rights(held)}). Nothing was {done}; {instead}, or ask "
                    f"the server's operator for {need} there (an entry such as "
                    f"{self._suggest(entry_kind, entry_id, held | {need})})."
                )
            raise ScopeError(
                f"{kind.capitalize()} {item_id} cannot be {action}: {row_kind} {row.get('id')} "
                f"inside it has an entry without {need} in {self._layer_name(layer)} "
                f"({entry_kind}:{entry_id}={format_rights(held)}). Nothing was {done}; "
                f"{instead}, or {self._fix(layer, entry_kind, entry_id, wanted)}."
            )
        if hidden is not None:
            if hidden.source == "allowance":
                ask = "ask an admin to change the allowance of the grant's issuer."
            elif hidden.source == "grant":
                ask = f"ask whoever issued this grant ({self._layer_name(hidden)}) to change it."
            elif self._narrowed:
                raise ScopeError(
                    f"{kind.capitalize()} {item_id} cannot be {action}: it holds an item this "
                    f"grant cannot reach, which BookStack would {carried}; {_SERVER_REFUSES}. "
                    f"Nothing was {done}; {instead}."
                )
            else:
                ask = "ask the server's operator to change the grant."
            raise ScopeError(
                f"{kind.capitalize()} {item_id} cannot be {action}: it holds an item the grant "
                f"hides, which BookStack would {carried}. Nothing was {done}; {instead}, or {ask}"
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
        """The shelves with their own entry allowing `r` in every layer (none when a universal
        layer lacks `r`)."""
        if not self._entry_layers or any(
            layer.universal and "r" not in layer.everything for layer in self._layers
        ):
            return frozenset()
        return frozenset.intersection(*(layer.readable_shelf_ids for layer in self._entry_layers))

    def row_readable(
        self, kind: object, row: Mapping[str, Any], books: Mapping[int, Rights]
    ) -> bool:
        """Whether a list row or search hit of `kind` (`page`, `chapter`, `book`, `bookshelf` or
        `shelf`) may be shown, given `book_rights_map()`: readable in every layer. A page row
        without a `chapter_id` field is left out while a layer has chapter entries and no page
        entry of it decides for it (it cannot be resolved without a read). A plain mapping
        stands for the map of the only layer with entries (`TypeError` with several)."""
        if kind not in ("bookshelf", "shelf", "book", "page", "chapter"):
            return False
        if isinstance(books, BookRights) and len(books.layers) == len(self._layers):
            maps = books.layers
        elif len(self._entry_layers) > 1:
            raise TypeError("pass the BookRights of book_rights_map() to a scope with layers")
        else:
            maps = tuple(None if layer.universal else books for layer in self._layers)
        rights = _meet(
            layer.row_rights(kind, row, m) for layer, m in zip(self._layers, maps, strict=True)
        )
        return rights is not None and "r" in rights

    def search_hit_in_scope(self, hit: Mapping[str, Any], books: Mapping[int, Rights]) -> bool:
        """Whether a `/api/search` hit is in the grant, given `book_rights_map()`. BookStack
        leaves null fields out of a hit, so a page's without `chapter_id` (and `chapter`) is at
        the top of its book."""
        if hit.get("type") == "page" and "chapter" not in hit:
            hit = {"chapter_id": 0, **hit}
        return self.row_readable(hit.get("type"), hit, books)

    # -- lists -------------------------------------------------------------------------

    async def scan_list(
        self,
        path: str,
        *,
        keep: Callable[[dict[str, Any]], bool],
        sort: str | None = None,
        filters: Mapping[str, ParamValue] | None = None,
        max_requests: int = SCAN_MAX_REQUESTS,
    ) -> ScanResult:
        """Read the list endpoint `path` 500 rows at a time and keep the rows `keep` accepts.

        For lists BookStack cannot filter by book: the tool filters, then pages the kept rows
        itself. Stops at the end of the list or after `max_requests` requests; then
        `complete` is false, and the tool must say in a note what was left unchecked.
        """
        rows: list[dict[str, Any]] = []
        read = 0
        for sent in range(1, max_requests + 1):
            page = await self._client.list_page(
                path, count=MAX_COUNT, offset=read, sort=sort, filters=filters
            )
            rows += [row for row in page.data if keep(row)]
            read += len(page.data)
            if len(page.data) < MAX_COUNT or read >= page.total:
                return ScanResult(rows, complete=True, read=read, requests=sent)
        logger.warning(
            "stopped reading a list for the grant; later items are left out",
            extra={"path": path, "count": read},
        )
        return ScanResult(rows, complete=False, read=read, requests=max_requests)
