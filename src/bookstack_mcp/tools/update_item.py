"""The `update_item` tool: rename, describe, retag or move a book, chapter or shelf."""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from typing import Annotated, Any, Literal

from fastmcp.exceptions import ToolError
from pydantic import BaseModel, Field

from bookstack_mcp.client.endpoints import (
    BOOKS_LIST,
    BOOKS_UPDATE,
    CHAPTERS_UPDATE,
    SHELVES_READ,
    SHELVES_UPDATE,
)
from bookstack_mcp.client.errors import BookStackError
from bookstack_mcp.config import Toolset
from bookstack_mcp.tools import CurrentDeps, Deps, tool
from bookstack_mcp.tools._base import quote_error
from bookstack_mcp.tools._parents import chapter_url
from bookstack_mcp.tools.create_book import DESCRIPTION_MAX, tag_body
from bookstack_mcp.tools.create_page import (
    NAME_LIMIT,
    StoredTag,
    TagInput,
    bookstack_trim,
    name_limit,
)

ItemKind = Literal["book", "chapter", "shelf"]
BookId = Annotated[int, Field(ge=1)]


class ShelfBook(BaseModel):
    """A book on a shelf."""

    id: int
    name: str


class UpdatedItem(BaseModel):
    """The outcome of update_item."""

    kind: ItemKind
    id: int
    name: str
    url: str
    changed: list[str] = Field(
        description="The fields sent: name, description, tags, book_id, books."
    )
    book_id: int | None = Field(description="The chapter's book after the update; null otherwise.")
    books: list[ShelfBook] | None = Field(
        description="The shelf's books in order after the update, as the API user sees them, "
        "without those the server's grant hides; null for books and chapters, or when the shelf "
        "could not be read back."
    )
    tags: list[StoredTag] | None = Field(
        description="The item's tags after the update; null when tags were not sent."
    )
    verified: bool | None = Field(
        description="Whether the stored item holds every change; null when it could not be "
        "read back."
    )
    notes: list[str] = Field(default_factory=list)


@tool(Toolset.STRUCTURE, write=True, idempotent=True)
async def update_item(
    kind: Annotated[ItemKind, Field(description="What to update: book, chapter or shelf.")],
    id: Annotated[int, Field(description="The book's, chapter's or shelf's id.", ge=1)],
    name: Annotated[
        str | None,
        Field(description=f"New name, {NAME_LIMIT}.", min_length=1),
        name_limit("name", refuse_blank=True),
    ] = None,
    description: Annotated[
        str | None,
        Field(
            description="New plain-text description; replaces the whole description.",
            max_length=DESCRIPTION_MAX,
        ),
    ] = None,
    tags: Annotated[
        list[TagInput] | None,
        Field(
            description="The complete new tag set; replaces ALL existing tags ([] removes them)."
        ),
    ] = None,
    book_id: Annotated[
        int | None,
        Field(description="Chapters only: move the chapter, with its pages, to this book.", ge=1),
    ] = None,
    books: Annotated[
        list[BookId] | None,
        Field(
            description="Shelves only: the new list of book ids, in order. Replaces every book on "
            "the shelf that the API user can see ([] takes them all off); books it cannot see, or "
            "that the server's grant hides, stay, after these."
        ),
    ] = None,
    add_books: Annotated[
        list[BookId] | None,
        Field(description="Shelves only: book ids to add after the shelf's books, in this order."),
    ] = None,
    remove_books: Annotated[
        list[BookId] | None,
        Field(description="Shelves only: book ids to take off the shelf."),
    ] = None,
    deps: Deps = CurrentDeps(),
) -> UpdatedItem:
    """Rename, describe or retag a book, chapter or shelf; move a chapter; change a shelf's books.

    Give at least one change; they are sent in one update. description is plain text and
    replaces the whole description. tags REPLACES THE WHOLE TAG SET: to add one tag, read
    the item's tags first and send the full list. book_id moves a chapter and its pages to
    another book. For a shelf, books REPLACES THE SHELF'S BOOKS with the ids given, in that
    order; only books the API user cannot see stay on the shelf, after them. To add or remove
    a few books, use add_books (added at the end) and remove_books instead, which keep the
    shelf's other books in their order. They read the shelf, then send its whole new list:
    a change someone else makes to the shelf's books in between is undone. Reading first is
    a check, not a lock, because BookStack has no conditional update. The result shows the stored
    name, tags, book or book list, and whether they hold every change (verified).
    """
    item_id = id
    edits_shelf = books is not None or add_books is not None or remove_books is not None
    if book_id is not None and kind != "chapter":
        raise ToolError(f"book_id moves a chapter; leave it out for a {kind}.")
    if edits_shelf and kind != "shelf":
        raise ToolError(
            "books, add_books and remove_books change a shelf's books; leave them out for a "
            f"{kind}."
        )
    if books is not None and (add_books is not None or remove_books is not None):
        raise ToolError(
            "Give books (the complete new list) or add_books and remove_books, not both."
        )
    both = sorted(set(add_books or ()) & set(remove_books or ()))
    if both:
        raise ToolError(f"Books {_ids(both)} are in both add_books and remove_books; pick one.")

    body: dict[str, Any] = {}
    if name is not None:
        body["name"] = name
    if description is not None:
        body["description"] = description
    if tags is not None:
        body["tags"] = tag_body(tags)
    if book_id is not None:
        body["book_id"] = book_id
    if not body and not edits_shelf:
        raise ToolError(
            "Nothing to update: give at least one of name, description, tags, book_id "
            "(chapters), or books, add_books or remove_books (shelves)."
        )

    if kind == "book":
        await deps.scope.require(item_id, need="u")
        stored = await deps.client.put_json(BOOKS_UPDATE.path(item_id), body)
        url = deps.links.book(str(stored.get("slug", "")))
        return _result(kind, item_id, url, body, stored, [])
    if kind == "chapter":
        return await _update_chapter(deps, item_id, body)
    return await _update_shelf(deps, item_id, body, books, add_books, remove_books)


async def _update_chapter(deps: Deps, chapter_id: int, body: dict[str, Any]) -> UpdatedItem:
    book_id = body.get("book_id")
    if deps.scope.active:
        chapter = await deps.scope.chapter(chapter_id, need="u")
        if book_id is not None:
            await deps.scope.require_move_item("chapter", chapter, to_book=book_id, to_chapter=None)
            if book_id != chapter.get("book_id"):
                # The pages move along; one whose own entry withholds u, or hides it, stays.
                pages = chapter.get("pages")
                await deps.scope.require_contents(
                    "chapter",
                    chapter_id,
                    [
                        {
                            **p,
                            "type": "page",
                            "book_id": chapter.get("book_id"),
                            "chapter_id": chapter_id,
                        }
                        for p in (pages if isinstance(pages, list) else [])
                        if isinstance(p, Mapping)
                    ],
                    need="u",
                )
    if book_id is not None:
        # BookStack answers a move to a book it cannot find with an HTTP 500: check first.
        found = await deps.client.list_page(BOOKS_LIST.path(), count=1, filters={"id": book_id})
        if not found.data:
            raise ToolError(
                f"Book {book_id} was not found, or the API user cannot see it, so chapter "
                f"{chapter_id} was not moved. Nothing was written; find the book's id with "
                "browse or search."
            )
    stored = await deps.client.put_json(CHAPTERS_UPDATE.path(chapter_id), body)
    url = await chapter_url(deps, stored) or ""
    return _result("chapter", chapter_id, url, body, stored, [])


async def _update_shelf(
    deps: Deps,
    shelf_id: int,
    body: dict[str, Any],
    books: list[int] | None,
    add_books: list[int] | None,
    remove_books: list[int] | None,
) -> UpdatedItem:
    deps.scope.require_shelf(shelf_id, need="u")
    # One read-modify-write per shelf at a time in this server, so two add_books or
    # remove_books calls cannot lose each other's change. Other BookStack users can still race.
    async with deps.shelf_locks(shelf_id):
        wanted, notes = await _new_book_list(deps, shelf_id, books, add_books, remove_books)
        if wanted is not None:
            body["books"] = wanted
        stored: Mapping[str, Any] = await deps.client.put_json(SHELVES_UPDATE.path(shelf_id), body)
        url = deps.links.shelf(str(stored.get("slug", "")))
        try:
            reread = await deps.client.get_json(SHELVES_READ.path(shelf_id))
        except BookStackError as exc:
            await deps.scope.refresh_shelf(shelf_id, None)
            notes.append(
                "The shelf was updated, but reading it back to verify failed "
                f"({quote_error(exc)}). Browse the shelf before retrying."
            )
            return _result("shelf", shelf_id, url, body, stored, notes, read_back=False)
        await deps.scope.refresh_shelf(shelf_id, reread)
    seen = [*_book_ids(reread), *(wanted or ())]
    hidden = frozenset(b for b in seen if _hidden(deps, b))
    return _result("shelf", shelf_id, url, body, reread, notes, shelf_books=wanted, hidden=hidden)


def _hidden(deps: Deps, book_id: int) -> bool:
    """Whether the grant hides a book on a shelf it reads: only the book's own entry can, as
    any other book there has at least the shelf's rights. Needs no request."""
    entry = deps.scope.book_entry(book_id) if deps.scope.active else None
    return entry is not None and "r" not in entry


async def _new_book_list(
    deps: Deps,
    shelf_id: int,
    books: list[int] | None,
    add_books: list[int] | None,
    remove_books: list[int] | None,
) -> tuple[list[int] | None, list[str]]:
    """The shelf's new book list (`None`: unchanged) and notes; checks the grant for it.

    Books the grant hides stay on the shelf and are not told of."""
    notes: list[str] = []
    for book in [*(books or ()), *(add_books or ()), *(remove_books or ())]:
        if _hidden(deps, book):
            # Refused before the shelf is read: on the shelf or not, the answer is the same.
            await deps.scope.require(book, need="u")
    current: list[int] | None = None
    if (
        add_books is not None
        or remove_books is not None
        or (books is not None and deps.scope.active)
    ):
        current = _book_ids(await deps.client.get_json(SHELVES_READ.path(shelf_id)))
    wanted: list[int] | None = None
    if books is not None:
        wanted = _unique(books) + [b for b in current or () if _hidden(deps, b)]
    elif current is not None:
        add, remove = _unique(add_books or ()), set(remove_books or ())
        if already := [b for b in add if b in current]:
            notes.append(
                f"Books {_ids(already)} were on the shelf already and stay where they are."
            )
        if absent := sorted(remove - set(current)):
            notes.append(f"Books {_ids(absent)} were not on the shelf.")
        wanted = [b for b in current if b not in remove] + [b for b in add if b not in current]
    if wanted is not None and current is not None and deps.scope.active:
        # A book joining or leaving a scoped shelf changes the grant: each needs `u` already,
        # and one joining needs the shelf entry's mode too, so no write widens a book's mode.
        joining = [b for b in wanted if b not in current]
        leaving = [b for b in current if b not in wanted]
        if joining or leaving:
            # The cached shelf lists can be minutes old. A book taken off a scoped shelf since
            # must not pass as writable, or putting it on this shelf would bring it back.
            await deps.scope.refresh()
        for book in joining:
            await deps.scope.require_join(book, shelf_id)
        for book in leaving:
            await deps.scope.require(book, need="u")
    return wanted, notes


def _result(
    kind: ItemKind,
    item_id: int,
    url: str,
    body: Mapping[str, Any],
    stored: Mapping[str, Any],
    notes: list[str],
    *,
    shelf_books: list[int] | None = None,
    hidden: frozenset[int] = frozenset(),
    read_back: bool = True,
) -> UpdatedItem:
    """Build the result from the stored item. `read_back=False`: a shelf whose re-read failed,
    so `stored` is the update's answer, which lacks the books. `hidden`: books of the shelf the
    grant hides, which the result neither lists nor names."""
    problems = _check(stored, body, shelf_books, hidden)
    listed = None
    if kind == "shelf" and read_back:
        listed = [
            ShelfBook(id=book["id"], name=str(book.get("name", "")))
            for book in _books(stored)
            if isinstance(book.get("id"), int) and book["id"] not in hidden
        ]
    tags = None
    if "tags" in body:
        tags = [
            StoredTag(name=str(t.get("name", "")), value=str(t.get("value") or ""))
            for t in stored.get("tags") or []
            if isinstance(t, Mapping) and str(t.get("name", "")).strip()
        ]
    changed = [k for k in ("name", "description", "tags", "book_id", "books") if k in body]
    chapter_book = stored.get("book_id") if kind == "chapter" else None
    return UpdatedItem(
        kind=kind,
        id=item_id,
        name=str(stored.get("name", "")),
        url=url,
        changed=changed,
        book_id=chapter_book if isinstance(chapter_book, int) else None,
        books=listed,
        tags=tags,
        verified=(not problems) if read_back else None,
        notes=notes + problems,
    )


def _check(
    stored: Mapping[str, Any],
    body: Mapping[str, Any],
    shelf_books: list[int] | None,
    hidden: frozenset[int],
) -> list[str]:
    """Compare the stored item with what was sent; one note per mismatch, naming none of the
    `hidden` books."""
    problems: list[str] = []
    if "name" in body and bookstack_trim(str(stored.get("name", ""))) != bookstack_trim(
        body["name"]
    ):
        problems.append(f"name: sent {body['name']!r}, but it is named {stored.get('name')!r}.")
    if "description" in body and (
        str(stored.get("description") or "").strip() != body["description"].strip()
    ):
        problems.append("description: the stored description differs from the one sent.")
    if "tags" in body and _tag_set(stored.get("tags") or []) != _tag_set(body["tags"]):
        problems.append("tags: the stored tags differ from the tags sent.")
    if "book_id" in body and stored.get("book_id") != body["book_id"]:
        problems.append(
            f"book_id: the chapter was to move to book {body['book_id']}, but it is in book "
            f"{stored.get('book_id')}."
        )
    # The API user's read-back lists exactly the books it can see, which are the ones sent.
    on_shelf = _book_ids(stored)
    if shelf_books is not None and on_shelf != shelf_books:
        missing = [b for b in shelf_books if b not in on_shelf and b not in hidden]
        extra = [b for b in on_shelf if b not in shelf_books and b not in hidden]
        if missing:
            problems.append(
                f"books: {_ids(missing)} are not on the shelf. BookStack leaves out books that do "
                "not exist or that the API user cannot see."
            )
        if extra:
            problems.append(
                f"books: {_ids(extra)} are on the shelf but were not sent; someone else may have "
                "added them."
            )
        if not missing and not extra:
            problems.append(
                "books: the shelf's books are in another order than sent."
                if set(on_shelf) == set(shelf_books)
                else "books: the shelf's books differ from the ones sent; someone else may have "
                "changed them."
            )
    return problems


def _books(shelf: object) -> list[Mapping[str, Any]]:
    books = shelf.get("books") if isinstance(shelf, Mapping) else None
    return [b for b in books if isinstance(b, Mapping)] if isinstance(books, list) else []


def _book_ids(shelf: object) -> list[int]:
    return [b["id"] for b in _books(shelf) if isinstance(b.get("id"), int)]


def _unique(ids: Iterable[int]) -> list[int]:
    return list(dict.fromkeys(ids))


def _ids(ids: Sequence[int]) -> str:
    return ", ".join(str(i) for i in ids)


def _tag_set(tags: Sequence[Mapping[str, Any]]) -> Counter[tuple[str, str]]:
    return Counter(
        (str(t.get("name", "")).strip(), str(t.get("value") or "").strip())
        for t in tags
        if str(t.get("name", "")).strip()
    )
