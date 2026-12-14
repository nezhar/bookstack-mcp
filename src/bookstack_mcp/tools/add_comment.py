"""The `add_comment` tool: comment on a page, reply, or archive and unarchive a thread."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from typing import Annotated, Any

from fastmcp.exceptions import ToolError
from pydantic import BaseModel, Field

from bookstack_mcp.client import BookStackServerError, BookStackUnavailable
from bookstack_mcp.client.endpoints import COMMENTS_CREATE, COMMENTS_UPDATE
from bookstack_mcp.config import Toolset
from bookstack_mcp.content.anchor import Anchor, AnchorError, anchor_text, find_anchor
from bookstack_mcp.content.comments import comment_html, comment_tree, walk
from bookstack_mcp.tools import CurrentDeps, Deps, tool

TEXT_MAX_CHARS = 10_000
QUOTE_MAX_CHARS = 1_000


class CommentResult(BaseModel):
    """The comment written, or the thread archived or unarchived."""

    page_id: int
    id: int = Field(description="The comment's id.")
    local_id: int = Field(description="The comment's number on the page; reply_to takes it.")
    parent_id: int | None = Field(description="The local_id it replies to; null for a thread.")
    archived: bool
    quote: str | None = Field(
        description="The page text the comment is anchored to, as it reads on the page."
    )
    url: str = Field(description="Link to the comment on the page.")
    written: bool = Field(description="False when the thread already was in the state asked.")
    notes: list[str] = Field(default_factory=list)


@tool(Toolset.COLLAB, write=True, needs={"comments_api"}, title="Add comment")
async def add_comment(
    page_id: Annotated[int, Field(description="The page's id.", ge=1)],
    text: Annotated[
        str | None,
        Field(
            description="The comment as plain text; each line becomes a paragraph.",
            min_length=1,
            max_length=TEXT_MAX_CHARS,
        ),
    ] = None,
    reply_to: Annotated[
        int | None,
        Field(
            description="Reply to the comment with this local_id (list_comments shows it), "
            "not its id.",
            ge=1,
        ),
    ] = None,
    quote: Annotated[
        str | None,
        Field(
            description="Anchor the comment to this passage: the page's text exactly as it "
            "reads (whitespace may differ), from within one paragraph, heading, list item or "
            "table cell, not from a code block, long enough to appear only once.",
            min_length=1,
            max_length=QUOTE_MAX_CHARS,
        ),
    ] = None,
    archive_comment_id: Annotated[
        int | None,
        Field(
            description="Instead of commenting: archive or unarchive the thread that starts "
            "with this comment (its id from list_comments).",
            ge=1,
        ),
    ] = None,
    archived: Annotated[
        bool | None,
        Field(description="With archive_comment_id: true archives the thread, false restores it."),
    ] = None,
    deps: Deps = CurrentDeps(),
) -> CommentResult:
    """Comment on a page, reply to a comment, or archive or unarchive a comment thread.

    - Comment: give text. To anchor the comment to a passage of the page, also give quote;
      it must appear once on the page (read_page shows the text).
    - Reply: give text and reply_to, the local_id of the comment to answer.
    - Archive or unarchive: give archive_comment_id (the id of a thread's first comment)
      and archived, without text. Replies cannot be archived on their own.

    Comments are visible to everyone who can see the page.
    """
    if archive_comment_id is not None:
        if text is not None or reply_to is not None or quote is not None:
            raise ToolError(
                "archive_comment_id archives or unarchives a thread; leave out text, reply_to "
                "and quote, or leave out archive_comment_id to write a comment."
            )
        if archived is None:
            raise ToolError(
                "Give archived with archive_comment_id: true to archive the thread, false to "
                "unarchive it."
            )
        page = await deps.scope.page(page_id, write=True)
        return await _archive(deps, page, page_id, archive_comment_id, archived)
    if archived is not None:
        raise ToolError("archived needs archive_comment_id, the id of the thread to change.")
    if text is None:
        raise ToolError(
            "Give text to comment (with reply_to to reply), or archive_comment_id and archived "
            "to archive or unarchive a thread."
        )
    body_html = comment_html(text)
    if not body_html:
        raise ToolError("text is empty: give the comment's text.")

    page = await deps.scope.page(page_id, write=True)
    active, archived_threads = comment_tree(page)
    if reply_to is not None and reply_to not in {
        node.local_id for node, _ in walk([*active, *archived_threads])
    }:
        raise ToolError(
            f"Page {page_id} has no comment #{reply_to}. reply_to takes a comment's local_id, "
            "its number on the page as list_comments shows it, not its id."
        )
    body: dict[str, Any] = {"page_id": page_id, "html": body_html}
    if reply_to is not None:
        body["reply_to"] = reply_to
    anchored: str | None = None
    if quote is not None:
        try:
            # Parsing a large page takes a while: keep it off the event loop.
            anchor = await asyncio.to_thread(_anchor, page, quote, deps.scope.active)
        except AnchorError as exc:
            raise ToolError(str(exc)) from exc
        body["content_ref"] = anchor.content_ref
        anchored = anchor.text

    try:
        created: Mapping[str, Any] = await deps.client.post_json(COMMENTS_CREATE.path(), body)
    except (BookStackServerError, BookStackUnavailable) as exc:
        # The request may have reached BookStack before the answer was lost, and a POST is
        # not repeated: say so, so that a retry does not post the comment twice.
        exc.hint = (
            f"The comment may have been stored all the same: call list_comments with "
            f"page_id={page_id} before trying again, so that it is not added twice. {exc.hint}"
        )
        raise
    notes: list[str] = []
    if anchored is not None and created.get("content_ref") != body["content_ref"]:
        notes.append("BookStack did not store the anchor: the comment was added without a quote.")
        anchored = None
    parent = created.get("parent_id")
    if reply_to is not None and parent != reply_to:
        stored_as = f"a reply to #{parent}" if parent else "a new thread"
        notes.append(f"BookStack stored the comment as {stored_as}, not as a reply to #{reply_to}.")
    local_id = int(created.get("local_id") or 0)
    return CommentResult(
        page_id=page_id,
        id=int(created.get("id") or 0),
        local_id=local_id,
        parent_id=parent if isinstance(parent, int) else None,
        archived=bool(created.get("archived")),
        quote=anchored,
        url=f"{deps.links.page(page_id)}#comment{local_id}",
        written=True,
        notes=notes,
    )


def _anchor(page: Mapping[str, Any], quote: str, scoped: bool) -> Anchor:
    return find_anchor(anchor_text(page, scoped=scoped), quote)


async def _archive(
    deps: Deps, page: Mapping[str, Any], page_id: int, comment_id: int, archived: bool
) -> CommentResult:
    active, archived_threads = comment_tree(page)
    found = next(
        (
            (node, root)
            for node, root in walk([*active, *archived_threads])
            if node.id == comment_id
        ),
        None,
    )
    if found is None:
        raise ToolError(
            f"Page {page_id} has no comment with id {comment_id}; list_comments shows the ids "
            "of its comments."
        )
    node, root = found
    if node.parent_id is not None:
        message = (
            f"Comment {comment_id} is a reply; only the first comment of a thread can be "
            "archived or unarchived."
        )
        if root is not node:
            message += f" Its thread starts with comment {root.id}."
        raise ToolError(message)
    url = f"{deps.links.page(page_id)}#comment{node.local_id}"
    result = CommentResult(
        page_id=page_id,
        id=node.id,
        local_id=node.local_id,
        parent_id=None,
        archived=archived,
        quote=None,
        url=url,
        written=False,
    )
    if node.archived == archived:
        state = "archived" if archived else "not archived"
        return result.model_copy(update={"notes": [f"The thread already was {state}."]})
    updated: Mapping[str, Any] = await deps.client.put_json(
        COMMENTS_UPDATE.path(comment_id), {"archived": archived}
    )
    stored = bool(updated.get("archived"))
    notes = [] if stored == archived else ["BookStack did not change the thread's archived state."]
    return result.model_copy(update={"archived": stored, "written": True, "notes": notes})
