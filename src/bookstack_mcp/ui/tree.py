"""Items for the grant editor, read through a picker scope (`accounts.grants.picker_scope`).

A hidden or missing item raises `BookStackNotFound` alike, so the editor cannot tell them
apart. Names from BookStack are untrusted: templates show them escaped."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from bookstack_mcp.client import BookStackClient, BookStackError, BookStackNotFound, ListPage
from bookstack_mcp.client.endpoints import (
    BOOKS_LIST,
    BOOKS_READ,
    CHAPTERS_READ,
    PAGES_READ,
    SHELVES_LIST,
    SHELVES_READ,
)
from bookstack_mcp.client.http import MAX_COUNT
from bookstack_mcp.config import GrantEntry, GrantKind, Rights, format_rights
from bookstack_mcp.scope import Scope, not_found

__all__ = [
    "NAME_MAX",
    "OWN_MAX",
    "PAGE_SIZE",
    "SCAN_REQUESTS",
    "Read",
    "Reads",
    "TooManyReads",
    "TreeLevel",
    "TreeRow",
    "item_name",
    "level_query",
    "positive_id",
    "read_item",
    "resolve_item",
    "rights_on",
    "tree_level",
    "tree_row",
]

NAME_MAX = 200
"""The longest item name kept as an entry's label, or shown in the picker."""

PAGE_SIZE = 100
"""Shelves and books the picker's root reads from each BookStack list per page."""

SCAN_REQUESTS = 4
"""The most requests (of `MAX_COUNT` rows) the root reads of each BookStack list under a
grant, to find the rows the picker scope keeps."""

OWN_MAX = 10
"""The most items the root lists from a user's own allowance entries (one read each)."""

ROOT_QUERY = "browse=1"

_READS = {"page": PAGES_READ, "chapter": CHAPTERS_READ, "book": BOOKS_READ, "shelf": SHELVES_READ}

Read = Callable[[GrantKind, int], Awaitable[Mapping[str, Any]]]
"""Reads an item from BookStack (`read_item`, or a caller's counted and cached version)."""


def item_name(item: Mapping[str, Any]) -> str:
    """The item's name, cut to `NAME_MAX` characters; empty without one."""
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
    return item_name(item), rights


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

    async def list_page(
        self,
        path: str,
        *,
        offset: int,
        count: int = PAGE_SIZE,
        sort: str = "name",
        filters: Mapping[str, str | bool] | None = None,
    ) -> ListPage:
        """One page of list `path`: `count` rows matching `filters`, by `sort`."""
        self._spend()
        return await self._client.list_page(
            path, count=count, offset=offset, sort=sort, filters=filters
        )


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


def positive_id(value: object) -> int | None:
    """A positive integer id (never a boolean), else `None`."""
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else None


def _row_id(row: Mapping[str, Any]) -> int | None:
    return positive_id(row.get("id"))


async def tree_row(
    scope: Scope, kind: GrantKind, row: Mapping[str, Any], item: Mapping[str, Any] | None = None
) -> TreeRow | None:
    """`row` as a `TreeRow`, `None` when the scope cannot read it (or it is a draft)."""
    item_id = _row_id(row)
    if item_id is None or row.get("draft"):
        return None
    rights = await rights_on(scope, kind, item_id, item if item is not None else row)
    if rights is None:
        return None
    return TreeRow(kind, item_id, item_name(row), format_rights(rights), kind != "page")


async def _own_rows(
    client: BookStackClient, scope: Scope, reads: Reads, own_entries: Sequence[GrantEntry]
) -> tuple[list[TreeRow], list[str]]:
    """The chapters and pages `own_entries` name with `r` (at most `OWN_MAX`), each read and
    checked through `scope`; one BookStack cannot read now is left out with a note."""
    rows: list[TreeRow] = []
    notes: list[str] = []
    own = [e for e in own_entries if e.kind in ("chapter", "page") and "r" in e.rights]
    failed = False
    for entry in own[:OWN_MAX]:
        try:
            name, rights = await resolve_item(client, scope, entry.kind, entry.id, read=reads)
        except BookStackNotFound:
            continue
        except BookStackError:
            failed = True
            continue
        rows.append(
            TreeRow(entry.kind, entry.id, name, format_rights(rights), entry.kind != "page")
        )
    if failed:
        notes.append(
            "Some chapters or pages your allowance names could not be read from BookStack just "
            "now and are left out: try again in a moment, or add them by id."
        )
    if len(own) > OWN_MAX:
        notes.append(
            f"Your allowance names {len(own) - OWN_MAX} more chapters or pages by their own "
            "entry than are listed here: add those by id."
        )
    return rows, notes


async def _scan(
    scope: Scope, reads: Reads, kind: GrantKind, path: str, want: int
) -> tuple[list[TreeRow], bool, int]:
    """Read list `path` by name, `MAX_COUNT` rows a request, keeping the rows `scope` can
    read, until its end, `want` kept rows or `SCAN_REQUESTS` requests. Returns the kept rows,
    whether the bound cut the reading short (fewer than `want` kept, more in the list), and
    how many rows were read."""
    rows: list[TreeRow] = []
    read = 0
    for _ in range(SCAN_REQUESTS):
        listed = await reads.list_page(path, offset=read, count=MAX_COUNT)
        for raw in listed.data:
            if (row := await tree_row(scope, kind, raw, {})) is not None:
                rows.append(row)
        read += len(listed.data)
        # The end is a short page, never BookStack's total, which counts hidden rows.
        if len(listed.data) < MAX_COUNT or len(rows) >= want:
            return rows, False, read
    return rows, True, read


_LIST_NAMES: Mapping[GrantKind, str] = {"shelf": "shelves", "book": "books"}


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
        rows, notes = await _own_rows(client, scope, reads, own_entries)
    lists: tuple[tuple[GrantKind, str], ...] = (
        ("shelf", SHELVES_LIST.path()),
        ("book", BOOKS_LIST.path()),
    )
    more: int | None = None
    if scope.active:
        # Page over the rows the scope keeps, so that what a page shows, and whether a next
        # page exists, never depends on the rows it hides. A list the scope can read nothing
        # of is not read at all.
        wanted = {
            "shelf": bool(scope.readable_shelf_ids),
            "book": bool(await scope.readable_books()),
        }
        want = offset + PAGE_SIZE + 1
        kept: list[TreeRow] = []
        for kind, path in lists:
            if not wanted[kind] or len(kept) >= want:
                continue
            found, cut, read = await _scan(scope, reads, kind, path, want - len(kept))
            kept += found
            if cut:
                what = _LIST_NAMES[kind]
                notes.append(
                    f"BookStack lists more than {read} {what}; only the first {read} {what} by "
                    f"name were checked, so {what} you may grant after those are not listed "
                    "here: add them by id."
                )
        rows += kept[offset : offset + PAGE_SIZE]
        if len(kept) > offset + PAGE_SIZE:
            more = offset + PAGE_SIZE
    else:
        # Without a grant every row is kept: page over BookStack's own lists.
        full: list[str] = []
        for kind, path in lists:
            listed = await reads.list_page(path, offset=offset)
            if len(listed.data) >= PAGE_SIZE:
                full.append(_LIST_NAMES[kind])
            for raw in listed.data:
                if (row := await tree_row(scope, kind, raw, {})) is not None:
                    rows.append(row)
        if full:
            more = offset + PAGE_SIZE
            notes.append(
                f"This page shows {' and '.join(full)} {offset + 1} to {offset + PAGE_SIZE} by "
                "name; BookStack may list more, so continue on the next page."
            )
    return TreeLevel(
        title="Library",
        rows=rows,
        query=level_query(offset=offset),
        up=None,
        more=more,
        notes=notes,
    )


async def _shelf(scope: Scope, reads: Reads, shelf_id: int) -> TreeLevel:
    scope.require_shelf(shelf_id)  # before reading: a hidden shelf is not read
    shelf = await reads("shelf", shelf_id)
    rows = [
        row for raw in _dicts(shelf.get("books")) if (row := await tree_row(scope, "book", raw, {}))
    ]
    return TreeLevel(f"Shelf {item_name(shelf)}", rows, level_query(shelf=shelf_id), ROOT_QUERY)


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
            if (row := await tree_row(scope, "chapter", chapter)) is not None:
                rows.append(row)
                continue
            # A chapter the scope hides may hold pages with their own entry: list those here.
            for page in _dicts(raw.get("pages")):
                item = {**page, "book_id": book_id, "chapter_id": raw.get("id")}
                if (row := await tree_row(scope, "page", item)) is not None:
                    rows.append(row)
        elif kind == "page":
            item = {"chapter_id": 0, **raw, "book_id": book_id}
            if (row := await tree_row(scope, "page", item)) is not None:
                rows.append(row)
    if rights is None and not rows:
        raise not_found("book")  # as a missing book: the scope reads nothing in it
    title = f"Book {item_name(book)}" if rights is not None else f"Book {book_id}"
    return TreeLevel(title, rows, level_query(book=book_id), ROOT_QUERY)


async def _chapter(scope: Scope, reads: Reads, chapter_id: int) -> TreeLevel:
    chapter = await reads("chapter", chapter_id)
    if await rights_on(scope, "chapter", chapter_id, chapter) is None:
        raise not_found("chapter")
    book_id = chapter.get("book_id")
    rows = [
        row
        for raw in _dicts(chapter.get("pages"))
        if (
            row := await tree_row(
                scope, "page", {**raw, "book_id": book_id, "chapter_id": chapter_id}
            )
        )
    ]
    book = positive_id(book_id)
    up = level_query(book=book) if book is not None else ROOT_QUERY
    return TreeLevel(f"Chapter {item_name(chapter)}", rows, level_query(chapter=chapter_id), up)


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
