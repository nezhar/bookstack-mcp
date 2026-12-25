"""Grant tokens: bearer tokens for the HTTP transport, each running its requests under one
grant from the accounts store.

A grant token is `bsmcp_gt_` and 43 characters of base64url: 32 random bytes from `secrets`.
The store keeps only its SHA-256 (`token_hash`) and finds a grant by that hash alone, in one
indexed query, so nothing compares a stored secret byte by byte: no timing tells an attacker
how much of a guess was right, and a guess has 256 bits to find.

The access tokens of the built-in OAuth server (`bsmcp_at_`, `accounts.connections`) have the
same shape, checks and result, but come from a connection; only a server without Keycloak
takes them.

`GrantTokenVerifier` sits in front of the Keycloak verifier, if there is one. A token with the
prefix goes to the store and never to Keycloak's verifier (or its JWKS); any other token goes to
that verifier and never to the store. The store is read on every request, so revoking or
rotating a grant, its expiry, or disabling its owner ends the token at the next request. The
result is a `GrantAccessToken`, a subclass of FastMCP's `AccessToken` that only this verifier makes:
no claim of a Keycloak token can turn one into it.

Never log a grant token or its hash.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import secrets
import time
from collections.abc import Callable
from typing import Protocol

from fastmcp.server.auth import AccessToken, TokenVerifier
from fastmcp.server.dependencies import get_access_token
from pydantic import ConfigDict

from bookstack_mcp.accounts.connections import ACCESS_TOKEN_PREFIX
from bookstack_mcp.accounts.store import ActiveGrant

__all__ = [
    "GRANT_TOKEN_PREFIX",
    "LAST_USED_EVERY_S",
    "REFUSAL_LOG_EVERY_S",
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
REFUSAL_LOG_EVERY_S = 60.0
"""How often a refused well-formed grant token is logged at most; the line counts the
refusals since the last one, so callers without a token cannot flood the log."""
_SECRET_SHAPE = re.compile(r"[A-Za-z0-9_-]{43}")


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

    async def touch_grant(self, grant_id: int, connection_id: int | None = None) -> None: ...


class _AccessSource(Protocol):
    async def active(self, token_hash: bytes) -> ActiveGrant | None: ...


class GrantTokenVerifier(TokenVerifier):
    """Grant tokens from `store`, every other token from `fallback` (the Keycloak verifier).
    With `fallback=None` (the built-in OAuth server), access tokens from `connections`, and
    anything else is refused.

    Its scopes, the ones its metadata advertises and those its 401 asks for are `fallback`'s,
    if any, so the challenge and the protected resource metadata stay as they were. A grant token's
    `AccessToken` carries `required_scopes`, which the SDK requires of every token, and the
    grant's expiry, which the SDK checks too.
    """

    def __init__(
        self,
        fallback: TokenVerifier | None,
        store: _GrantSource,
        *,
        required_scopes: list[str],
        connections: _AccessSource | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        super().__init__(required_scopes=required_scopes)
        self._fallback = fallback
        self._store = store
        self._connections = connections
        self._clock = clock
        self._touched: dict[tuple[int, int | None], float] = {}
        self._touches: set[asyncio.Task[None]] = set()
        self._refused = 0
        self._refusal_logged_at: float | None = None

    @property
    def scopes_supported(self) -> list[str]:
        return (
            super().scopes_supported if self._fallback is None else self._fallback.scopes_supported
        )

    def get_challenge_scopes(self, required_scopes: list[str] | None = None) -> list[str]:
        if self._fallback is None:
            return super().get_challenge_scopes(required_scopes)
        return self._fallback.get_challenge_scopes(required_scopes)

    async def verify_token(self, token: str) -> AccessToken | None:
        if token.startswith(GRANT_TOKEN_PREFIX):
            prefix, lookup = GRANT_TOKEN_PREFIX, self._store.active_grant
        elif self._connections is not None and token.startswith(ACCESS_TOKEN_PREFIX):
            prefix, lookup = ACCESS_TOKEN_PREFIX, self._connections.active
        else:
            return None if self._fallback is None else await self._fallback.verify_token(token)
        if _SECRET_SHAPE.fullmatch(token.removeprefix(prefix)) is None:
            logger.debug("grant token refused: malformed")
            return None
        digest = token_hash(token)
        try:
            active = await lookup(digest)
        except Exception as exc:
            logger.warning(
                "grant token check failed: the accounts store could not be read",
                extra={"outcome": type(exc).__name__},
            )
            return None
        if active is None:
            self._log_refusal()
            return None
        self._touch(active.grant_id, active.connection_id)
        caller = f"grant:{active.grant_id}"
        if active.connection_id is not None:
            caller += f"/connection:{active.connection_id}"
        return GrantAccessToken(
            token=digest.hex(),
            client_id=caller,
            scopes=list(self.required_scopes),
            expires_at=active.expires_at,
            claims={"sub": f"user:{active.owner_id}", "azp": caller},
            active=active,
        )

    def _log_refusal(self) -> None:
        """Log a refused well-formed token at most once every `REFUSAL_LOG_EVERY_S`, with the
        number of refusals since the last line."""
        self._refused += 1
        now = self._clock()
        last = self._refusal_logged_at
        if last is not None and now - last < REFUSAL_LOG_EVERY_S:
            return
        logger.info(
            "grant token refused: unknown, revoked or expired, or its owner disabled",
            extra={"count": self._refused},
        )
        self._refused = 0
        self._refusal_logged_at = now

    def _touch(self, grant_id: int, connection_id: int | None) -> None:
        """Write the grant's `last_used_at` in the background, at most once every
        `LAST_USED_EVERY_S` per grant: accepting the token never waits for the write, and a
        failed write is logged and refuses nothing."""
        now = self._clock()
        key = (grant_id, connection_id)
        last = self._touched.get(key)
        if last is not None and now - last < LAST_USED_EVERY_S:
            return
        self._touched[key] = now
        task = asyncio.create_task(self._write_last_use(grant_id, connection_id))
        self._touches.add(task)  # held until done, so the task is not collected
        task.add_done_callback(self._touches.discard)

    async def _write_last_use(self, grant_id: int, connection_id: int | None) -> None:
        try:
            await self._store.touch_grant(grant_id, connection_id)
        except Exception as exc:
            logger.warning(
                "the grant's last use could not be written",
                extra={"grant_id": grant_id, "outcome": type(exc).__name__},
            )

    async def drain(self) -> None:
        """Wait for the `last_used_at` writes still running (tests; before closing the
        store)."""
        while self._touches:
            await asyncio.gather(*self._touches)


def request_grant() -> ActiveGrant | None:
    """The `ActiveGrant` of the current request, `None` without one (stdio, Keycloak).

    `None` means the env grant applies, so nothing here swallows an error: if the request's
    token cannot be read, the call fails rather than run without the grant's limits.
    FastMCP's `get_access_token()` itself answers `None` outside an HTTP request (stdio)."""
    token = get_access_token()
    return token.active if isinstance(token, GrantAccessToken) else None
