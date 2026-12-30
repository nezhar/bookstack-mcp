"""`layers_for` (the layers a grant token's request resolves over, in front of the env one)
and the grant editing rules: names, the entries form and the issue-time rights check."""

from __future__ import annotations

import pytest

from bookstack_mcp.accounts.grants import (
    NAME_MAX,
    EntryEdit,
    check_entries_within,
    check_grant_name,
    layers_for,
)
from bookstack_mcp.accounts.store import ActiveGrant
from bookstack_mcp.config import GrantKind, Rights, parse_grant


def active(*, allowance: str | None) -> ActiveGrant:
    return ActiveGrant(
        grant_id=7,
        owner_id=3,
        role="user" if allowance is not None else "admin",
        entries=tuple(parse_grant("book:1=r")),
        allowance=None if allowance is None else tuple(parse_grant(allowance)) if allowance else (),
        expires_at=1,
    )


def test_a_users_grant_is_bounded_by_the_allowance() -> None:
    grant, allowance = layers_for(active(allowance="shelf:2=rcu"))
    assert (grant.source, grant.label, [str(e) for e in grant.entries or ()]) == (
        "grant",
        "grant 7",
        ["book:1=r"],
    )
    assert allowance.source == "allowance"
    assert [str(e) for e in allowance.entries or ()] == ["shelf:2=rcu"]


def test_an_empty_allowance_is_a_layer_that_gives_nothing() -> None:
    layers = layers_for(active(allowance=""))
    assert [layer.source for layer in layers] == ["grant", "allowance"]
    assert layers[1].entries == ()


def test_an_admins_grant_has_no_allowance_layer() -> None:
    assert [layer.source for layer in layers_for(active(allowance=None))] == ["grant"]


@pytest.mark.parametrize(
    ("name", "kept"),
    [("laptop", "laptop"), ("  laptop ", "laptop"), ("x" * NAME_MAX, "x" * NAME_MAX)],
)
def test_grant_names_are_trimmed(name: str, kept: str) -> None:
    assert check_grant_name(name) == kept


@pytest.mark.parametrize(
    "name", ["", "   ", "x" * (NAME_MAX + 1), "tab\there", "new\nline", "bidi\u202eover", "\u2028"]
)
def test_bad_grant_names_are_refused_without_quoting_them(name: str) -> None:
    with pytest.raises(ValueError) as refused:
        check_grant_name(name)
    assert name.strip() == "" or name not in str(refused.value)


async def nothing(kind: GrantKind, item_id: int) -> Rights | None:
    return None


def edit(**fields: str) -> EntryEdit:
    return EntryEdit({key.replace("_", ":"): value for key, value in fields.items()})


def test_an_entry_edit_sets_rights_with_r_implied() -> None:
    old = parse_grant("book:1=r,page:2=r")
    new = edit(entry_book_1="1", right_book_1_u="1", entry_page_2="1").apply(old)
    assert [str(e) for e in new] == ["book:1=ru", "page:2="]


def test_an_entry_edit_removes_and_keeps_entries_it_does_not_list() -> None:
    old = parse_grant("book:1=r,page:2=r")
    assert [str(e) for e in edit(entry_book_1="1", remove_book_1="1").apply(old)] == ["page:2=r"]
    assert edit(entry_book_1="1", remove_book_1="1").apply(parse_grant("book:1=r")) == ()


def test_an_entry_edit_ignores_entries_not_in_the_grant() -> None:
    new = edit(entry_book_9="1", right_book_9_r="1").apply(parse_grant("book:1=r"))
    assert [str(e) for e in new] == ["book:1=r"]


def test_an_entry_edit_refuses_create_on_a_page() -> None:
    with pytest.raises(ValueError, match="c is not allowed on a page"):
        edit(entry_page_2="1", right_page_2_c="1").apply(parse_grant("page:2=r"))


async def test_only_entries_gaining_rights_are_checked() -> None:
    asked: list[tuple[str, int]] = []

    async def resolve(kind: GrantKind, item_id: int) -> Rights | None:
        asked.append((kind, item_id))
        known: dict[int, Rights | None] = {1: frozenset({"r", "u"}), 2: None}
        return known.get(item_id)

    old = parse_grant("book:1=r,book:2=ru,book:3=r")
    new = parse_grant("book:1=ru,book:2=,book:3=r")
    assert await check_entries_within(old, new, resolve, nothing) == []
    assert asked == [("book", 1)]


async def test_rights_beyond_or_items_outside_are_named_by_kind_and_id() -> None:
    async def resolve(kind: GrantKind, item_id: int) -> Rights | None:
        return frozenset({"r"}) if item_id == 1 else None

    problems = await check_entries_within(
        parse_grant("book:1=r,page:2="), parse_grant("book:1=rud,page:2=r"), resolve, nothing
    )
    assert problems == [
        "book:1: you may not allow ud there; you may grant at most r.",
        "page:2: no such item, or outside what you may grant.",
    ]


async def test_removed_entries_are_checked_on_what_the_grant_then_gives() -> None:
    picker: dict[int, Rights] = {42: frozenset({"r"}), 43: frozenset({"r", "c", "u"})}
    after: dict[int, Rights] = {42: frozenset({"r", "c", "u"}), 43: frozenset({"r", "c", "u"})}

    async def grantable(kind: GrantKind, item_id: int) -> Rights | None:
        return picker.get(item_id)

    async def granted(kind: GrantKind, item_id: int) -> Rights | None:
        return after.get(item_id)

    old = parse_grant("book:1=rcu,page:42=,page:43=,page:44=")
    problems = await check_entries_within(old, parse_grant("book:1=rcu"), grantable, granted)
    assert problems == [
        "page:42: removing it would allow cu there through the entry holding it; you may grant "
        "at most r: keep it, or narrow that entry first.",
    ]
    del picker[42]
    problems = await check_entries_within(
        old, parse_grant("book:1=rcu,page:43=,page:44="), grantable, granted
    )
    assert problems == [
        "page:42: removing it would open the item to the entry holding it, outside what you "
        "may grant; keep it."
    ]
