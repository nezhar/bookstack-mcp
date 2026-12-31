"""The editors' search: items the picker scope can read, found by a part of their name,
filtered by type, sorted by two keys and shown a page at a time.

BookStack's lists sort by one field and hold rows the scope hides, so each ticked type's list
is read (bounded: `SCAN_REQUESTS` requests of `MAX_COUNT` rows), filtered through the scope,
and sorted and paged here. A page, its count and whether a next one exists come from the rows
kept, never from BookStack's totals. Names are untrusted: templates show them escaped."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Any
from urllib.parse import urlencode

from bookstack_mcp.accounts.grants import GRANT_KINDS
from bookstack_mcp.client.endpoints import BOOKS_LIST, CHAPTERS_LIST, PAGES_LIST, SHELVES_LIST
from bookstack_mcp.client.http import MAX_COUNT, escape_like
from bookstack_mcp.config import GrantKind
from bookstack_mcp.scope import Scope
from bookstack_mcp.ui.tree import SCAN_REQUESTS, Reads, TreeRow, item_name, positive_id, tree_row

__all__ = [
    "SHOWN",
    "SORTS",
    "TERM_MAX",
    "FoundRow",
    "Search",
    "SearchPage",
    "parse_search",
    "search_items",
]

TERM_MAX = 100
"""The longest part of a name to search for."""

SHOWN = (10, 25, 50, 100)
"""How many items a page may show; the first is the default."""

SORTS: Mapping[str, str] = {
    "type": "Type",
    "name": "Name",
    "updated": "Updated",
    "created": "Created",
}
_DATES = {"updated": "updated_at", "created": "created_at"}
_PAGE_MAX = 10_000

_LISTS: Mapping[GrantKind, str] = {
    "shelf": SHELVES_LIST.path(),
    "book": BOOKS_LIST.path(),
    "chapter": CHAPTERS_LIST.path(),
    "page": PAGES_LIST.path(),
}
_PLURALS: Mapping[GrantKind, str] = {
    "shelf": "shelves",
    "book": "books",
    "chapter": "chapters",
    "page": "pages",
}
_KEYS = frozenset({"search", "q", "type", "sort", "dir", "then", "then_dir", "show", "page"})


@dataclass(frozen=True)
class Search:
    """A checked search. The defaults are those of the empty form."""

    term: str = ""
    kinds: tuple[GrantKind, ...] = GRANT_KINDS
    sort: str = "type"
    descending: bool = False
    then: str = "name"
    then_descending: bool = False
    show: int = SHOWN[0]
    page: int = 1

    @property
    def query(self) -> str:
        """The editor's query string for this search, built from the checked values only."""
        pairs = [("search", "1"), ("q", self.term), *(("type", kind) for kind in self.kinds)]
        pairs += [("sort", self.sort), ("dir", "desc" if self.descending else "asc")]
        pairs += [("then", self.then), ("then_dir", "desc" if self.then_descending else "asc")]
        pairs += [("show", str(self.show)), ("page", str(self.page))]
        return urlencode(pairs)

    def at(self, page: int) -> Search:
        return replace(self, page=page)

    @property
    def keys(self) -> tuple[tuple[str, bool], tuple[str, bool]]:
        return (self.sort, self.descending), (self.then, self.then_descending)


def parse_search(params: Mapping[str, Sequence[str]]) -> Search | None:
    """The search a query names, `None` without the key `search`. Raises `ValueError` for an
    unknown or repeated key (only `type` repeats) or a value the form does not offer. No type
    ticked means every type."""
    if "search" not in params:
        return None
    if params.keys() - _KEYS or any(len(v) != 1 for k, v in params.items() if k != "type"):
        raise ValueError("unknown or repeated key")

    def choice(key: str, allowed: Sequence[str]) -> str:
        """The value of `key`, one of `allowed`; the first without the key."""
        value = params[key][0] if key in params else allowed[0]
        if value not in allowed:
            raise ValueError(key)
        return value

    typed = params.get("type", ())
    if set(typed) - set(GRANT_KINDS):
        raise ValueError("type")
    term = params.get("q", ("",))[0].strip()
    if len(term) > TERM_MAX or "\0" in term:
        raise ValueError("q")
    page = params.get("page", ("1",))[0]
    if not (page.isascii() and page.isdigit() and len(page) <= 5 and 1 <= int(page) <= _PAGE_MAX):
        raise ValueError("page")
    return Search(
        term=term,
        kinds=tuple(kind for kind in GRANT_KINDS if not typed or kind in typed),
        sort=choice("sort", ("type", *SORTS)),
        descending=choice("dir", ("asc", "desc")) == "desc",
        then=choice("then", ("name", *SORTS)),
        then_descending=choice("then_dir", ("asc", "desc")) == "desc",
        show=int(choice("show", [str(count) for count in SHOWN])),
        page=int(page),
    )


@dataclass(frozen=True)
class FoundRow:
    row: TreeRow
    updated: str
    created: str
    book_id: int | None = None
    """A chapter's or page's book, `None` when the scope cannot read that book."""
    book: str = ""
    """That book's name; empty when it was not found."""


@dataclass(frozen=True)
class SearchPage:
    """One page of what a search found. Never holds the name or id of an item the scope hides."""

    search: Search
    """The search, its page number brought within the pages there are."""
    rows: list[FoundRow]
    count: int
    """The matches the scope can read, on every page."""
    first: int
    """The number of the first row shown, from 1."""
    previous: str | None
    next: str | None
    """The neighbouring pages' query strings."""
    dates: list[str]
    """The dates the search sorts by, to show with each row: `updated`, `created`."""
    notes: list[str] = field(default_factory=list)


async def _kinds_read(scope: Scope, kinds: Sequence[GrantKind]) -> list[GrantKind]:
    """The `kinds` the scope may be able to read something of: the other lists are not read."""
    if not scope.active:
        return list(kinds)
    books = bool(await scope.readable_books())
    readable = {
        "shelf": bool(scope.readable_shelf_ids),
        "book": books,
        "chapter": books or scope.has_item_entries,
        "page": books or scope.has_item_entries,
    }
    return [kind for kind in kinds if readable[kind]]


def _list_sort(search: Search) -> str:
    """BookStack's sort for the lists: the search's first key that is a field of a row, so that
    a list cut short was read from the right end."""
    for key, descending in search.keys:
        if key != "type":
            return ("-" if descending else "") + _DATES.get(key, key)
    return "name"


async def _matches(
    scope: Scope, reads: Reads, kind: GrantKind, search: Search
) -> tuple[list[FoundRow], bool]:
    """The rows of `kind` matching `search` that `scope` can read, and whether the bound cut
    the reading short."""
    filters: dict[str, str | bool] = {}
    if search.term:
        filters["name:like"] = f"%{escape_like(search.term)}%"
    if kind == "page":
        filters["draft"] = False
    found: dict[int, FoundRow] = {}  # by id: a list changing meanwhile may repeat a row
    for request in range(SCAN_REQUESTS):
        listed = await reads.list_page(
            _LISTS[kind],
            offset=request * MAX_COUNT,
            count=MAX_COUNT,
            sort=_list_sort(search),
            filters=filters,
        )
        for raw in listed.data:
            if kind == "page" and "chapter_id" not in raw and scope.has_item_entries:
                continue  # its chapter may have an entry: it cannot be judged
            row = await tree_row(scope, kind, raw)
            if row is None:
                continue
            book = positive_id(raw.get("book_id")) if kind in ("chapter", "page") else None
            if book is not None and "r" not in (await scope.book_rights(book) or ()):
                book = None  # granted by its own entry: the book around it stays hidden
            found[row.id] = FoundRow(row, _date(raw, "updated"), _date(raw, "created"), book)
        # The end is a short page, never BookStack's total, which counts hidden rows.
        if len(listed.data) < MAX_COUNT:
            return list(found.values()), False
    return list(found.values()), True


def _date(raw: Mapping[str, Any], key: str) -> str:
    value = raw.get(_DATES[key])
    return value[:40] if isinstance(value, str) else ""


def _sorted(rows: list[FoundRow], search: Search) -> list[FoundRow]:
    def value(found: FoundRow, key: str) -> Any:
        if key == "type":
            return GRANT_KINDS.index(found.row.kind)
        if key == "name":
            return found.row.name.casefold()
        return found.updated if key == "updated" else found.created

    rows = sorted(rows, key=lambda found: (GRANT_KINDS.index(found.row.kind), found.row.id))
    for key, descending in reversed(search.keys):  # stable: the first key sorts last
        rows.sort(key=lambda found: value(found, key), reverse=descending)
    return rows


async def _with_books(reads: Reads, rows: list[FoundRow]) -> list[FoundRow]:
    """`rows` with the names of their books (all readable), from BookStack's list of books: one
    request for up to `MAX_COUNT` books, not one for each. A book past the bound has none."""
    wanted = {found.book_id for found in rows if found.book_id is not None}
    names: dict[int, str] = {}
    for request in range(SCAN_REQUESTS):
        if not wanted - names.keys():
            break
        listed = await reads.list_page(
            BOOKS_LIST.path(), offset=request * MAX_COUNT, count=MAX_COUNT
        )
        for raw in listed.data:
            book = positive_id(raw.get("id"))
            if book is not None and book in wanted:
                names[book] = item_name(raw)
        if len(listed.data) < MAX_COUNT:
            break
    return [
        replace(found, book=names.get(found.book_id, "")) if found.book_id is not None else found
        for found in rows
    ]


async def search_items(scope: Scope, search: Search, reads: Reads) -> SearchPage:
    """The page of `search`'s matches that `scope` (the picker scope) can read. Every BookStack
    request goes through `reads` (counted; `TooManyReads` when used up)."""
    matches: list[FoundRow] = []
    cut: list[str] = []
    for kind in await _kinds_read(scope, search.kinds):
        found, short = await _matches(scope, reads, kind, search)
        matches += found
        if short:
            cut.append(_PLURALS[kind])
    matches = _sorted(matches, search)
    pages = max(1, -(-len(matches) // search.show))
    search = search.at(min(search.page, pages))
    start = (search.page - 1) * search.show
    notes = []
    if cut:
        notes.append(
            f"These results are incomplete: only the first {SCAN_REQUESTS * MAX_COUNT} "
            f"matching {' and '.join(cut)} in BookStack were checked. Search for a longer part "
            "of the name, or add the item by its id."
        )
    return SearchPage(
        search=search,
        rows=await _with_books(reads, matches[start : start + search.show]),
        count=len(matches),
        first=start + 1,
        previous=search.at(search.page - 1).query if search.page > 1 else None,
        next=search.at(search.page + 1).query if search.page < pages else None,
        dates=[key for key in _DATES if key in (search.sort, search.then)],
        notes=notes,
    )
