"""The `delete_item` tool: send a page, chapter, book or shelf to BookStack's recycle bin."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from contextlib import AbstractAsyncContextManager, nullcontext
from typing import Annotated, Any, Literal

from pydantic import BaseModel, Field, StrictBool

from bookstack_mcp.client.endpoints import (
    BOOKS_DELETE,
    BOOKS_LIST,
    BOOKS_READ,
    CHAPTERS_DELETE,
    PAGES_DELETE,
    SHELVES_DELETE,
    SHELVES_READ,
    Endpoint,
)
from bookstack_mcp.config import Toolset
from bookstack_mcp.tools import CurrentDeps, Deps, tool
from bookstack_mcp.tools._parents import chapter_url

ItemKind = Literal["page", "chapter", "book", "shelf"]

LISTED = 50
"""How many of the chapters and pages going with a book or chapter (or of the books staying on a
shelf) the result names."""

_DELETE: Mapping[ItemKind, Endpoint] = {
    "page": PAGES_DELETE,
    "chapter": CHAPTERS_DELETE,
    "book": BOOKS_DELETE,
    "shelf": SHELVES_DELETE,
}

HIDDEN_GO_TOO = (
    "BookStack deletes everything in it, also chapters and pages the API user cannot see; the "
    "counts and names here are only those it can see."
)
SHELF_ONLY = "Only the shelf goes: its books stay, with their chapters and pages."
SCOPE_SHELF = (
    "This shelf is an entry of the server's grant: once it is deleted, the books that are in "
    "the grant only through it are out of the grant."
)
RESTORE = (
    "Sent to BookStack's recycle bin{what}. Someone allowed to manage settings and permissions "
    "can restore it from Settings, Maintenance, Recycle Bin, until the bin is emptied or BookStack "
    "clears it (its RECYCLE_BIN_LIFETIME, 30 days by default; with 0 a delete is final at once)."
)


class ListedItem(BaseModel):
    """A book, chapter or page, by id and name."""

    kind: Literal["book", "chapter", "page"]
    id: int
    name: str


class DeleteOutcome(BaseModel):
    """The outcome of delete_item: what was deleted, or for a dry run what a delete removes."""

    kind: ItemKind
    id: int
    name: str
    url: str
    deleted: bool = Field(
        description="Whether the item was sent to the recycle bin; false when nothing was deleted."
    )
    book: ListedItem | None = Field(
        default=None,
        description="Pages and chapters: the book they are in; null otherwise, and when the "
        "server's grant hides the book.",
    )
    chapter_id: int | None = Field(
        default=None,
        description="Pages: the chapter the page is in; null when it is directly in its book.",
    )
    chapters: int | None = Field(
        default=None, description="Books: how many chapters go with the book; null otherwise."
    )
    pages: int | None = Field(
        default=None,
        description="Books and chapters: how many pages go with them; null otherwise.",
    )
    books: int | None = Field(
        default=None,
        description="Shelves: how many books are on the shelf (under a grant, those it shows). "
        "They stay; only the shelf goes.",
    )
    items: list[ListedItem] = Field(
        default_factory=list,
        description=f"Books and chapters: the first {LISTED} chapters and pages going with "
        f"them, in order. Shelves: the first {LISTED} books on the shelf, which stay.",
    )
    notes: list[str] = Field(default_factory=list)


@tool(Toolset.STRUCTURE, destructive=True)
async def delete_item(
    kind: Annotated[ItemKind, Field(description="What to delete: page, chapter, book or shelf.")],
    id: Annotated[int, Field(description="The page's, chapter's, book's or shelf's id.", ge=1)],
    # Strict: a string such as "false" or a number must not count as a decision to delete.
    dry_run: Annotated[
        StrictBool,
        Field(
            description="true (the default): delete nothing and report what a delete removes. "
            "Deleting needs false here and confirm=true in the same call."
        ),
    ] = True,
    confirm: Annotated[
        StrictBool,
        Field(description="true, together with dry_run=false in the same call, deletes the item."),
    ] = False,
    deps: Deps = CurrentDeps(),
) -> DeleteOutcome:
    """Delete a page, chapter, book or shelf: BookStack moves it to its recycle bin.

    By default this is a dry run, which deletes nothing and reports what goes: a page's name
    and book; a chapter's pages; a book's chapters and pages (counts and the first 50 names);
    for a shelf, its books, which stay, as only the shelf goes. The item is deleted only by a
    call with both dry_run=false AND confirm=true (booleans); any other combination deletes
    nothing. No earlier dry run is required, so run one first, show the user what goes and let
    them decide. Deleting a book or chapter deletes everything in it, also items the API user
    cannot see; under a grant, one holding an item whose grant entry lacks delete, or an item
    the grant hides, is refused. Someone allowed to manage settings and permissions can restore
    a deleted item from BookStack's recycle bin (Settings, Maintenance, Recycle Bin).
    """
    item_id = id
    delete = confirm and not dry_run
    lock: AbstractAsyncContextManager[Any] = nullcontext()
    if kind == "page":
        lock = deps.page_locks(item_id)
    elif kind == "shelf":
        # update_item refreshes `Scope`'s shelf cache under this lock; deleting the shelf
        # meanwhile must not leave the books it read cached.
        lock = deps.shelf_locks(item_id)
    async with lock:
        # Before a real delete `Scope` reads again the shelf lists a delete grant comes from:
        # cached ones can be minutes old.
        outcome = await _PREVIEW[kind](deps, item_id, delete)
        if not delete:
            outcome.notes.append(_not_deleted(dry_run=dry_run, confirm=confirm))
            return outcome
        await deps.client.delete(_DELETE[kind].path(item_id))
        if kind == "shelf":
            await deps.scope.shelf_deleted(item_id)
    outcome.deleted = True
    what = ", with everything in it" if kind in ("book", "chapter") else ""
    outcome.notes.append(RESTORE.format(what=what))
    return outcome


def _not_deleted(*, dry_run: bool, confirm: bool) -> str:
    if dry_run:
        why = "this was a dry run"
        if confirm:
            why += " (confirm=true deletes only together with dry_run=false)"
    else:
        why = "dry_run=false deletes only together with confirm=true"
    return f"Nothing was deleted: {why}. To delete, call again with dry_run=false and confirm=true."


# -- what goes -------------------------------------------------------------------------


async def _page(deps: Deps, page_id: int, fresh: bool) -> DeleteOutcome:
    page = await deps.scope.page(page_id, need="d", fresh=fresh)
    return DeleteOutcome(
        kind="page",
        id=page_id,
        name=_name(page),
        url=deps.links.page(page_id),
        deleted=False,
        book=await _book_of(deps, page),
        chapter_id=_id(page.get("chapter_id")) or None,
    )


async def _chapter(deps: Deps, chapter_id: int, fresh: bool) -> DeleteOutcome:
    chapter = await deps.scope.chapter(chapter_id, need="d", fresh=fresh)
    pages_raw = _rows(chapter.get("pages"))
    await deps.scope.require_contents(
        "chapter",
        chapter_id,
        [
            {**p, "type": "page", "book_id": chapter.get("book_id"), "chapter_id": chapter_id}
            for p in pages_raw
        ],
        need="d",
    )
    pages = [_listed("page", p) for p in pages_raw]
    return DeleteOutcome(
        kind="chapter",
        id=chapter_id,
        name=_name(chapter),
        url=await chapter_url(deps, chapter) or "",
        deleted=False,
        book=await _book_of(deps, chapter),
        pages=len(pages),
        items=pages[:LISTED],
        notes=[HIDDEN_GO_TOO],
    )


async def _book(deps: Deps, book_id: int, fresh: bool) -> DeleteOutcome:
    await deps.scope.require(book_id, need="d", via="book", fresh=fresh)
    book = await deps.client.get_json(BOOKS_READ.path(book_id))
    items: list[ListedItem] = []
    rows: list[Mapping[str, Any]] = []
    chapters = 0
    for entry in _rows(book.get("contents") if isinstance(book, Mapping) else None):
        if entry.get("type") == "chapter":
            chapters += 1
            items.append(_listed("chapter", entry))
            rows.append({**entry, "book_id": book_id})
            for page in _rows(entry.get("pages")):
                items.append(_listed("page", page))
                rows.append(
                    {**page, "type": "page", "book_id": book_id, "chapter_id": entry.get("id")}
                )
        elif entry.get("type") == "page":
            items.append(_listed("page", entry))
            rows.append({"chapter_id": 0, **entry, "book_id": book_id})
    await deps.scope.require_contents("book", book_id, rows, need="d")
    return DeleteOutcome(
        kind="book",
        id=book_id,
        name=_name(book),
        url=deps.links.book(_slug(book)),
        deleted=False,
        chapters=chapters,
        pages=len(items) - chapters,
        items=items[:LISTED],
        notes=[HIDDEN_GO_TOO],
    )


async def _shelf(deps: Deps, shelf_id: int, fresh: bool) -> DeleteOutcome:
    # A shelf entry decides by itself, without any shelf's book list: `fresh` changes nothing.
    deps.scope.require_shelf(shelf_id)  # outside the grant, the shelf looks missing
    deps.scope.require_shelf(shelf_id, need="d")
    shelf = await deps.client.get_json(SHELVES_READ.path(shelf_id))
    rows = _rows(shelf.get("books") if isinstance(shelf, Mapping) else None)
    if deps.scope.active:
        # Every book on this shelf gets at least the shelf's rights, which hold r, unless its
        # own book entry decides: one hiding it (`book:5=`) keeps it out of the answer, its
        # name and its count. No other shelf needs reading for that.
        rows = [
            b for b in rows if (entry := deps.scope.book_entry(b["id"])) is None or "r" in entry
        ]
    books = [_listed("book", b) for b in rows]
    notes = [SHELF_ONLY]
    if shelf_id in deps.scope.shelf_ids:
        notes.append(SCOPE_SHELF)
    return DeleteOutcome(
        kind="shelf",
        id=shelf_id,
        name=_name(shelf),
        url=deps.links.shelf(_slug(shelf)),
        deleted=False,
        books=len(books),
        items=books[:LISTED],
        notes=notes,
    )


_PREVIEW: Mapping[ItemKind, Callable[[Deps, int, bool], Awaitable[DeleteOutcome]]] = {
    "page": _page,
    "chapter": _chapter,
    "book": _book,
    "shelf": _shelf,
}


async def _book_of(deps: Deps, item: Mapping[str, Any]) -> ListedItem | None:
    """The book a page or chapter is in, with its name from the book list; `None` when the
    grant hides the book."""
    book_id = _id(item.get("book_id"))
    if book_id is None or not await deps.scope.can_read(book_id):
        # A page or chapter granted by its own entry does not tell the name of a book the
        # grant hides.
        return None
    found = await deps.client.list_page(BOOKS_LIST.path(), count=1, filters={"id": book_id})
    name = _name(found.data[0]) if found.data else ""
    return ListedItem(kind="book", id=book_id, name=name)


# -- reading BookStack's answers -------------------------------------------------------


def _id(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _rows(value: object) -> list[Mapping[str, Any]]:
    """The rows of a list in an answer that have an id."""
    if not isinstance(value, list):
        return []
    return [row for row in value if isinstance(row, Mapping) and _id(row.get("id")) is not None]


def _listed(kind: Literal["book", "chapter", "page"], row: Mapping[str, Any]) -> ListedItem:
    return ListedItem(kind=kind, id=row["id"], name=_name(row))


def _name(item: object) -> str:
    return str(item.get("name") or "") if isinstance(item, Mapping) else ""


def _slug(item: object, field: str = "slug") -> str:
    return str(item.get(field) or "") if isinstance(item, Mapping) else ""
