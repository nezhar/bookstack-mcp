"""`layers_for`: the layers a grant token's request resolves over, in front of the env one."""

from __future__ import annotations

from bookstack_mcp.accounts.grants import layers_for
from bookstack_mcp.accounts.store import ActiveGrant
from bookstack_mcp.config import parse_grant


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
