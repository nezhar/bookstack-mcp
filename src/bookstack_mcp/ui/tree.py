"""Items for the grant editor, read through a picker scope (`accounts.grants.picker_scope`).

A hidden or missing item raises `BookStackNotFound` alike, so the editor cannot tell them
apart. Names from BookStack are untrusted: templates show them escaped."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from bookstack_mcp.client import BookStackClient, BookStackNotFound, ListPage
from bookstack_mcp.client.endpoints import (
    BOOKS_LIST,
    BOOKS_READ,
    CHAPTERS_READ,
    PAGES_READ,
    SHELVES_LIST,
    SHELVES_READ,
)
from bookstack_mcp.config import GrantEntry, GrantKind, Rights, format_rights
from bookstack_mcp.scope import Scope, not_found

__all__ = [
    "NAME_MAX",
    "OWN_MAX",
    "PAGE_SIZE",
    "Read",
    "Reads",
    "TooManyReads",
    "TreeLevel",
    "TreeRow",
    "level_query",
    "read_item",
    "resolve_item",
    "rights_on",
    "tree_level",
]

NAME_MAX = 200
"""The longest item name kept as an entry's label, or shown in the picker."""

PAGE_SIZE = 100
"""Shelves and books the picker's root reads from each BookStack list per page."""

OWN_MAX = 10
"""The most items the root lists from a user's own allowance entries (one read each)."""

ROOT_QUERY = "browse=1"

_READS = {"page": PAGES_READ, "chapter": CHAPTERS_READ, "book": BOOKS_READ, "shelf": SHELVES_READ}

Read = Callable[[GrantKind, int], Awaitable[Mapping[str, Any]]]
"""Reads an item from BookStack (`read_item`, or a caller's counted and cached version)."""


def _name(item: Mapping[str, Any]) -> str:
    name = item.get("name")
    return name[:NAME_MAX] if isinstance(name, str) else ""


async def read_item(client: BookStackClient, kind: GrantKind, item_id: int) -> Mapping[str, Any]:
    """`GET` the item; `BookStackNotFound` when BookStack has none (or answers no object)."""
    item = await client.get_json(_READS[kind].path(item_id))
    if not isinstance(item, Mapping):
        raise not_found(kind)
    return item


async def rights_on(
    scope: Scope, kind: GrantKind, item_id: int, item: Mapping[str, Any]
) -> Rights | None:
    """`scope`'s rights on the item, `None` unless they include `r`. A book or shelf needs no
    `item` (pass `{}`); a page or chapter needs it as read (`book_id`, `chapter_id`)."""
    if kind == "book":
        rights = await scope.book_rights(item_id)
    elif kind == "shelf":
        rights = scope.shelf_rights(item_id)
    else:
        rights = await scope.item_rights(kind, item)
    return rights if rights is not None and "r" in rights else None


async def resolve_item(
    client: BookStackClient,
    scope: Scope,
    kind: GrantKind,
    item_id: int,
    *,
    read: Read | None = None,
) -> tuple[str, Rights]:
    """Read item `kind`/`item_id` (with `read`, else `read_item`) and return its name (cut to
    `NAME_MAX` characters) and `scope`'s rights on it, which include `r`. Raises
    `BookStackNotFound` when BookStack has no such item or `scope` cannot read it. A book or
    shelf `scope` cannot read is not read from BookStack at all."""

    async def plain(kind: GrantKind, item_id: int) -> Mapping[str, Any]:
        return await read_item(client, kind, item_id)

    reader = read or plain
    rights: Rights | None
    if kind in ("book", "shelf"):
        rights = await rights_on(scope, kind, item_id, {})
        if rights is None:
            raise not_found(kind)
        item = await reader(kind, item_id)
    else:
        item = await reader(kind, item_id)
        rights = await rights_on(scope, kind, item_id, item)
        if rights is None:
            raise not_found(kind)
    return _name(item), rights


class TooManyReads(Exception):
    """The user's `ReadLimit` is used up: no BookStack request was sent."""


class Reads:
    """A request's BookStack reads, each counted with `take` (a user's `ReadLimit`) before it
    is sent; an item is read once per request (a missing one too)."""

    def __init__(self, client: BookStackClient, take: Callable[[], bool] = lambda: True) -> None:
        self._client = client
        self._take = take
        self._items: dict[tuple[GrantKind, int], Mapping[str, Any] | BookStackNotFound] = {}

    def _spend(self) -> None:
        if not self._take():
            raise TooManyReads

    async def __call__(self, kind: GrantKind, item_id: int) -> Mapping[str, Any]:
        key = (kind, item_id)
        if key not in self._items:
            self._spend()
            try:
                self._items[key] = await read_item(self._client, kind, item_id)
            except BookStackNotFound as missing:
                self._items[key] = missing
        found = self._items[key]
        if isinstance(found, BookStackNotFound):
            raise found
        return found

    async def list_page(self, path: str, *, offset: int) -> ListPage:
        """One page of list `path`, `PAGE_SIZE` rows sorted by name."""
        self._spend()
        return await self._client.list_page(path, count=PAGE_SIZE, offset=offset, sort="name")


@dataclass(frozen=True)
class TreeRow:
    """An item the picker scope can read: its name (cut, untrusted) and the rights the scope
    gives on it."""

    kind: GrantKind
    id: int
    name: str
    rights: str
    opens: bool
    """Whether it has a level below (shelf, book, chapter)."""

    @property
    def query(self) -> str:
        """The query string of its level."""
        return level_query(**{self.kind: self.id})


@dataclass(frozen=True)
class TreeLevel:
    """One level of the picker. Never holds the name or id of an item the scope hides."""

    title: str
    """`Library`, `Shelf <name>`, `Book <name>` (`Book <id>` when the book is hidden),
    `Chapter <name>`."""
    rows: list[TreeRow]
    query: str
    """This level's query string."""
    up: str | None
    """The parent level's query string; `None` at the root."""
    more: int | None = None
    """The next page's offset at the root, when a BookStack list had more rows."""
    notes: list[str] = field(default_factory=list)


def level_query(
    *,
    shelf: int | None = None,
    book: int | None = None,
    chapter: int | None = None,
    page: int | None = None,
    offset: int = 0,
) -> str:
    """The editor's query string for a level (a page has none: its book's)."""
    if shelf is not None:
        return f"shelf={shelf}"
    if book is not None:
        return f"book={book}"
    if chapter is not None:
        return f"chapter={chapter}"
    return f"{ROOT_QUERY}&offset={offset}" if offset else ROOT_QUERY


def _dicts(value: object) -> list[dict[str, Any]]:
    return [v for v in value if isinstance(v, dict)] if isinstance(value, list) else []


def _row_id(row: Mapping[str, Any]) -> int | None:
    value = row.get("id")
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else None


async def _row(
    scope: Scope, kind: GrantKind, row: Mapping[str, Any], item: Mapping[str, Any] | None = None
) -> TreeRow | None:
    """`row` as a `TreeRow`, `None` when the scope cannot read it (or it is a draft)."""
    item_id = _row_id(row)
    if item_id is None or row.get("draft"):
        return None
    rights = await rights_on(scope, kind, item_id, item if item is not None else row)
    if rights is None:
        return None
    return TreeRow(kind, item_id, _name(row), format_rights(rights), kind != "page")


async def _root(
    client: BookStackClient,
    scope: Scope,
    reads: Reads,
    offset: int,
    own_entries: Sequence[GrantEntry],
) -> TreeLevel:
    rows: list[TreeRow] = []
    notes: list[str] = []
    if offset == 0:
        own = [e for e in own_entries if e.kind in ("chapter", "page") and "r" in e.rights]
        for entry in own[:OWN_MAX]:
            try:
                name, rights = await resolve_item(client, scope, entry.kind, entry.id, read=reads)
            except BookStackNotFound:
                continue
            rows.append(
                TreeRow(entry.kind, entry.id, name, format_rights(rights), entry.kind != "page")
            )
        if len(own) > OWN_MAX:
            notes.append(
                f"Your allowance names {len(own) - OWN_MAX} more chapters or pages by their own "
                "entry than are listed here: add those by id."
            )
    # Skip a list the scope cannot read anything of: no request at all.
    read_shelves = not scope.active or bool(scope.readable_shelf_ids)
    read_books = not scope.active or bool(await scope.readable_books())
    full = False
    lists: tuple[tuple[GrantKind, bool, str], ...] = (
        ("shelf", read_shelves, SHELVES_LIST.path()),
        ("book", read_books, BOOKS_LIST.path()),
    )
    for kind, wanted, path in lists:
        if not wanted:
            continue
        listed = await reads.list_page(path, offset=offset)
        full = full or len(listed.data) >= PAGE_SIZE
        for raw in listed.data:
            if (row := await _row(scope, kind, raw, {})) is not None:
                rows.append(row)
    if full:
        # BookStack's totals count what the scope hides: never shown, nor used.
        notes.append(
            f"This page checked BookStack's shelves and books {offset + 1} to "
            f"{offset + PAGE_SIZE} by name, and lists only those you may grant; BookStack may "
            "list more, so continue on the next page."
        )
    return TreeLevel(
        title="Library",
        rows=rows,
        query=level_query(offset=offset),
        up=None,
        more=offset + PAGE_SIZE if full else None,
        notes=notes,
    )


async def _shelf(scope: Scope, reads: Reads, shelf_id: int) -> TreeLevel:
    scope.require_shelf(shelf_id)  # before reading: a hidden shelf is not read
    shelf = await reads("shelf", shelf_id)
    rows = [
        row for raw in _dicts(shelf.get("books")) if (row := await _row(scope, "book", raw, {}))
    ]
    return TreeLevel(f"Shelf {_name(shelf)}", rows, level_query(shelf=shelf_id), ROOT_QUERY)


async def _book(scope: Scope, reads: Reads, book_id: int) -> TreeLevel:
    rights = await rights_on(scope, "book", book_id, {})
    if rights is None and not (scope.active and scope.has_item_entries):
        raise not_found("book")  # nothing in it can be readable: not read
    book = await reads("book", book_id)
    rows: list[TreeRow] = []
    for raw in _dicts(book.get("contents")):
        kind = raw.get("type")
        if kind == "chapter":
            chapter = {**raw, "book_id": book_id}
            if (row := await _row(scope, "chapter", chapter)) is not None:
                rows.append(row)
                continue
            # A chapter the scope hides may hold pages with their own entry: list those here.
            for page in _dicts(raw.get("pages")):
                item = {**page, "book_id": book_id, "chapter_id": raw.get("id")}
                if (row := await _row(scope, "page", item)) is not None:
                    rows.append(row)
        elif kind == "page":
            item = {"chapter_id": 0, **raw, "book_id": book_id}
            if (row := await _row(scope, "page", item)) is not None:
                rows.append(row)
    if rights is None and not rows:
        raise not_found("book")  # as a missing book: the scope reads nothing in it
    title = f"Book {_name(book)}" if rights is not None else f"Book {book_id}"
    return TreeLevel(title, rows, level_query(book=book_id), ROOT_QUERY)


async def _chapter(scope: Scope, reads: Reads, chapter_id: int) -> TreeLevel:
    chapter = await reads("chapter", chapter_id)
    if await rights_on(scope, "chapter", chapter_id, chapter) is None:
        raise not_found("chapter")
    book_id = chapter.get("book_id")
    rows = [
        row
        for raw in _dicts(chapter.get("pages"))
        if (row := await _row(scope, "page", {**raw, "book_id": book_id, "chapter_id": chapter_id}))
    ]
    up = level_query(book=book_id) if isinstance(book_id, int) else ROOT_QUERY
    return TreeLevel(f"Chapter {_name(chapter)}", rows, level_query(chapter=chapter_id), up)


async def tree_level(
    client: BookStackClient,
    scope: Scope,
    *,
    shelf: int | None = None,
    book: int | None = None,
    chapter: int | None = None,
    offset: int = 0,
    own_entries: Sequence[GrantEntry] = (),
    reads: Reads | None = None,
) -> TreeLevel:
    """One level of the picker, read through `scope` (the picker scope): the root (shelves and
    books, `PAGE_SIZE` of each BookStack list from `offset`, plus the chapters and pages
    `own_entries` name, at offset 0), a shelf's books, a book's chapters and pages, or a
    chapter's pages. Rows the scope cannot read are dropped. A shelf, book or chapter the scope
    cannot read raises `BookStackNotFound`, as a missing one does; a book the scope cannot read
    opens only when it holds a readable chapter or page, under its id. Every BookStack request
    goes through `reads` (counted; `TooManyReads` when used up)."""
    reads = reads or Reads(client)
    if shelf is not None:
        return await _shelf(scope, reads, shelf)
    if book is not None:
        return await _book(scope, reads, book)
    if chapter is not None:
        return await _chapter(scope, reads, chapter)
    return await _root(client, scope, reads, offset, own_entries)
