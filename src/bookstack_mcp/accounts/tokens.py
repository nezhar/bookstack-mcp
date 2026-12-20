"""Grant tokens: bearer tokens for the HTTP transport, each running its requests under one
grant from the accounts store.

A grant token is `bsmcp_gt_` and 43 characters of base64url: 32 random bytes from `secrets`.
The store keeps only its SHA-256 (`token_hash`) and finds a grant by that hash alone, in one
indexed query, so nothing compares a stored secret byte by byte: no timing tells an attacker
how much of a guess was right, and a guess has 256 bits to find.

`GrantTokenVerifier` sits in front of the Keycloak verifier. A token with the prefix goes to
the store and never to Keycloak's verifier (or its JWKS); any other token goes to that verifier
and never to the store. The store is read on every request, so revoking or rotating a grant,
its expiry, or disabling its owner ends the token at the next request. The result is a
`GrantAccessToken`, a subclass of FastMCP's `AccessToken` that only this verifier makes:
no claim of a Keycloak token can turn one into it.

Never log a grant token or its hash.
"""

from __future__ import annotations

import hashlib
import logging
import secrets
import time
from collections.abc import Callable
from typing import Protocol

from fastmcp.server.auth import AccessToken, TokenVerifier
from fastmcp.server.dependencies import get_access_token
from pydantic import ConfigDict

from bookstack_mcp.accounts.store import ActiveGrant

__all__ = [
    "GRANT_TOKEN_PREFIX",
    "LAST_USED_EVERY_S",
    "GrantAccessToken",
    "GrantTokenVerifier",
    "new_grant_token",
    "request_grant",
    "token_hash",
]

logger = logging.getLogger(__name__)

GRANT_TOKEN_PREFIX = "bsmcp_gt_"  # noqa: S105 - a prefix, not a secret
LAST_USED_EVERY_S = 60.0
"""How often a grant's `last_used_at` is written at most, so busy tokens do not write the
store on every request."""


def new_grant_token() -> str:
    """A new grant token: the prefix and 256 random bits, base64url."""
    return GRANT_TOKEN_PREFIX + secrets.token_urlsafe(32)


def token_hash(token: str) -> bytes:
    """What the store keeps of a token: its SHA-256."""
    return hashlib.sha256(token.encode()).digest()


class GrantAccessToken(AccessToken):
    """A request authenticated by a grant token. A subclass, not a claim: a Keycloak token
    cannot pass as one, and FastMCP's `get_access_token()` returns it unconverted."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    active: ActiveGrant


class _GrantSource(Protocol):
    async def active_grant(self, token_hash: bytes) -> ActiveGrant | None: ...

    async def touch_grant(self, grant_id: int) -> None: ...


class GrantTokenVerifier(TokenVerifier):
    """Grant tokens from `store`, every other token from `fallback` (the Keycloak verifier).

    Its scopes, the ones its metadata advertises and those its 401 asks for are `fallback`'s,
    so the challenge and the protected resource metadata stay as they were. A grant token's
    `AccessToken` carries `required_scopes`, which the SDK requires of every token, and the
    grant's expiry, which the SDK checks too.
    """

    def __init__(
        self,
        fallback: TokenVerifier,
        store: _GrantSource,
        *,
        required_scopes: list[str],
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        super().__init__(required_scopes=required_scopes)
        self._fallback = fallback
        self._store = store
        self._clock = clock
        self._touched: dict[int, float] = {}

    @property
    def scopes_supported(self) -> list[str]:
        return self._fallback.scopes_supported

    def get_challenge_scopes(self, required_scopes: list[str] | None = None) -> list[str]:
        return self._fallback.get_challenge_scopes(required_scopes)

    async def verify_token(self, token: str) -> AccessToken | None:
        if not token.startswith(GRANT_TOKEN_PREFIX):
            return await self._fallback.verify_token(token)
        digest = token_hash(token)
        try:
            active = await self._store.active_grant(digest)
        except Exception as exc:
            logger.warning(
                "grant token check failed: the accounts store could not be read",
                extra={"outcome": type(exc).__name__},
            )
            return None
        if active is None:
            logger.info("grant token refused: unknown, revoked or expired, or its owner disabled")
            return None
        await self._touch(active.grant_id)
        return GrantAccessToken(
            token=digest.hex(),
            client_id=f"grant:{active.grant_id}",
            scopes=list(self.required_scopes),
            expires_at=active.expires_at,
            claims={"sub": f"user:{active.owner_id}", "azp": f"grant:{active.grant_id}"},
            active=active,
        )

    async def _touch(self, grant_id: int) -> None:
        """Write the grant's `last_used_at`, at most once every `LAST_USED_EVERY_S` per grant.
        A failed write is logged and does not refuse the token."""
        now = self._clock()
        last = self._touched.get(grant_id)
        if last is not None and now - last < LAST_USED_EVERY_S:
            return
        self._touched[grant_id] = now  # before the write, so concurrent requests skip it
        try:
            await self._store.touch_grant(grant_id)
        except Exception as exc:
            logger.warning(
                "the grant's last use could not be written",
                extra={"grant_id": grant_id, "outcome": type(exc).__name__},
            )


def request_grant() -> ActiveGrant | None:
    """The `ActiveGrant` of the current request, `None` without one (stdio, Keycloak).

    `None` means the env grant applies, so nothing here swallows an error: if the request's
    token cannot be read, the call fails rather than run without the grant's limits.
    FastMCP's `get_access_token()` itself answers `None` outside an HTTP request (stdio)."""
    token = get_access_token()
    return token.active if isinstance(token, GrantAccessToken) else None
