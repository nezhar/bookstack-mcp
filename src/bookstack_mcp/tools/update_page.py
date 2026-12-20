"""The `update_page` tool: rename, replace content, retag, move or reorder a page."""

from __future__ import annotations

import logging
from collections import Counter
from collections.abc import Mapping, Sequence
from typing import Annotated, Any

from fastmcp.exceptions import ToolError
from pydantic import BaseModel, Field

from bookstack_mcp.client.endpoints import PAGES_READ, PAGES_UPDATE
from bookstack_mcp.client.errors import BookStackError
from bookstack_mcp.config import Toolset
from bookstack_mcp.editing.errors import PageStale
from bookstack_mcp.editing.guards import check_stale
from bookstack_mcp.editing.source import PageSource, SourceField
from bookstack_mcp.editing.verify import Checks
from bookstack_mcp.tools import CurrentDeps, Deps, tool
from bookstack_mcp.tools.create_page import (
    NAME_LIMIT,
    StoredTag,
    TagInput,
    bookstack_trim,
    name_limit,
)
from bookstack_mcp.tools.page_write import (
    Move,
    PageChange,
    PageWriteResult,
    changelog_not_sent_note,
    reread_failed_note,
    write_page,
)

DEFAULT_CHANGELOG = "Updated via bookstack-mcp"


class PageLocation(BaseModel):
    """Where a page lives."""

    book_id: int
    chapter_id: int | None = Field(description="The chapter, or null at the book's top level.")


class UpdatedPage(BaseModel):
    """The outcome of update_page. Never contains the page content."""

    page_id: int
    name: str | None = Field(
        description="The page's name; as sent when the page could not be read back, and null "
        "when no name was sent then and none was read before the update."
    )
    url: str = Field(description="The page's permanent link.")
    changed: list[str] = Field(
        description="The fields sent: name, markdown or html, tags, book_id or chapter_id, "
        "priority."
    )
    location: PageLocation | None = Field(
        description="Where the page is after a move; null when it was not moved or on a dry run."
    )
    tags: list[StoredTag] | None = Field(
        description="The page's tags after the update; null when tags were not set."
    )
    dry_run: bool
    written: bool
    verified: bool | None = Field(
        description=(
            "Whether the re-read page holds every change; null when nothing was written or the "
            "page could not be read back."
        )
    )
    updated_at: str | None = Field(description="Pass as expected_updated_at to later edits.")
    revision_count: int | None
    editor: str | None = Field(
        default=None,
        description="The editor BookStack opens the page in, as read back after the update; "
        "null on a dry run or when the page could not be read back.",
    )
    content: PageWriteResult | None = Field(
        description="The content replacement: source field, sizes and diff; null when no "
        "content was sent."
    )
    notes: list[str] = Field(default_factory=list)


@tool(Toolset.CORE, write=True, idempotent=True)
async def update_page(
    page_id: Annotated[int, Field(description="The page's id.", ge=1)],
    name: Annotated[
        str | None,
        Field(description=f"New page name, {NAME_LIMIT}.", min_length=1),
        name_limit("page name", refuse_blank=True),
    ] = None,
    markdown: Annotated[
        str | None,
        Field(description="New content as markdown; replaces the whole page.", min_length=1),
    ] = None,
    html: Annotated[
        str | None,
        Field(description="New content as HTML; replaces the whole page.", min_length=1),
    ] = None,
    tags: Annotated[
        list[TagInput] | None,
        Field(
            description="The complete new tag set; replaces ALL existing tags ([] removes them)."
        ),
    ] = None,
    book_id: Annotated[
        int | None, Field(description="Move the page to this book's top level.", ge=1)
    ] = None,
    chapter_id: Annotated[
        int | None, Field(description="Move the page into this chapter.", ge=1)
    ] = None,
    priority: Annotated[
        int | None, Field(description="Sort position within the book or chapter.", ge=0)
    ] = None,
    expected_updated_at: Annotated[
        str | None,
        Field(description="The page's updated_at from your read; a changed page is refused."),
    ] = None,
    allow_shrink: Annotated[
        bool, Field(description="Allow new content under half the page's current size.")
    ] = False,
    allow_format_change: Annotated[
        bool,
        Field(
            description="Allow html on a markdown page, or markdown on an HTML page, which "
            "converts how the page is stored."
        ),
    ] = False,
    dry_run: Annotated[bool, Field(description="Preview the change without writing.")] = False,
    changelog: Annotated[
        str | None,
        Field(
            description=f'Revision note (BookStack 26.09+). Default "{DEFAULT_CHANGELOG}".',
            min_length=1,
            max_length=180,
        ),
    ] = None,
    deps: Deps = CurrentDeps(),
) -> UpdatedPage:
    """Update a page: rename it, replace its whole content, replace its tags, move or reorder it.

    Give at least one of name, markdown or html, tags, book_id or chapter_id, priority;
    they are sent in one update. markdown or html replaces the entire content: for small
    changes use edit_page, to add content use append_to_page. Send the page's own format
    (read_page shows it); html on a markdown page or markdown on an HTML page converts
    the page and is refused unless allow_format_change is set. New content under half
    the current size (when converting, its text without markup) is refused unless
    allow_shrink is set. tags REPLACES THE WHOLE TAG
    SET: to add one tag, read the page's tags first and send the full list. book_id moves
    the page to that book's top level, chapter_id into that chapter. Pass updated_at
    from your read as expected_updated_at so a page changed in the meantime is refused.
    The result lists what changed and whether the re-read page holds it (verified).
    Repeating a call leaves the page the same but may add a revision; a retry with
    expected_updated_at after a lost answer is refused as stale if the first call landed.
    """
    if markdown is not None and html is not None:
        raise ToolError("Give at most one of markdown or html, not both.")
    if book_id is not None and chapter_id is not None:
        raise ToolError("Give at most one of book_id or chapter_id, not both.")

    meta: dict[str, Any] = {}
    if name is not None:
        meta["name"] = name
    if tags is not None:
        meta["tags"] = [{"name": t.name, "value": t.value} for t in tags]
    if book_id is not None:
        meta["book_id"] = book_id
    if chapter_id is not None:
        meta["chapter_id"] = chapter_id
    if priority is not None:
        meta["priority"] = priority

    content_field: SourceField | None = None
    content_text = ""
    if markdown is not None:
        content_field, content_text = "markdown", markdown
    elif html is not None:
        content_field, content_text = "html", html

    if content_field is None and not meta:
        raise ToolError(
            "Nothing to update: give at least one of name, markdown, html, tags, book_id, "
            "chapter_id or priority."
        )
    move_to: Move | None = None
    if deps.scope.active:
        # Both write paths below check the move after reading the page and before writing
        # (`Move.check`, `Scope.require_move_item`): `u` on the page and `c` at the destination,
        # nothing when the page stays where it is. A chapter the grant hides looks missing here.
        if book_id is not None:
            move_to = Move(book_id)
        if chapter_id is not None:
            chapter = await deps.scope.chapter(chapter_id)
            move_to = Move(chapter.get("book_id"), chapter=chapter, via="chapter")

    changed = [k for k in ("name",) if k in meta]
    if content_field is not None:
        changed.append(content_field)
    changed += [k for k in ("tags", "book_id", "chapter_id", "priority") if k in meta]
    changelog_given = changelog is not None
    changelog = changelog or DEFAULT_CHANGELOG
    notes: list[str] = []

    if content_field is not None:
        field = content_field
        converted: list[SourceField] = []

        def compute(source: PageSource) -> PageChange:
            if field != source.field:
                if not allow_format_change:
                    raise ToolError(
                        f"Page {page_id} is stored as {source.field}; sending {field} would "
                        f"convert it to {'an' if field == 'html' else 'a'} {field} page. Send "
                        f"{source.field} instead, or set allow_format_change=true to convert it.",
                        log_level=logging.WARNING,
                    )
                converted.append(source.field)
            return PageChange(content_text, Checks([], [], must_equal=content_text), field=field)

        reread: list[Mapping[str, Any]] = []
        content = await write_page(
            deps,
            page_id,
            compute,
            changelog=changelog,
            dry_run=dry_run,
            expected_updated_at=expected_updated_at,
            allow_shrink=allow_shrink,
            extra_body=meta,
            on_reread=reread.append,
            changelog_given=changelog_given,
            move_to=move_to,
        )
        notes += content.notes
        content = content.model_copy(update={"notes": []})
        if content.written and content.verified is None and name is not None:
            # Not read back: the name sent is the best guess, not the one read before.
            content = content.model_copy(update={"name": name})
        stored = reread[0] if reread else None  # None on a dry run or a failed re-read
        if converted:
            notes.append(_conversion_note(converted[0], field, dry_run, stored))
        if dry_run:
            return _result(page_id, deps, changed, content, None, None, notes, content=content)
        verified = content.verified  # None when the write's re-read failed
        if stored is not None:
            mismatches = _check_metadata(stored, meta)
            notes += mismatches
            verified = verified and not mismatches
        return _result(
            page_id,
            deps,
            changed,
            content,
            stored,
            verified,
            notes,
            content=content,
            meta=meta,
            written=True,
        )

    # The same per-page lock as write_page: a guarded update sees an earlier one's write.
    async with deps.page_locks(page_id):
        page: Mapping[str, Any] | None = None
        if expected_updated_at is not None or dry_run or deps.scope.active:
            page = await deps.client.get_json(PAGES_READ.path(page_id))
            await deps.scope.require_item("page", page, need="u")
            if move_to is not None:
                await move_to.check(deps, page_id, page)
            try:
                check_stale(str(page.get("updated_at")), expected_updated_at)
            except PageStale as exc:
                raise ToolError(
                    f"Page {page_id} changed since it was read: its updated_at is "
                    f"{exc.page_updated_at}, but expected_updated_at was "
                    f"{exc.expected_updated_at}. Read the page again and decide whether the "
                    "update still applies.",
                    log_level=logging.WARNING,
                ) from exc
        if page is not None and dry_run:
            notes.append("Dry run: nothing was written.")
            return _result(page_id, deps, changed, page, None, None, notes)

        body = dict(meta)
        if deps.features.changelog:
            body["changelog"] = changelog
        elif changelog_given:
            notes.append(changelog_not_sent_note(deps.system))
        await deps.client.put_json(PAGES_UPDATE.path(page_id), body)
        try:
            stored = await deps.client.get_json(PAGES_READ.path(page_id))
        except BookStackError as exc:
            notes.append(reread_failed_note(exc))
            # The name sent, else the one read before the write; unknown without either.
            sent = {"name": meta.get("name", None if page is None else page.get("name"))}
            return _result(page_id, deps, changed, sent, None, None, notes, written=True)
    mismatches = _check_metadata(stored, meta)
    notes += mismatches
    return _result(page_id, deps, changed, stored, stored, not mismatches, notes, meta=meta)


def _conversion_note(
    old: SourceField, new: SourceField, dry_run: bool, stored: Mapping[str, Any] | None
) -> str:
    """The note on a format change: which editor BookStack opens the page in now.

    BookStack only changes a page's editor when the API user's role has editor-change.
    """
    converted = f"The page {'would be' if dry_run else 'was'} converted from {old} to {new}."
    editor = str(stored.get("editor") or "") if stored is not None else ""
    if not editor:
        return (
            f"{converted} Its editor only changes when the API user's role has the "
            "editor-change permission."
        )
    if (editor == "markdown") == (new == "markdown"):
        return f"{converted} BookStack opens it in the {editor} editor now."
    return (
        f"{converted} Its editor is still {editor}: the API user's role lacks the "
        f"editor-change permission, so people will open the page in the {editor} editor."
    )


def _result(
    page_id: int,
    deps: Deps,
    changed: list[str],
    source: Mapping[str, Any] | PageWriteResult,
    stored: Mapping[str, Any] | None,
    verified: bool | None,
    notes: list[str],
    *,
    content: PageWriteResult | None = None,
    meta: Mapping[str, Any] | None = None,
    written: bool | None = None,
) -> UpdatedPage:
    """Build the result from the latest page (or write result) and the re-read page.

    `written` defaults to "verified is not None"; pass it when a write was not verified.
    """
    name: str | None
    if isinstance(source, PageWriteResult):
        name, updated_at, revisions = source.name, source.updated_at, source.revision_count
    else:
        name = None if source.get("name") is None else str(source.get("name"))
        updated_at, revisions = source.get("updated_at"), source.get("revision_count")
    meta = meta or {}
    location = None
    tags = None
    if stored is not None:
        if "book_id" in meta or "chapter_id" in meta:
            location = PageLocation(
                book_id=int(stored["book_id"]), chapter_id=stored.get("chapter_id") or None
            )
        if "tags" in meta:
            tags = [
                StoredTag(name=str(t.get("name", "")), value=str(t.get("value") or ""))
                for t in stored.get("tags") or []
            ]
    if written is None:
        written = verified is not None
    return UpdatedPage(
        page_id=page_id,
        name=name,
        url=deps.links.page(page_id),
        changed=changed,
        location=location,
        tags=tags,
        dry_run=not written,
        written=written,
        verified=verified,
        updated_at=None if updated_at is None else str(updated_at),
        revision_count=revisions,
        editor=None if stored is None or stored.get("editor") is None else str(stored["editor"]),
        content=content,
        notes=notes,
    )


def _check_metadata(page: Mapping[str, Any], meta: Mapping[str, Any]) -> list[str]:
    """Compare the re-read page with the metadata sent; one note per mismatch."""
    problems: list[str] = []
    if "name" in meta and bookstack_trim(str(page.get("name", ""))) != bookstack_trim(meta["name"]):
        problems.append(f"name: sent {meta['name']!r}, but the page is named {page.get('name')!r}.")
    if "tags" in meta and _tag_set(page.get("tags") or []) != _tag_set(meta["tags"]):
        problems.append("tags: the stored tags differ from the tags sent.")
    if "book_id" in meta and (page.get("book_id") != meta["book_id"] or page.get("chapter_id")):
        problems.append(
            f"book_id: the page was to move to the top level of book {meta['book_id']}, but "
            f"it is in book {page.get('book_id')}, chapter {page.get('chapter_id') or 'none'}."
        )
    if "chapter_id" in meta and page.get("chapter_id") != meta["chapter_id"]:
        problems.append(
            f"chapter_id: the page was to move into chapter {meta['chapter_id']}, but it is in "
            f"chapter {page.get('chapter_id') or 'none'}."
        )
    if "priority" in meta and page.get("priority") != meta["priority"]:
        problems.append(
            f"priority: sent {meta['priority']}, but the page's priority is {page.get('priority')}."
        )
    if problems:
        problems.append("Read the page to see what BookStack stored.")
    return problems


def _tag_set(tags: Sequence[Mapping[str, Any]]) -> Counter[tuple[str, str]]:
    return Counter(
        (str(t.get("name", "")).strip(), str(t.get("value") or "").strip()) for t in tags
    )
