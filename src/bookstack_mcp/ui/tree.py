"""Items for the grant editor, read through a picker scope (`accounts.grants.picker_scope`).

A hidden or missing item raises `BookStackNotFound` alike, so the editor cannot tell them
apart. Names from BookStack are untrusted: templates show them escaped."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from bookstack_mcp.client import BookStackClient
from bookstack_mcp.client.endpoints import BOOKS_READ, SHELVES_READ
from bookstack_mcp.config import GrantKind, Rights
from bookstack_mcp.scope import Scope, not_found

__all__ = ["NAME_MAX", "resolve_item"]

NAME_MAX = 200
"""The longest item name kept as an entry's label."""


def _name(item: object) -> str:
    name = item.get("name") if isinstance(item, Mapping) else None
    return name[:NAME_MAX] if isinstance(name, str) else ""


async def resolve_item(
    client: BookStackClient, scope: Scope, kind: GrantKind, item_id: int
) -> tuple[str, Rights]:
    """Read item `kind`/`item_id` and return its name (cut to `NAME_MAX` characters) and
    `scope`'s rights on it, which include `r`. Raises `BookStackNotFound` when BookStack has
    no such item or `scope` cannot read it."""
    rights: Rights | None
    item: Mapping[str, Any]
    if kind == "page":
        item = await scope.page(item_id)
        rights = await scope.item_rights("page", item)
    elif kind == "chapter":
        item = await scope.chapter(item_id)
        rights = await scope.item_rights("chapter", item)
    elif kind == "book":
        await scope.require(item_id, via="book")  # before the read: a hidden book is not read
        item = await client.get_json(BOOKS_READ.path(item_id))
        rights = await scope.book_rights(item_id)
    else:
        scope.require_shelf(item_id)
        item = await client.get_json(SHELVES_READ.path(item_id))
        rights = scope.shelf_rights(item_id)
    if rights is None or "r" not in rights:
        raise not_found(kind)
    return _name(item), rights
