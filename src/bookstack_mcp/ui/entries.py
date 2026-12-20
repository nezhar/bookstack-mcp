"""What the two entry editors share: the grant editor (`grant_views`) and the allowance editor
(`admin_views`). Both list entries with a label taken when the item was added, add one item
per form post (by id or from the picker), save the ticked rights (`accounts.grants.EntryEdit`)
checked against a picker scope (`accounts.grants.check_entries_within`), and carry the edited
record's version in every form.

Item names are untrusted: they reach only templates, which escape them, and never a log line
or an audit row."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping, Sequence
from typing import TYPE_CHECKING, Any, Literal
from urllib.parse import parse_qs

from starlette.exceptions import HTTPException
from starlette.requests import Request

from bookstack_mcp.accounts.grants import GRANT_KINDS, check_entries_within, entry_key
from bookstack_mcp.client import BookStackError, BookStackNotFound
from bookstack_mcp.config import GrantEntry, GrantKind, Rights
from bookstack_mcp.scope import GrantLayer, Scope
from bookstack_mcp.ui.security import Signed, parse_id
from bookstack_mcp.ui.tree import (
    PAGE_SIZE,
    Reads,
    TooManyReads,
    TreeLevel,
    level_query,
    rights_on,
    tree_level,
)

if TYPE_CHECKING:
    from bookstack_mcp.ui.app import Ui

__all__ = [
    "BROWSE_TOO_MANY_READS",
    "KIND_NAMES",
    "NOT_GRANTABLE",
    "TOO_MANY_READS",
    "UNREADABLE",
    "back_query",
    "browse_level",
    "detail",
    "entry_problems",
    "entry_rows",
    "form_kind",
    "form_version",
    "parse_level",
    "query_level",
    "reads_for",
]

NOT_GRANTABLE = "No such item, or outside what you may grant."
UNREADABLE = "BookStack could not be read. Try again in a moment."
TOO_MANY_READS = (
    "Too many BookStack reads from your editor pages in the last minute: nothing was saved. "
    "Wait a minute and try again."
)
BROWSE_TOO_MANY_READS = (
    "Too many BookStack reads from your editor pages in the last minute. "
    "Wait a minute and browse again."
)
KIND_NAMES = {"shelf": "Shelf", "book": "Book", "chapter": "Chapter", "page": "Page"}
_LEVEL_KINDS = ("shelf", "book", "chapter")
_OFFSET_MAX = 1_000_000


def reads_for(ui: Ui, user_id: int) -> Reads:
    """BookStack reads for one request, each counted against the user's `ReadLimit`."""
    return Reads(ui.client, lambda: ui.reads.take(user_id))


def parse_level(params: Mapping[str, Sequence[str]]) -> dict[str, int] | None:
    """The picker level a query names: `shelf`, `book` or `chapter` with an id, or the root
    (`browse`, with an `offset`: a multiple of `PAGE_SIZE`, at most `_OFFSET_MAX`); `None`
    without any of them. Raises `HTTPException(400)` for anything else (two levels, a repeated
    key, a bad number)."""
    if any(len(values) != 1 for values in params.values()):
        raise HTTPException(400)
    given = [kind for kind in _LEVEL_KINDS if kind in params]
    if not given and "browse" not in params and "offset" not in params:
        return None
    if len(given) > 1 or (given and "offset" in params):
        raise HTTPException(400)
    if given:
        return {given[0]: parse_id(params[given[0]][0])}
    text = params.get("offset", ["0"])[0]
    offset = 0 if text == "0" else parse_id(text)
    if offset > _OFFSET_MAX or offset % PAGE_SIZE:
        raise HTTPException(400)
    return {"offset": offset}


def query_level(request: Request) -> dict[str, int] | None:
    params = request.query_params
    return parse_level({key: params.getlist(key) for key in params})


def back_query(signed: Signed) -> str:
    """Where an add from the picker returns to: the level in the form field `at` (`shelf=3`),
    rebuilt from its numbers; empty when it names none or is malformed."""
    try:
        level = parse_level(parse_qs(signed.form.get("at", ""), keep_blank_values=True))
    except HTTPException:
        return ""
    return f"?{level_query(**level)}#browse" if level is not None else ""


def form_version(signed: Signed, *, zero: bool = False) -> int:
    """The version the form was made from (hidden field `version`); 400 without one. `zero`
    allows 0, an allowance's version before it is first set."""
    text = signed.form.get("version", "")
    if zero and text == "0":
        return 0
    return parse_id(text)


def form_kind(signed: Signed) -> GrantKind:
    """The kind an add form names (field `kind`); 400 for anything else."""
    typed = signed.form.get("kind", "")
    for kind in GRANT_KINDS:
        if typed == kind:
            return kind
    raise HTTPException(400)


def detail(entries: Sequence[GrantEntry]) -> str:
    """Entries as the audit log keeps them: `kind:id=rights`, nothing else."""
    return ",".join(str(entry) for entry in entries)


def entry_rows(entries: Sequence[GrantEntry], labels: Mapping[str, str]) -> list[dict[str, Any]]:
    """The entries table's rows: kind, id, form key, the label taken when added, rights."""
    return [
        {
            "kind": entry.kind,
            "kind_name": KIND_NAMES[entry.kind],
            "id": entry.id,
            "key": entry_key(entry.kind, entry.id),
            "label": labels.get(entry_key(entry.kind, entry.id), ""),
            "rights": entry.rights,
        }
        for entry in entries
    ]


async def browse_level(
    ui: Ui,
    user_id: int,
    scope: Scope,
    level: dict[str, int],
    *,
    own: Sequence[GrantEntry] = (),
) -> tuple[TreeLevel | None, str | None]:
    """The picker level through `scope`, read on `user_id`'s read limit, or why it cannot be
    shown. `own`: entries whose items the root lists too (a user's allowance)."""
    try:
        found = await tree_level(
            ui.client, scope, **level, own_entries=own, reads=reads_for(ui, user_id)
        )
    except BookStackNotFound:
        return None, NOT_GRANTABLE
    except TooManyReads:
        return None, BROWSE_TOO_MANY_READS
    except BookStackError:
        return None, UNREADABLE
    return found, None


async def entry_problems(
    ui: Ui,
    user_id: int,
    picker: Callable[[], Awaitable[Scope]],
    old: Sequence[GrantEntry],
    new: Sequence[GrantEntry],
    *,
    source: Literal["grant", "allowance"],
) -> list[str]:
    """Why `new` may not replace `old` (`check_entries_within`): what may be given is the
    picker scope's rights (`picker`, built only when needed); what `new` gives is read within
    the env grant alone, as layer `source`. Reads count against `user_id`'s limit and raise
    `TooManyReads` past it, or `BookStackError`."""
    reader = reads_for(ui, user_id)
    scope: Scope | None = None
    given = ui.env_scope.narrowed([GrantLayer(tuple(new), source=source)])

    async def rights(within: Scope, kind: GrantKind, item_id: int) -> Rights | None:
        try:
            item = {} if kind in ("book", "shelf") else await reader(kind, item_id)
        except BookStackNotFound:
            return None
        return await rights_on(within, kind, item_id, item)

    async def grantable(kind: GrantKind, item_id: int) -> Rights | None:
        nonlocal scope
        if scope is None:
            scope = await picker()
        return await rights(scope, kind, item_id)

    async def granted(kind: GrantKind, item_id: int) -> Rights | None:
        return await rights(given, kind, item_id)

    return await check_entries_within(old, new, grantable, granted)
