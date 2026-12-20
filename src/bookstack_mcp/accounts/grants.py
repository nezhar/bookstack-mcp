"""What a grant gives: the layers a request with a grant token resolves over."""

from __future__ import annotations

from bookstack_mcp.accounts.store import ActiveGrant
from bookstack_mcp.scope import GrantLayer

__all__ = ["layers_for"]


def layers_for(active: ActiveGrant) -> list[GrantLayer]:
    """The grant's entries, then its owner's allowance (a user's; admins have none), for
    `Scope.narrowed`, which puts them in front of the env layer."""
    layers = [GrantLayer(active.entries, source="grant", label=f"grant {active.grant_id}")]
    if active.allowance is not None:
        layers.append(GrantLayer(active.allowance, source="allowance"))
    return layers
