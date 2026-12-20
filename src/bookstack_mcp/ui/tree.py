"""Items for the grant editor, read through a picker scope (`accounts.grants.picker_scope`).

A hidden or missing item raises `BookStackNotFound` alike, so the editor cannot tell them
apart. Names from BookStack are untrusted: templates show them escaped."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from typing import Any

from bookstack_mcp.client import BookStackClient
from bookstack_mcp.client.endpoints import BOOKS_READ, CHAPTERS_READ, PAGES_READ, SHELVES_READ
from bookstack_mcp.config import GrantKind, Rights
from bookstack_mcp.scope import Scope, not_found

__all__ = ["NAME_MAX", "Read", "read_item", "resolve_item", "rights_on"]

NAME_MAX = 200
"""The longest item name kept as an entry's label."""

_READS = {"page": PAGES_READ, "chapter": CHAPTERS_READ, "book": BOOKS_READ, "shelf": SHELVES_READ}

Read = Callable[[GrantKind, int], Awaitable[Mapping[str, Any]]]
"""Reads an item from BookStack (`read_item`, or a caller's counted and cached version)."""


def _name(item: Mapping[str, Any]) -> str:
    name = item.get("name")
    return name[:NAME_MAX] if isinstance(name, str) else ""


async def read_item(client: BookStackClient, kind: GrantKind, item_id: int) -> Mapping[str, Any]:
    """`GET` the item; `BookStackNotFound` when BookStack has none (or answers no object)."""
    item = await client.get_json(_READS[kind].path(item_id))
    if not isinstance(item, Mapping):
        raise not_found(kind)
    return item


async def rights_on(
    scope: Scope, kind: GrantKind, item_id: int, item: Mapping[str, Any]
) -> Rights | None:
    """`scope`'s rights on the item, `None` unless they include `r`. A book or shelf needs no
    `item` (pass `{}`); a page or chapter needs it as read (`book_id`, `chapter_id`)."""
    if kind == "book":
        rights = await scope.book_rights(item_id)
    elif kind == "shelf":
        rights = scope.shelf_rights(item_id)
    else:
        rights = await scope.item_rights(kind, item)
    return rights if rights is not None and "r" in rights else None


async def resolve_item(
    client: BookStackClient,
    scope: Scope,
    kind: GrantKind,
    item_id: int,
    *,
    read: Read | None = None,
) -> tuple[str, Rights]:
    """Read item `kind`/`item_id` (with `read`, else `read_item`) and return its name (cut to
    `NAME_MAX` characters) and `scope`'s rights on it, which include `r`. Raises
    `BookStackNotFound` when BookStack has no such item or `scope` cannot read it. A book or
    shelf `scope` cannot read is not read from BookStack at all."""

    async def plain(kind: GrantKind, item_id: int) -> Mapping[str, Any]:
        return await read_item(client, kind, item_id)

    reader = read or plain
    rights: Rights | None
    if kind in ("book", "shelf"):
        rights = await rights_on(scope, kind, item_id, {})
        if rights is None:
            raise not_found(kind)
        item = await reader(kind, item_id)
    else:
        item = await reader(kind, item_id)
        rights = await rights_on(scope, kind, item_id, item)
        if rights is None:
            raise not_found(kind)
    return _name(item), rights
