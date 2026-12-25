"""What a grant gives (`layers_for`: the layers a request with a grant token resolves over),
and the rules for editing one: limits, names, the picker scope and the entries form."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass

from bookstack_mcp.accounts.store import MAX_ENTRIES, MAX_OPEN_GRANTS, ActiveGrant, Store, User
from bookstack_mcp.config import (
    RIGHT_ORDER,
    GrantEntry,
    GrantKind,
    Rights,
    format_rights,
    parse_grant,
)
from bookstack_mcp.logs import printable
from bookstack_mcp.scope import GrantLayer, Scope

__all__ = [
    "DEFAULT_LIFETIME_DAYS",
    "GRANT_KINDS",
    "MAX_ENTRIES",
    "MAX_OPEN_GRANTS",
    "NAME_MAX",
    "TOKEN_LIFETIMES_DAYS",
    "EntryEdit",
    "Resolve",
    "check_entries_within",
    "check_grant_name",
    "entry_key",
    "layers_for",
    "picker_scope",
]

TOKEN_LIFETIMES_DAYS = (7, 30, 90, 365)
DEFAULT_LIFETIME_DAYS = 90
NAME_MAX = 100
GRANT_KINDS: tuple[GrantKind, ...] = ("shelf", "book", "chapter", "page")

Resolve = Callable[[GrantKind, int], Awaitable[Rights | None]]
"""What the editor may grant on an item: the picker scope's rights on it, `None` when the
item is missing or the picker scope hides it."""


def layers_for(active: ActiveGrant) -> list[GrantLayer]:
    """The grant's entries, then its owner's allowance (a user's; admins have none), for
    `Scope.narrowed`, which puts them in front of the env layer."""
    layers = [GrantLayer(active.entries, source="grant", label=f"grant {active.grant_id}")]
    if active.allowance is not None:
        layers.append(GrantLayer(active.allowance, source="allowance"))
    return layers


def check_grant_name(name: str) -> str:
    """`name` trimmed: 1 to `NAME_MAX` characters, none of them a control, format or line
    separator character (`logs.printable`). Raises `ValueError` saying what is wrong, never
    quoting the name."""
    name = name.strip()
    if not name:
        raise ValueError("Give the grant a name.")
    if len(name) > NAME_MAX:
        raise ValueError(f"A grant's name has at most {NAME_MAX} characters.")
    if printable(name, NAME_MAX) != name:
        raise ValueError("A grant's name may not hold control or invisible characters.")
    return name


async def picker_scope(env_scope: Scope, store: Store, user: User) -> Scope:
    """What `user` may grant: the env grant for an admin; for a user, the env grant narrowed
    to their allowance (none: an empty layer, so nothing)."""
    if user.role == "admin":
        return env_scope
    allowance, _labels = await store.allowance(user.id)
    return env_scope.narrowed([GrantLayer(allowance, source="allowance")])


def entry_key(kind: str, item_id: int) -> str:
    """`kind:id`: how forms and stored labels name an entry."""
    return f"{kind}:{item_id}"


@dataclass(frozen=True)
class EntryEdit:
    """An entries form: the entries it lists (hidden field `entry:<kind>:<id>`), their
    ticked rights (`right:<kind>:<id>:<letter>`) and those to remove (`remove:<kind>:<id>`).
    Entries the form does not list stay as they are, so an entry added meanwhile in another
    tab keeps its rights."""

    form: Mapping[str, str]

    def apply(self, entries: Sequence[GrantEntry]) -> tuple[GrantEntry, ...]:
        """`entries` with the form's changes, parsed with `config.parse_grant` (`c`, `u` and
        `d` imply `r`); raises `ValueError` from it, such as for `c` on a page."""
        parts: list[str] = []
        for entry in entries:
            key = entry_key(entry.kind, entry.id)
            if f"entry:{key}" not in self.form:
                parts.append(str(entry))
            elif f"remove:{key}" not in self.form:
                letters = "".join(r for r in RIGHT_ORDER if f"right:{key}:{r}" in self.form)
                parts.append(f"{key}={letters}")
        return parse_grant(",".join(parts)) if parts else ()


async def check_entries_within(
    old: Sequence[GrantEntry],
    new: Sequence[GrantEntry],
    grantable: Resolve,
    granted: Resolve,
) -> list[str]:
    """Why `new` may not replace `old`, given what may be granted (`grantable`: the picker
    scope's rights on an item) and what `new` gives (`granted`: an item's rights under the
    new entries, within the env grant; `None` when they leave it out or hide it).

    - An entry gaining a right: its rights must lie within `grantable`.
    - A removed entry: its item falls back to its chapter's, book's or shelves' entry, so a
      removed carve-out (or a narrower entry) can open it up; the item's rights under `new`
      must lie within `grantable` too.

    Entries kept, narrowed or emptied into a carve-out widen nothing and are not checked.
    Each problem names the entry by `kind:id` only, never the item's name."""
    before = {(e.kind, e.id): e.rights for e in old}
    after = {(e.kind, e.id) for e in new}
    problems: list[str] = []
    for entry in new:
        if not entry.rights - before.get((entry.kind, entry.id), frozenset()):
            continue
        key = entry_key(entry.kind, entry.id)
        allowed = await grantable(entry.kind, entry.id)
        if allowed is None:
            problems.append(f"{key}: no such item, or outside what you may grant.")
        elif extra := entry.rights - allowed:
            problems.append(
                f"{key}: you may not allow {format_rights(extra)} there; "
                f"you may grant at most {format_rights(allowed)}."
            )
    for entry in old:
        if (entry.kind, entry.id) in after:
            continue
        rights = await granted(entry.kind, entry.id)
        if not rights:
            continue
        key = entry_key(entry.kind, entry.id)
        allowed = await grantable(entry.kind, entry.id)
        if allowed is None:
            problems.append(
                f"{key}: removing it would open the item to the entry holding it, outside "
                "what you may grant; keep it."
            )
        elif extra := rights - allowed:
            problems.append(
                f"{key}: removing it would allow {format_rights(extra)} there through the "
                f"entry holding it; you may grant at most {format_rights(allowed)}: keep it, "
                "or narrow that entry first."
            )
    return problems
