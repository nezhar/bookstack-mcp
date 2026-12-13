"""The `create_book` tool: create a book, with a description, tags and a default template."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Annotated, Any

from pydantic import BaseModel, Field

from bookstack_mcp.config import Toolset
from bookstack_mcp.scope import ScopeError
from bookstack_mcp.tools import CurrentDeps, Deps, tool
from bookstack_mcp.tools.create_page import TagInput

DESCRIPTION_MAX = 1900
"""BookStack's limit for a plain-text `description` on books, chapters and shelves."""


class CreatedBook(BaseModel):
    book_id: int
    name: str
    url: str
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


@tool(Toolset.STRUCTURE, write=True)
async def create_book(
    name: Annotated[str, Field(description="The book's name.", min_length=1, max_length=255)],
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
    deps: Deps = CurrentDeps(),
) -> CreatedBook:
    """Create a book.

    description is plain text. default_template_id must be a page marked as a template;
    otherwise BookStack leaves the book without one and the result says so. Refused while
    BOOKSTACK_MCP_SCOPE is set, because a new book would be outside the scope. Returns the
    new book's id, name and link.
    """
    if deps.scope.active:
        raise ScopeError(
            "create_book is not available while BOOKSTACK_MCP_SCOPE is set: a new book would be "
            "outside the scope, so this server could not use it. Nothing was written; ask the "
            "server's operator to create the book and add it to the scope."
        )
    body: dict[str, Any] = {"name": name}
    if description is not None:
        body["description"] = description
    if tags:
        body["tags"] = tag_body(tags)
    if default_template_id is not None:
        body["default_template_id"] = default_template_id

    book = await deps.client.post_json("/books", body)

    return CreatedBook(
        book_id=book["id"],
        name=book["name"],
        url=deps.links.book(str(book.get("slug", ""))),
        notes=template_note(book, default_template_id, "book"),
    )
