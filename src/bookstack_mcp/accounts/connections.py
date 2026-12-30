"""Connections: MCP clients a user signed in to with OAuth, each bound to one of their grants.

The store side of the built-in authorization server (`bookstack_mcp.oauth`): registered
clients, authorization codes, and each connection's access and refresh tokens. Only SHA-256
hashes of codes and tokens are kept. A connection holds no rights of its own: every request
reads its grant, so editing or revoking the grant, or disabling its owner, takes effect at once.

- A code is good for one exchange, within `CODE_S`; presenting it again ends the connection it
  made.
- An access token lasts `ACCESS_S`. A refresh token lasts `REFRESH_S` and is replaced at each
  use. Presenting a replaced one again ends the connection, as one of the two holders stole it,
  except within `REUSE_GRACE_S`: a client whose answer was lost, or two processes of one client
  refreshing at once, get new tokens instead.

Never log a code, a token or a hash.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Literal

from bookstack_mcp.accounts.store import ActiveGrant, LimitReached, Store, StoreError

__all__ = [
    "ACCESS_S",
    "ACCESS_TOKEN_PREFIX",
    "CODE_S",
    "MAX_UNUSED_CLIENTS",
    "REFRESH_S",
    "REUSE_GRACE_S",
    "UNUSED_CLIENT_S",
    "Connection",
    "Connections",
    "InvalidGrant",
    "OAuthClient",
    "TokenPair",
    "secret_hash",
]

ACCESS_TOKEN_PREFIX = "bsmcp_at_"  # noqa: S105 - a prefix, not a secret
_REFRESH_PREFIX = "bsmcp_rt_"
_CODE_PREFIX = "bsmcp_ac_"

CODE_S = 60
"""How long an authorization code may be exchanged."""
ACCESS_S = 3600
"""How long an access token lasts; the client refreshes it by itself."""
REFRESH_S = 30 * 86400
"""How long a connection survives without being used: each refresh starts it anew."""
REUSE_GRACE_S = 30
"""How long after its replacement a refresh token still gets new ones."""
UNUSED_CLIENT_S = 86400
"""How long a registered client that nobody ever approved is kept."""
ENDED_KEEP_S = 90 * 86400
"""How long an ended connection, and with it its client's registration, is kept."""
MAX_UNUSED_CLIENTS = 1000
"""The most registered clients that nobody approved: registration needs no sign-in."""


class InvalidGrant(StoreError):
    """The code or refresh token is unknown, expired, used, or not this client's; or its
    grant is revoked or its owner disabled (OAuth's `invalid_grant`)."""

    def __init__(self) -> None:
        super().__init__("the code or refresh token is not valid")


@dataclass(frozen=True)
class OAuthClient:
    id: str
    name: str
    """As the client named itself: untrusted."""
    redirect_uris: tuple[str, ...]


@dataclass(frozen=True)
class Connection:
    id: int
    grant_id: int
    client_name: str
    created_at: int
    last_used_at: int | None


@dataclass(frozen=True)
class TokenPair:
    grant_id: int
    connection_id: int
    access: str = field(repr=False)
    refresh: str = field(repr=False)


def secret_hash(value: str) -> bytes:
    """What the store keeps of a code or token: its SHA-256."""
    return hashlib.sha256(value.encode()).digest()


def _challenge(verifier: str) -> str:
    """PKCE's S256 transformation of a verifier (RFC 7636)."""
    digest = hashlib.sha256(verifier.encode()).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode()


_LIVE = (
    " FROM connections c JOIN grants g ON g.id = c.grant_id JOIN users u ON u.id = g.owner_id"
    " WHERE c.ended_at IS NULL AND g.revoked_at IS NULL AND u.disabled = 0"
)
"""A connection that works: not ended, its grant not revoked, its owner enabled."""


class Connections:
    """The connections in `store`, on its connection and worker thread."""

    def __init__(self, store: Store) -> None:
        self._store = store

    # clients

    async def register_client(self, name: str, redirect_uris: Sequence[str]) -> OAuthClient:
        """Keep a new client. Raises `LimitReached` past `MAX_UNUSED_CLIENTS` clients nobody
        approved; the ones older than `UNUSED_CLIENT_S` are removed first."""
        client = OAuthClient(secrets.token_urlsafe(16), name, tuple(redirect_uris))

        def work(conn: sqlite3.Connection) -> OAuthClient:
            now = self._store.now()
            with self._store.transaction(conn, "register client"):
                self._prune_clients(conn, now)
                unused = conn.execute(
                    "SELECT COUNT(*) FROM oauth_clients WHERE id NOT IN"
                    " (SELECT client_id FROM connections)"
                ).fetchone()[0]
                if unused >= MAX_UNUSED_CLIENTS:
                    raise LimitReached(f"at most {MAX_UNUSED_CLIENTS} clients nobody approved")
                conn.execute(
                    "INSERT INTO oauth_clients (id, name, redirect_uris, created_at)"
                    " VALUES (?, ?, ?, ?)",
                    (client.id, client.name, json.dumps(client.redirect_uris), now),
                )
            return client

        return await self._store.run(work)

    @staticmethod
    def _prune_clients(conn: sqlite3.Connection, now: int) -> None:
        conn.execute("DELETE FROM oauth_codes WHERE expires_at <= ?", (now - UNUSED_CLIENT_S,))
        conn.execute(
            "DELETE FROM oauth_clients WHERE created_at < ?"
            " AND id NOT IN (SELECT client_id FROM connections)"
            " AND id NOT IN (SELECT client_id FROM oauth_codes)",
            (now - UNUSED_CLIENT_S,),
        )

    async def client(self, client_id: str) -> OAuthClient | None:
        def work(conn: sqlite3.Connection) -> OAuthClient | None:
            row = conn.execute("SELECT * FROM oauth_clients WHERE id = ?", (client_id,)).fetchone()
            if row is None:
                return None
            return OAuthClient(row["id"], row["name"], tuple(json.loads(row["redirect_uris"])))

        return await self._store.run(work)

    # codes and tokens

    async def new_code(
        self, *, client_id: str, grant_id: int, owner_id: int, redirect_uri: str, challenge: str
    ) -> str:
        """An authorization code for the owner's open grant. Raises `InvalidGrant` when the
        grant is not theirs or was revoked meanwhile."""
        code = _CODE_PREFIX + secrets.token_urlsafe(32)

        def work(conn: sqlite3.Connection) -> str:
            with self._store.transaction(conn, "new code"):
                found = conn.execute(
                    "SELECT 1 FROM grants g JOIN users u ON u.id = g.owner_id WHERE g.id = ?"
                    " AND g.owner_id = ? AND g.revoked_at IS NULL AND u.disabled = 0",
                    (grant_id, owner_id),
                ).fetchone()
                if found is None:
                    raise InvalidGrant
                conn.execute(
                    "INSERT INTO oauth_codes"
                    " (hash, client_id, grant_id, redirect_uri, challenge, expires_at)"
                    " VALUES (?, ?, ?, ?, ?, ?)",
                    (
                        secret_hash(code),
                        client_id,
                        grant_id,
                        redirect_uri,
                        challenge,
                        self._store.now() + CODE_S,
                    ),
                )
            return code

        return await self._store.run(work)

    async def exchange_code(
        self, code: str, *, client_id: str, redirect_uri: str, verifier: str
    ) -> TokenPair:
        """A new connection and its first tokens for a code. The code is used up by the first
        try, a failed one too. Raises `InvalidGrant`."""

        def work(conn: sqlite3.Connection) -> TokenPair | None:
            now = self._store.now()
            digest = secret_hash(code)
            # `None` rather than a raise inside: what a refusal writes must be committed.
            with self._store.transaction(conn, "exchange code"):
                row = conn.execute(
                    "SELECT o.*, g.owner_id, g.revoked_at, u.disabled, k.name FROM oauth_codes o"
                    " JOIN grants g ON g.id = o.grant_id JOIN users u ON u.id = g.owner_id"
                    " JOIN oauth_clients k ON k.id = o.client_id WHERE o.hash = ?",
                    (digest,),
                ).fetchone()
                if row is None:
                    return None
                if row["used"]:
                    if row["connection_id"] is not None:
                        self._end(conn, now, row["connection_id"], "client_token_reused", None)
                    return None
                conn.execute("UPDATE oauth_codes SET used = 1 WHERE hash = ?", (digest,))
                if (
                    row["expires_at"] <= now
                    or row["client_id"] != client_id
                    or row["redirect_uri"] != redirect_uri
                    or not hmac.compare_digest(row["challenge"], _challenge(verifier))
                    or row["revoked_at"] is not None
                    or row["disabled"]
                ):
                    return None
                connection_id = conn.execute(
                    "INSERT INTO connections (grant_id, client_id, client_name, created_at)"
                    " VALUES (?, ?, ?, ?)",
                    (row["grant_id"], client_id, row["name"], now),
                ).lastrowid
                assert connection_id is not None  # noqa: S101 - an INSERT sets it
                conn.execute(
                    "UPDATE oauth_codes SET connection_id = ? WHERE hash = ?",
                    (connection_id, digest),
                )
                self._store.audit_in(
                    conn,
                    now,
                    row["owner_id"],
                    "client_connected",
                    f"grant:{row['grant_id']}",
                    f"connection:{connection_id}",
                )
                return self._issue(conn, now, row["grant_id"], connection_id)

        pair = await self._store.run(work)
        if pair is None:
            raise InvalidGrant
        return pair

    async def refresh(self, token: str, *, client_id: str) -> TokenPair:
        """New tokens for a refresh token, which is replaced. Raises `InvalidGrant`; a token
        replaced longer than `REUSE_GRACE_S` ago also ends its connection."""

        def work(conn: sqlite3.Connection) -> TokenPair | None:
            now = self._store.now()
            digest = secret_hash(token)
            with self._store.transaction(conn, "refresh"):
                row = conn.execute(
                    "SELECT t.connection_id, t.used_at, c.grant_id FROM oauth_tokens t"
                    " JOIN connections c ON c.id = t.connection_id"
                    " WHERE t.hash = ? AND t.kind = 'refresh' AND t.expires_at > ?"
                    " AND c.client_id = ?",
                    (digest, now, client_id),
                ).fetchone()
                if row is None or not self._live(conn, row["connection_id"]):
                    return None
                if row["used_at"] is not None and now - row["used_at"] > REUSE_GRACE_S:
                    self._end(conn, now, row["connection_id"], "client_token_reused", None)
                    return None
                conn.execute(
                    "UPDATE oauth_tokens SET used_at = COALESCE(used_at, ?) WHERE hash = ?",
                    (now, digest),
                )
                return self._issue(conn, now, row["grant_id"], row["connection_id"])

        pair = await self._store.run(work)
        if pair is None:
            raise InvalidGrant
        return pair

    @staticmethod
    def _live(conn: sqlite3.Connection, connection_id: int) -> bool:
        row = conn.execute(f"SELECT 1{_LIVE} AND c.id = ?", (connection_id,))
        return row.fetchone() is not None

    @staticmethod
    def _issue(conn: sqlite3.Connection, now: int, grant_id: int, connection_id: int) -> TokenPair:
        access = ACCESS_TOKEN_PREFIX + secrets.token_urlsafe(32)
        refresh = _REFRESH_PREFIX + secrets.token_urlsafe(32)
        conn.execute(
            "DELETE FROM oauth_tokens WHERE connection_id = ? AND expires_at <= ?",
            (connection_id, now),
        )
        conn.executemany(
            "INSERT INTO oauth_tokens (hash, connection_id, kind, expires_at) VALUES (?, ?, ?, ?)",
            [
                (secret_hash(access), connection_id, "access", now + ACCESS_S),
                (secret_hash(refresh), connection_id, "refresh", now + REFRESH_S),
            ],
        )
        return TokenPair(grant_id, connection_id, access, refresh)

    async def active(self, token_hash: bytes) -> ActiveGrant | None:
        """The grant an access token runs under now, as `Store.active_grant` gives it for a
        grant token."""

        def work(conn: sqlite3.Connection) -> ActiveGrant | None:
            row = conn.execute(
                "SELECT t.connection_id, t.expires_at, c.grant_id FROM oauth_tokens t"
                " JOIN connections c ON c.id = t.connection_id"
                " WHERE t.hash = ? AND t.kind = 'access' AND t.expires_at > ?",
                (token_hash, self._store.now()),
            ).fetchone()
            if row is None or not self._live(conn, row["connection_id"]):
                return None
            return self._store.grant_rights(
                conn,
                row["grant_id"],
                expires_at=row["expires_at"],
                connection_id=row["connection_id"],
            )

        return await self._store.run(work)

    # ending connections

    def _end(
        self,
        conn: sqlite3.Connection,
        now: int,
        connection_id: int,
        action: Literal["client_disconnected", "client_token_reused"],
        by: int | None,
    ) -> bool:
        """End a connection and drop its tokens, audited; false when it had ended already."""
        ended = conn.execute(
            "UPDATE connections SET ended_at = ? WHERE id = ? AND ended_at IS NULL",
            (now, connection_id),
        ).rowcount
        conn.execute("DELETE FROM oauth_tokens WHERE connection_id = ?", (connection_id,))
        if ended:
            grant_id = conn.execute(
                "SELECT grant_id FROM connections WHERE id = ?", (connection_id,)
            ).fetchone()[0]
            self._store.audit_in(
                conn, now, by, action, f"grant:{grant_id}", f"connection:{connection_id}"
            )
        return bool(ended)

    async def disconnect(self, connection_id: int, *, grant_id: int, by: int) -> bool:
        """End a connection of that grant; false when there is none or it had ended."""

        def work(conn: sqlite3.Connection) -> bool:
            with self._store.transaction(conn, "disconnect"):
                found = conn.execute(
                    "SELECT 1 FROM connections WHERE id = ? AND grant_id = ?",
                    (connection_id, grant_id),
                ).fetchone()
                if found is None:
                    return False
                return self._end(conn, self._store.now(), connection_id, "client_disconnected", by)

        return await self._store.run(work)

    async def revoke(self, token: str, *, client_id: str) -> None:
        """A client gives up its access or refresh token (RFC 7009): its connection ends. An
        unknown token, or another client's, changes nothing."""

        def work(conn: sqlite3.Connection) -> None:
            with self._store.transaction(conn, "revoke token"):
                row = conn.execute(
                    "SELECT c.id, g.owner_id FROM oauth_tokens t"
                    " JOIN connections c ON c.id = t.connection_id"
                    " JOIN grants g ON g.id = c.grant_id WHERE t.hash = ? AND c.client_id = ?",
                    (secret_hash(token), client_id),
                ).fetchone()
                if row is not None:
                    now = self._store.now()
                    self._end(conn, now, row["id"], "client_disconnected", row["owner_id"])

        await self._store.run(work)

    # reading

    async def of_grant(self, grant_id: int) -> list[Connection]:
        """The grant's working connections (one that can still refresh), newest first."""

        def work(conn: sqlite3.Connection) -> list[Connection]:
            rows = conn.execute(
                f"SELECT c.id, c.grant_id, c.client_name, c.created_at, c.last_used_at{_LIVE}"  # noqa: S608
                " AND c.grant_id = ? AND EXISTS (SELECT 1 FROM oauth_tokens t"
                " WHERE t.connection_id = c.id AND t.kind = 'refresh' AND t.expires_at > ?)"
                " ORDER BY c.id DESC",
                (grant_id, self._store.now()),
            )
            return [Connection(**dict(row)) for row in rows]

        return await self._store.run(work)

    async def counts(self) -> dict[int, int]:
        """The number of working connections per grant id; grants without one are left out."""

        def work(conn: sqlite3.Connection) -> dict[int, int]:
            rows = conn.execute(
                f"SELECT c.grant_id, COUNT(*){_LIVE}"  # noqa: S608
                " AND EXISTS (SELECT 1 FROM oauth_tokens t WHERE t.connection_id = c.id"
                " AND t.kind = 'refresh' AND t.expires_at > ?) GROUP BY c.grant_id",
                (self._store.now(),),
            )
            return {row[0]: row[1] for row in rows}

        return await self._store.run(work)

    async def prune(self) -> None:
        """Drop expired tokens, connections that can no longer refresh or ended long ago, and
        clients nobody approved."""

        def work(conn: sqlite3.Connection) -> None:
            now = self._store.now()
            with self._store.transaction(conn, "prune connections"):
                conn.execute("DELETE FROM oauth_tokens WHERE expires_at <= ?", (now,))
                conn.execute(
                    "UPDATE connections SET ended_at = ? WHERE ended_at IS NULL"
                    " AND id NOT IN (SELECT connection_id FROM oauth_tokens)",
                    (now,),
                )
                conn.execute("DELETE FROM oauth_codes WHERE expires_at <= ?", (now - CODE_S,))
                old = "SELECT id FROM connections WHERE ended_at < ?"
                keep = (now - ENDED_KEEP_S,)
                conn.execute(
                    f"DELETE FROM oauth_codes WHERE connection_id IN ({old})",  # noqa: S608
                    keep,
                )
                conn.execute("DELETE FROM connections WHERE ended_at < ?", keep)
                self._prune_clients(conn, now)

        await self._store.run(work)
