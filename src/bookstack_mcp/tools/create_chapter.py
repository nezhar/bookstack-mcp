"""The `create_chapter` tool: create a chapter in a book."""

from __future__ import annotations

from typing import Annotated, Any

from pydantic import BaseModel, Field

from bookstack_mcp.client.endpoints import CHAPTERS_CREATE
from bookstack_mcp.config import Toolset
from bookstack_mcp.tools import CurrentDeps, Deps, tool
from bookstack_mcp.tools.create_book import DESCRIPTION_MAX, tag_body, template_note
from bookstack_mcp.tools.create_page import NAME_LIMIT, TagInput, name_limit


class CreatedChapter(BaseModel):
    chapter_id: int
    name: str
    url: str
    book_id: int
    notes: list[str] = Field(default_factory=list, description="Things worth telling the user.")


@tool(Toolset.STRUCTURE, write=True)
async def create_chapter(
    book_id: Annotated[int, Field(description="The book to create the chapter in.", ge=1)],
    name: Annotated[
        str,
        Field(description=f"The chapter's name, {NAME_LIMIT}.", min_length=1),
        name_limit("chapter name"),
    ],
    description: Annotated[
        str | None,
        Field(description="Plain-text description of the chapter.", max_length=DESCRIPTION_MAX),
    ] = None,
    tags: Annotated[
        list[TagInput] | None, Field(description="Tags to set, as name and value.")
    ] = None,
    priority: Annotated[
        int | None,
        Field(description="Sort position within the book; default: after everything else.", ge=0),
    ] = None,
    default_template_id: Annotated[
        int | None,
        Field(description="A template page that new pages in this chapter start from.", ge=1),
    ] = None,
    deps: Deps = CurrentDeps(),
) -> CreatedChapter:
    """Create a chapter in a book.

    description is plain text. default_template_id must be a page marked as a template;
    otherwise BookStack leaves the chapter without one and the result says so. Returns the
    new chapter's id and link.
    """
    if deps.scope.active:
        await deps.scope.require(book_id, write=True)
        if default_template_id is not None:
            await deps.scope.page(default_template_id)

    body: dict[str, Any] = {"book_id": book_id, "name": name}
    if description is not None:
        body["description"] = description
    if tags:
        body["tags"] = tag_body(tags)
    if priority is not None:
        body["priority"] = priority
    if default_template_id is not None:
        body["default_template_id"] = default_template_id

    chapter = await deps.client.post_json(CHAPTERS_CREATE.path(), body)

    return CreatedChapter(
        chapter_id=chapter["id"],
        name=chapter["name"],
        url=deps.links.chapter(str(chapter.get("book_slug", "")), str(chapter.get("slug", ""))),
        book_id=chapter["book_id"],
        notes=template_note(chapter, default_template_id, "chapter"),
    )
