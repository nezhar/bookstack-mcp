"""The `create_page` tool: create a page in a book or chapter, optionally from a template."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Annotated, Any

from fastmcp.exceptions import ToolError
from pydantic import AfterValidator, BaseModel, Field, field_validator

from bookstack_mcp.client.endpoints import PAGES_CREATE, PAGES_READ
from bookstack_mcp.config import Toolset
from bookstack_mcp.editing.source import SourceField, select_source
from bookstack_mcp.tools import CurrentDeps, Deps, tool

DEFAULT_CHANGELOG = "Created via bookstack-mcp"
NAME_MAX_CHARS = 191
"""Longest name of a book, chapter, shelf or page, and longest tag name and tag value, that
BookStack keeps once it has trimmed them (see `BOOKSTACK_TRIMMED`): it stores them in
191-character columns (Laravel's string columns under `Schema::defaultStringLength(191)`)
and, as its database runs without strict mode, cuts longer text without an error. Its own
validation allows 255."""
BOOKSTACK_TRIMMED = (
    "\x00\x09\x0a\x0b\x0c\x0d\x20\x85\xa0\xad\u034f\u061c\u115f\u1160\u1680\u17b4\u17b5\u180e"
    "\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a\u200b\u200c\u200d"
    "\u200e\u200f\u2028\u2029\u202f\u205f\u2060\u2061\u2062\u2063\u2064\u2065\u206a\u206b"
    "\u206c\u206d\u206e\u206f\u2800\u3000\u3164\ufeff\uffa0\U0001d159\U0001d173\U0001d174"
    "\U0001d175\U0001d176\U0001d177\U0001d178\U0001d179\U0001d17a\U000e0020"
)
"""The characters BookStack trims from both ends of every string it receives, before it checks
or stores it: its TrimStrings middleware calls Laravel 12's `Str::trim`, which strips what
PCRE's Unicode `\\s`, `Str::INVISIBLE_CHARACTERS` and PHP's `trim` remove. The control
characters U+001C to U+001F, which Python's `str.strip` also removes, are kept."""
ROOM_HINT = "not counting whitespace or invisible characters at either end"
NAME_LIMIT = f"at most {NAME_MAX_CHARS} characters ({ROOM_HINT})"


def bookstack_trim(text: str) -> str:
    """`text` as BookStack keeps it: without `BOOKSTACK_TRIMMED` characters at either end."""
    return text.strip(BOOKSTACK_TRIMMED)


def _fits(what: str, text: str) -> str:
    """`text`, after checking that BookStack keeps all of it once trimmed."""
    kept = len(bookstack_trim(text))
    if kept > NAME_MAX_CHARS:
        raise ValueError(
            f"the {what} has {kept} characters once BookStack trims its ends; BookStack keeps "
            f"only the first {NAME_MAX_CHARS} and cuts the rest without an error"
        )
    return text


def name_limit(what: str, *, refuse_blank: bool = False) -> AfterValidator:
    """The validator for the name of a book, chapter, shelf or page (`what`, as in "book
    name"): at most `NAME_MAX_CHARS` characters once BookStack trims it. A `None` passes.

    `refuse_blank` for updates: BookStack refuses a name that is blank once trimmed when it
    creates an item, but stores it as an empty name on an update.
    """

    def check(name: str | None) -> str | None:
        if name is None:
            return None
        if refuse_blank and not bookstack_trim(name):
            raise ValueError(
                f"{what} must not be blank: BookStack trims whitespace and invisible characters "
                f"from both ends and would store an empty {what}"
            )
        return _fits(what, name)

    return AfterValidator(check)


class TagInput(BaseModel):
    """A tag to set on the page."""

    name: str = Field(
        description=f"Tag name, at most {NAME_MAX_CHARS} characters ({ROOM_HINT}).", min_length=1
    )
    value: str = Field(
        default="",
        description=(
            f"Tag value, at most {NAME_MAX_CHARS} characters ({ROOM_HINT}); empty for a "
            "name-only tag."
        ),
    )

    @field_validator("name")
    @classmethod
    def _kept_by_bookstack(cls, name: str) -> str:
        # BookStack drops a tag whose trimmed name is "" or "0" without an error.
        if bookstack_trim(name) in ("", "0"):
            raise ValueError(
                f"tag name {name!r} is blank or 0 once BookStack trims its ends, so BookStack "
                "would drop the tag; give it a name"
            )
        return _fits("tag name", name)

    @field_validator("value")
    @classmethod
    def _value_fits(cls, value: str) -> str:
        return _fits("tag value", value)


class StoredTag(BaseModel):
    """A tag as stored; the limits of `TagInput` apply to tags sent, not to tags read back."""

    name: str
    value: str


class CreatedPage(BaseModel):
    page_id: int
    name: str
    url: str = Field(description="The page's permanent link.")
    book_id: int
    chapter_id: int | None = Field(description="The chapter, or null for a page in a book.")
    editor: str = Field(description="The editor BookStack opens the page in.")
    source_field: SourceField = Field(
        description="Where the page's source is stored: markdown, or html (raw_html)."
    )
    updated_at: str = Field(description="Pass as expected_updated_at to later edits.")
    notes: list[str] = Field(default_factory=list, description="Things worth telling the user.")


@tool(Toolset.CORE, write=True)
async def create_page(
    name: Annotated[
        str,
        Field(description=f"The page name, {NAME_LIMIT}.", min_length=1),
        name_limit("page name"),
    ],
    book_id: Annotated[
        int | None,
        Field(description="Book to create the page in. Give this or chapter_id.", ge=1),
    ] = None,
    chapter_id: Annotated[
        int | None,
        Field(description="Chapter to create the page in. Give this or book_id.", ge=1),
    ] = None,
    markdown: Annotated[
        str | None,
        Field(description="Page content as markdown (the default format).", min_length=1),
    ] = None,
    html: Annotated[
        str | None,
        Field(description="Page content as HTML, instead of markdown.", min_length=1),
    ] = None,
    template_page_id: Annotated[
        int | None,
        Field(
            description="Page whose stored content to copy when no markdown or html is given.",
            ge=1,
        ),
    ] = None,
    tags: Annotated[
        list[TagInput] | None, Field(description="Tags to set, as name and value.")
    ] = None,
    priority: Annotated[
        int | None, Field(description="Sort position within the book or chapter.", ge=0)
    ] = None,
    changelog: Annotated[
        str | None,
        Field(
            description="Revision note (BookStack 26.09+). Defaults to 'Created via "
            "bookstack-mcp'.",
            min_length=1,
            max_length=180,
        ),
    ] = None,
    deps: Deps = CurrentDeps(),
) -> CreatedPage:
    """Create a page in a book or chapter.

    Give exactly one of book_id or chapter_id, and the content as markdown (preferred) or
    html. Without content, template_page_id is required and that page's stored content is
    copied. Images embedded as base64 data URLs (data:image/png;base64,...) are turned into
    gallery images by BookStack itself. Returns the new page's id, link and updated_at.
    """
    if (book_id is None) == (chapter_id is None):
        raise ToolError("Give exactly one of book_id or chapter_id.")
    if markdown is not None and html is not None:
        raise ToolError("Give at most one of markdown or html, not both.")

    if deps.scope.active:
        if book_id is not None:
            await deps.scope.require(book_id, need="c")
        else:
            await deps.scope.chapter(chapter_id or 0, need="c")

    notes: list[str] = []
    field: SourceField
    content: str
    if markdown is not None:
        field, content = "markdown", markdown
    elif html is not None:
        field, content = "html", html
    elif template_page_id is not None:
        template = await deps.client.get_json(PAGES_READ.path(template_page_id))
        await deps.scope.require_item("page", template if isinstance(template, Mapping) else {})
        source = select_source(template)
        if not source.text:
            raise ToolError(
                f"Template page {template_page_id} has no content; "
                "give markdown or html, or another template_page_id."
            )
        field, content = source.field, source.text
    else:
        raise ToolError(
            "No content given: pass markdown (preferred) or html, "
            "or template_page_id to copy a template page."
        )
    if template_page_id is not None and (markdown is not None or html is not None):
        notes.append(f"Template page {template_page_id} was not used, because content was given.")

    body: dict[str, Any] = {"name": name, field: content}
    if book_id is not None:
        body["book_id"] = book_id
    else:
        body["chapter_id"] = chapter_id
    if tags:
        body["tags"] = [{"name": t.name, "value": t.value} for t in tags]
    if priority is not None:
        body["priority"] = priority
    if deps.features.changelog:
        body["changelog"] = changelog or DEFAULT_CHANGELOG
    elif changelog is not None:
        notes.append("The changelog was not saved: revision notes need BookStack 26.09 or later.")

    page = await deps.client.post_json(PAGES_CREATE.path(), body)

    editor = page.get("editor") or ""
    if field == "markdown" and editor != "markdown":
        notes.append(
            "The content was sent as markdown, but the page's editor is "
            f"{editor or 'not markdown'}: the AI user's role lacks the editor-change "
            "permission, so people will open the page in the WYSIWYG editor."
        )

    return CreatedPage(
        page_id=page["id"],
        name=page["name"],
        url=deps.links.page(page["id"]),
        book_id=page["book_id"],
        chapter_id=page.get("chapter_id") or None,
        editor=editor,
        source_field=select_source(page).field,
        updated_at=str(page["updated_at"]),
        notes=notes,
    )
