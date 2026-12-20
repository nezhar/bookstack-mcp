"""The `create_book` tool: create a book, with a description, tags and a default template."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Annotated, Any

from fastmcp.exceptions import ToolError
from pydantic import BaseModel, Field

from bookstack_mcp.client.endpoints import BOOKS_CREATE, SHELVES_READ, SHELVES_UPDATE
from bookstack_mcp.client.errors import BookStackError
from bookstack_mcp.config import Toolset
from bookstack_mcp.tools import CurrentDeps, Deps, tool
from bookstack_mcp.tools._base import quote_error
from bookstack_mcp.tools.create_page import NAME_LIMIT, TagInput, name_limit

DESCRIPTION_MAX = 1900
"""BookStack's limit for a plain-text `description` on books, chapters and shelves."""


class CreatedBook(BaseModel):
    book_id: int
    name: str
    url: str
    shelf_id: int | None = Field(default=None, description="The shelf the book was put on, if any.")
    notes: list[str] = Field(default_factory=list, description="Things worth telling the user.")


def tag_body(tags: list[TagInput]) -> list[dict[str, str]]:
    """Tags as BookStack's API takes them."""
    return [{"name": t.name, "value": t.value} for t in tags]


def template_note(item: Mapping[str, Any], template_id: int | None, what: str) -> list[str]:
    """A note when BookStack did not keep `template_id` as the item's default template."""
    if template_id is None or "default_template_id" not in item:
        return []
    if item.get("default_template_id") == template_id:
        return []
    return [
        f"Page {template_id} is not a template page the API user can see, so the {what} has no "
        "default template. Mark the page as a template in BookStack's page editor first."
    ]


@tool(Toolset.STRUCTURE, write=True, hidden_by_shorthand=True)
async def create_book(
    name: Annotated[
        str,
        Field(description=f"The book's name, {NAME_LIMIT}.", min_length=1),
        name_limit("book name"),
    ],
    description: Annotated[
        str | None,
        Field(description="Plain-text description of the book.", max_length=DESCRIPTION_MAX),
    ] = None,
    tags: Annotated[
        list[TagInput] | None, Field(description="Tags to set, as name and value.")
    ] = None,
    default_template_id: Annotated[
        int | None,
        Field(
            description="A template page that new pages in this book start from.",
            ge=1,
        ),
    ] = None,
    shelf_id: Annotated[
        int | None,
        Field(
            description="Put the new book on this shelf. Required while the server has a grant.",
            ge=1,
        ),
    ] = None,
    deps: Deps = CurrentDeps(),
) -> CreatedBook:
    """Create a book.

    description is plain text. default_template_id must be a page marked as a template;
    otherwise BookStack leaves the book without one and the result says so. Returns the new
    book's id, name and link. shelf_id puts the book on that shelf; while the server has a
    grant it is required, and the grant must allow creating on the shelf. If the book is
    created but cannot be put on the shelf, the result says so and the book stays.
    """
    if deps.scope.active and deps.scope.variable == "BOOKSTACK_MCP_SCOPE":
        # Hidden under the shorthand (`hidden_by_shorthand`); refuse should it be called.
        raise ToolError(
            "Books cannot be created while this server's grant comes from BOOKSTACK_MCP_SCOPE. "
            "Nothing was written; ask the server's operator for a BOOKSTACK_MCP_GRANT entry with "
            "c on a shelf (such as shelf:3=rc) to create books on it."
        )
    if deps.scope.active and shelf_id is None:
        raise ToolError(
            "Give shelf_id: this server's grant lets books be created only on a shelf it "
            "allows c on. Nothing was written."
        )
    if shelf_id is not None:
        deps.scope.require_shelf(shelf_id)  # outside the grant the shelf looks missing
        deps.scope.require_shelf(shelf_id, need="c")
    if deps.scope.active and default_template_id is not None:
        await deps.scope.page(default_template_id)  # one the grant hides looks missing
    body: dict[str, Any] = {"name": name}
    if description is not None:
        body["description"] = description
    if tags:
        body["tags"] = tag_body(tags)
    if default_template_id is not None:
        body["default_template_id"] = default_template_id

    book = await deps.client.post_json(BOOKS_CREATE.path(), body)

    notes = template_note(book, default_template_id, "book")
    placed: int | None = None
    if shelf_id is not None:
        try:
            problem = await _put_on_shelf(deps, shelf_id, book["id"])
        except BookStackError as exc:
            notes.append(_not_placed(deps, book["id"], shelf_id, quote_error(exc)))
        else:
            if problem is None:
                placed = shelf_id
            else:
                notes.append(problem)
    return CreatedBook(
        book_id=book["id"],
        name=book["name"],
        url=deps.links.book(str(book.get("slug", ""))),
        shelf_id=placed,
        notes=notes,
    )


def _not_placed(deps: Deps, book_id: int, shelf_id: int, why: str) -> str:
    """The note for a book that is created but may not be on its shelf."""
    head = (
        f"Book {book_id} was created but may not be on shelf {shelf_id} ({why}). "
        "It was not deleted."
    )
    if deps.scope.active:
        return (
            f"{head} Do not call create_book again, it would make a duplicate: only the "
            f"server's operator or a BookStack admin can add book {book_id} to shelf "
            f"{shelf_id}."
        )
    return (
        f"{head} Check the shelf with browse; if the book is missing, add it with "
        "update_item (add_books), and do not call create_book again."
    )


async def _put_on_shelf(deps: Deps, shelf_id: int, book_id: int) -> str | None:
    """Append `book_id` to the shelf's books and refresh `Scope`'s cached books of the shelf.
    Returns a note when the book is not on the shelf afterwards, else `None`."""
    async with deps.shelf_locks(shelf_id):
        current = await deps.client.get_json(SHELVES_READ.path(shelf_id))
        ids = [b["id"] for b in current.get("books", [])]
        await deps.client.put_json(SHELVES_UPDATE.path(shelf_id), {"books": [*ids, book_id]})
        try:
            reread = await deps.client.get_json(SHELVES_READ.path(shelf_id))
        except BookStackError as exc:
            await deps.scope.refresh_shelf(shelf_id, None)
            return (
                f"Book {book_id} was put on shelf {shelf_id}, but reading the shelf back to "
                f"verify failed ({quote_error(exc)}). The shelf's state is unknown, and items "
                "on it may look missing for a short while; browse the shelf before retrying."
            )
        await deps.scope.refresh_shelf(shelf_id, reread)
    if book_id not in [b["id"] for b in reread.get("books", [])]:
        return _not_placed(
            deps, book_id, shelf_id, "BookStack's read-back does not list it on the shelf"
        )
    return None
