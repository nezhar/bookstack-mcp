"""Links to chapters that keep a book the grant hides out of the answer."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from bookstack_mcp.client.links import Links
from bookstack_mcp.tools._base import Deps


async def chapter_url(deps: Deps, chapter: Mapping[str, Any]) -> str | None:
    """The web link of `chapter` (as read from BookStack), or `None` when the grant hides its
    book: a chapter's link holds its book's slug, and a chapter granted by its own entry must
    not tell the name of a book the grant hides. BookStack has no permanent link for
    chapters, as it has for pages."""
    if not await deps.scope.can_read(chapter.get("book_id")):
        return None
    fallback = deps.links.chapter(
        str(chapter.get("book_slug") or ""), str(chapter.get("slug") or "")
    )
    return Links.prefer(dict(chapter), fallback)
