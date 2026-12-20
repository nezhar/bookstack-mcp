"""The accounts store: one SQLite connection on one worker thread, async methods on top.

Never log or put into an error a password hash, a token hash or a session id."""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import stat
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal, Self

from bookstack_mcp.accounts.migrations import migrate
from bookstack_mcp.config import GrantEntry, parse_grant

__all__ = [
    "AUDIT_ACTIONS",
    "AUDIT_KEEP_S",
    "ActiveGrant",
    "AuditRow",
    "Grant",
    "Role",
    "Session",
    "Store",
    "StoreError",
    "User",
]

Role = Literal["admin", "user"]
GrantState = Literal["draft", "issued", "expired", "revoked"]

AUDIT_ACTIONS = frozenset(
    {
        "login",
        "login_failed",
        "logout",
        "password_changed",
        "user_created",
        "user_disabled",
        "user_enabled",
        "role_changed",
        "password_reset",
        "allowance_set",
        "grant_created",
        "grant_updated",
        "grant_issued",
        "grant_rotated",
        "grant_revoked",
    }
)
AUDIT_KEEP_S = 365 * 86400
_LABEL_MAX = 200


class StoreError(Exception):
    """The store cannot be opened, or a change was refused. Messages hold no secrets."""


@dataclass(frozen=True)
class User:
    id: int
    username: str
    password_hash: str = field(repr=False)
    role: Role
    disabled: bool
    must_change_password: bool
    created_at: int


@dataclass(frozen=True)
class Grant:
    id: int
    owner_id: int
    name: str
    entries: tuple[GrantEntry, ...]
    labels: dict[str, str]
    created_at: int
    updated_at: int
    issued_at: int | None
    expires_at: int | None
    revoked_at: int | None
    revoked_by: int | None
    last_used_at: int | None

    def state(self, now: int) -> GrantState:
        if self.revoked_at is not None:
            return "revoked"
        if self.issued_at is None:
            return "draft"
        if self.expires_at is not None and self.expires_at <= now:
            return "expired"
        return "issued"


@dataclass(frozen=True)
class ActiveGrant:
    grant_id: int
    owner_id: int
    role: Role
    entries: tuple[GrantEntry, ...]
    allowance: tuple[GrantEntry, ...] | None
    expires_at: int


@dataclass(frozen=True)
class Session:
    user_id: int
    csrf: str
    expires_at: int


@dataclass(frozen=True)
class AuditRow:
    id: int
    at: int
    actor_id: int | None
    actor_name: str | None
    action: str
    target: str
    detail: str


def _entries(text: str) -> tuple[GrantEntry, ...]:
    return parse_grant(text) if text else ()


def _join(entries: Sequence[GrantEntry]) -> str:
    return ",".join(str(entry) for entry in entries)


def _labels(labels: Mapping[str, str]) -> str:
    return json.dumps({k: v[:_LABEL_MAX] for k, v in labels.items()}, sort_keys=True)


def _user(row: sqlite3.Row) -> User:
    return User(
        id=row["id"],
        username=row["username"],
        password_hash=row["password_hash"],
        role=row["role"],
        disabled=bool(row["disabled"]),
        must_change_password=bool(row["must_change_password"]),
        created_at=row["created_at"],
    )


def _grant(row: sqlite3.Row) -> Grant:
    return Grant(
        id=row["id"],
        owner_id=row["owner_id"],
        name=row["name"],
        entries=_entries(row["entries"]),
        labels=json.loads(row["labels"]),
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        issued_at=row["issued_at"],
        expires_at=row["expires_at"],
        revoked_at=row["revoked_at"],
        revoked_by=row["revoked_by"],
        last_used_at=row["last_used_at"],
    )


def _create_file(path: Path) -> None:
    with suppress(FileExistsError):
        os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))


def _connect(path: Path) -> sqlite3.Connection:
    if not path.parent.is_dir():
        raise StoreError("the store's directory does not exist; create it before starting")
    if not path.exists():
        _create_file(path)
    if stat.S_IMODE(path.stat().st_mode) & 0o077:
        raise StoreError("the store file must be readable by its owner only (chmod 0600)")
    conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA synchronous=NORMAL")
        migrate(conn)
    except ValueError as error:
        conn.close()
        raise StoreError(f"the store is {error}: a newer version wrote it") from None
    except BaseException:
        conn.close()
        raise
    return conn


class Store:
    """Accounts, allowances, grants, sessions and the audit log."""

    def __init__(
        self,
        conn: sqlite3.Connection,
        executor: ThreadPoolExecutor,
        clock: Callable[[], int],
    ) -> None:
        self._conn = conn
        self._executor = executor
        self._clock = clock
        self.schema_version: int = conn.execute("PRAGMA user_version").fetchone()[0]

    @classmethod
    async def open(cls, path: Path, *, clock: Callable[[], int] | None = None) -> Self:
        executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="bsmcp-store")
        loop = asyncio.get_running_loop()
        try:
            conn = await loop.run_in_executor(executor, _connect, path)
            return await loop.run_in_executor(
                executor, lambda: cls(conn, executor, clock or (lambda: int(time.time())))
            )
        except BaseException:
            executor.shutdown(wait=True)
            raise

    def now(self) -> int:
        return self._clock()

    async def close(self) -> None:
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(self._executor, self._conn.close)
        self._executor.shutdown(wait=True)

    async def _run[T](self, fn: Callable[[sqlite3.Connection], T]) -> T:
        return await asyncio.get_running_loop().run_in_executor(
            self._executor, lambda: fn(self._conn)
        )

    @contextmanager
    def _tx(self, conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield conn
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        conn.execute("COMMIT")

    # users

    async def create_user(
        self, username: str, password_hash: str, *, role: Role, must_change_password: bool
    ) -> User:
        def work(conn: sqlite3.Connection) -> User:
            try:
                with self._tx(conn):
                    cursor = conn.execute(
                        "INSERT INTO users (username, password_hash, role, must_change_password,"
                        " created_at) VALUES (?, ?, ?, ?, ?)",
                        (username, password_hash, role, int(must_change_password), self.now()),
                    )
                    row = conn.execute("SELECT * FROM users WHERE id = ?", (cursor.lastrowid,))
                    return _user(row.fetchone())
            except sqlite3.IntegrityError:
                raise StoreError("that user name is taken") from None

        return await self._run(work)

    async def user(self, user_id: int) -> User | None:
        def work(conn: sqlite3.Connection) -> User | None:
            row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
            return _user(row) if row else None

        return await self._run(work)

    async def user_by_name(self, username: str) -> User | None:
        def work(conn: sqlite3.Connection) -> User | None:
            row = conn.execute("SELECT * FROM users WHERE username = ?", (username,)).fetchone()
            return _user(row) if row else None

        return await self._run(work)

    async def users(self) -> list[User]:
        return await self._run(
            lambda conn: [_user(r) for r in conn.execute("SELECT * FROM users ORDER BY id")]
        )

    async def enabled_admins(self) -> int:
        return await self._run(
            lambda conn: conn.execute(
                "SELECT COUNT(*) FROM users WHERE role = 'admin' AND disabled = 0"
            ).fetchone()[0]
        )

    async def set_password(
        self, user_id: int, password_hash: str, *, must_change_password: bool
    ) -> None:
        def work(conn: sqlite3.Connection) -> None:
            with self._tx(conn):
                conn.execute(
                    "UPDATE users SET password_hash = ?, must_change_password = ? WHERE id = ?",
                    (password_hash, int(must_change_password), user_id),
                )

        await self._run(work)

    async def set_role(self, user_id: int, role: Role) -> None:
        def work(conn: sqlite3.Connection) -> None:
            with self._tx(conn):
                conn.execute("UPDATE users SET role = ? WHERE id = ?", (role, user_id))

        await self._run(work)

    async def disable_user(self, user_id: int, *, by: int | None) -> int:
        """Disable a user, revoke their open grants, end their sessions; returns grants revoked."""

        def work(conn: sqlite3.Connection) -> int:
            with self._tx(conn):
                conn.execute("UPDATE users SET disabled = 1 WHERE id = ?", (user_id,))
                revoked = conn.execute(
                    "UPDATE grants SET revoked_at = ?, revoked_by = ?, token_hash = NULL,"
                    " updated_at = ? WHERE owner_id = ? AND revoked_at IS NULL",
                    (self.now(), by, self.now(), user_id),
                ).rowcount
                conn.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))
                return revoked

        return await self._run(work)

    async def enable_user(self, user_id: int) -> None:
        def work(conn: sqlite3.Connection) -> None:
            with self._tx(conn):
                conn.execute("UPDATE users SET disabled = 0 WHERE id = ?", (user_id,))

        await self._run(work)

    # allowances

    async def set_allowance(
        self,
        user_id: int,
        entries: Sequence[GrantEntry],
        labels: Mapping[str, str],
        *,
        by: int | None,
    ) -> None:
        def work(conn: sqlite3.Connection) -> None:
            with self._tx(conn):
                conn.execute(
                    "INSERT INTO allowances (user_id, entries, labels, updated_at, updated_by)"
                    " VALUES (?, ?, ?, ?, ?) ON CONFLICT(user_id) DO UPDATE SET"
                    " entries = excluded.entries, labels = excluded.labels,"
                    " updated_at = excluded.updated_at, updated_by = excluded.updated_by",
                    (user_id, _join(entries), _labels(labels), self.now(), by),
                )

        await self._run(work)

    async def allowance(self, user_id: int) -> tuple[tuple[GrantEntry, ...], dict[str, str]]:
        def work(conn: sqlite3.Connection) -> tuple[tuple[GrantEntry, ...], dict[str, str]]:
            row = conn.execute(
                "SELECT entries, labels FROM allowances WHERE user_id = ?", (user_id,)
            ).fetchone()
            return (_entries(row["entries"]), json.loads(row["labels"])) if row else ((), {})

        return await self._run(work)

    # grants

    async def create_grant(self, owner_id: int, name: str) -> Grant:
        def work(conn: sqlite3.Connection) -> Grant:
            with self._tx(conn):
                cursor = conn.execute(
                    "INSERT INTO grants (owner_id, name, created_at, updated_at)"
                    " VALUES (?, ?, ?, ?)",
                    (owner_id, name, self.now(), self.now()),
                )
                row = conn.execute("SELECT * FROM grants WHERE id = ?", (cursor.lastrowid,))
                return _grant(row.fetchone())

        return await self._run(work)

    async def grant(self, grant_id: int) -> Grant | None:
        def work(conn: sqlite3.Connection) -> Grant | None:
            row = conn.execute("SELECT * FROM grants WHERE id = ?", (grant_id,)).fetchone()
            return _grant(row) if row else None

        return await self._run(work)

    async def grants_of(self, owner_id: int) -> list[Grant]:
        return await self._run(
            lambda conn: [
                _grant(r)
                for r in conn.execute(
                    "SELECT * FROM grants WHERE owner_id = ? ORDER BY id", (owner_id,)
                )
            ]
        )

    async def all_grants(self) -> list[Grant]:
        return await self._run(
            lambda conn: [_grant(r) for r in conn.execute("SELECT * FROM grants ORDER BY id")]
        )

    async def open_grant_count(self, owner_id: int) -> int:
        return await self._run(
            lambda conn: conn.execute(
                "SELECT COUNT(*) FROM grants WHERE owner_id = ? AND revoked_at IS NULL",
                (owner_id,),
            ).fetchone()[0]
        )

    async def set_grant_entries(
        self, grant_id: int, entries: Sequence[GrantEntry], labels: Mapping[str, str]
    ) -> None:
        def work(conn: sqlite3.Connection) -> None:
            with self._tx(conn):
                self._require_open(conn, grant_id)
                conn.execute(
                    "UPDATE grants SET entries = ?, labels = ?, updated_at = ? WHERE id = ?",
                    (_join(entries), _labels(labels), self.now(), grant_id),
                )

        await self._run(work)

    async def issue_token(self, grant_id: int, token_hash: bytes, *, expires_at: int) -> None:
        """Set the grant's token (a new one replaces the old) and its expiry."""

        def work(conn: sqlite3.Connection) -> None:
            with self._tx(conn):
                self._require_open(conn, grant_id)
                conn.execute(
                    "UPDATE grants SET token_hash = ?, expires_at = ?, updated_at = ?,"
                    " issued_at = COALESCE(issued_at, ?) WHERE id = ?",
                    (token_hash, expires_at, self.now(), self.now(), grant_id),
                )

        await self._run(work)

    @staticmethod
    def _require_open(conn: sqlite3.Connection, grant_id: int) -> None:
        row = conn.execute("SELECT revoked_at FROM grants WHERE id = ?", (grant_id,)).fetchone()
        if row is None:
            raise StoreError("no such grant")
        if row["revoked_at"] is not None:
            raise StoreError("the grant is revoked")

    async def revoke_grant(self, grant_id: int, *, by: int | None) -> bool:
        def work(conn: sqlite3.Connection) -> bool:
            with self._tx(conn):
                return (
                    conn.execute(
                        "UPDATE grants SET revoked_at = ?, revoked_by = ?, token_hash = NULL,"
                        " updated_at = ? WHERE id = ? AND revoked_at IS NULL",
                        (self.now(), by, self.now(), grant_id),
                    ).rowcount
                    == 1
                )

        return await self._run(work)

    async def active_grant(self, token_hash: bytes) -> ActiveGrant | None:
        def work(conn: sqlite3.Connection) -> ActiveGrant | None:
            row = conn.execute(
                "SELECT g.id AS grant_id, g.owner_id, g.entries, g.expires_at, u.role,"
                " a.entries AS allowance FROM grants g JOIN users u ON u.id = g.owner_id"
                " LEFT JOIN allowances a ON a.user_id = u.id"
                " WHERE g.token_hash = ? AND g.revoked_at IS NULL AND g.expires_at > ?"
                " AND u.disabled = 0",
                (token_hash, self.now()),
            ).fetchone()
            if row is None:
                return None
            allowance = None if row["role"] == "admin" else _entries(row["allowance"] or "")
            return ActiveGrant(
                grant_id=row["grant_id"],
                owner_id=row["owner_id"],
                role=row["role"],
                entries=_entries(row["entries"]),
                allowance=allowance,
                expires_at=row["expires_at"],
            )

        return await self._run(work)

    # sessions

    async def create_session(
        self, id_hash: bytes, user_id: int, csrf: str, expires_at: int
    ) -> None:
        def work(conn: sqlite3.Connection) -> None:
            with self._tx(conn):
                conn.execute(
                    "INSERT INTO sessions (id_hash, user_id, csrf, created_at, expires_at)"
                    " VALUES (?, ?, ?, ?, ?)",
                    (id_hash, user_id, csrf, self.now(), expires_at),
                )

        await self._run(work)

    async def session(self, id_hash: bytes) -> tuple[Session, User] | None:
        def work(conn: sqlite3.Connection) -> tuple[Session, User] | None:
            row = conn.execute(
                "SELECT s.csrf, s.expires_at, u.* FROM sessions s JOIN users u"
                " ON u.id = s.user_id WHERE s.id_hash = ? AND s.expires_at > ?"
                " AND u.disabled = 0",
                (id_hash, self.now()),
            ).fetchone()
            if row is None:
                return None
            return Session(row["id"], row["csrf"], row["expires_at"]), _user(row)

        return await self._run(work)

    async def end_session(self, id_hash: bytes) -> None:
        def work(conn: sqlite3.Connection) -> None:
            with self._tx(conn):
                conn.execute("DELETE FROM sessions WHERE id_hash = ?", (id_hash,))

        await self._run(work)

    async def end_sessions(self, user_id: int, *, keep: bytes | None = None) -> None:
        def work(conn: sqlite3.Connection) -> None:
            with self._tx(conn):
                conn.execute(
                    "DELETE FROM sessions WHERE user_id = ? AND (? IS NULL OR id_hash != ?)",
                    (user_id, keep, keep),
                )

        await self._run(work)

    # audit

    async def audit(
        self, actor_id: int | None, action: str, target: str = "", detail: str = ""
    ) -> None:
        if action not in AUDIT_ACTIONS:
            raise ValueError(f"unknown audit action {action!r}")

        def work(conn: sqlite3.Connection) -> None:
            with self._tx(conn):
                conn.execute(
                    "INSERT INTO audit (at, actor_id, action, target, detail)"
                    " VALUES (?, ?, ?, ?, ?)",
                    (self.now(), actor_id, action, target, detail),
                )

        await self._run(work)

    async def audit_rows(self, *, offset: int, count: int) -> list[AuditRow]:
        def work(conn: sqlite3.Connection) -> list[AuditRow]:
            rows = conn.execute(
                "SELECT a.id, a.at, a.actor_id, u.username AS actor_name, a.action, a.target,"
                " a.detail FROM audit a LEFT JOIN users u ON u.id = a.actor_id"
                " ORDER BY a.id DESC LIMIT ? OFFSET ?",
                (count, offset),
            )
            return [AuditRow(**dict(r)) for r in rows]

        return await self._run(work)

    async def prune(self) -> None:
        def work(conn: sqlite3.Connection) -> None:
            with self._tx(conn):
                conn.execute("DELETE FROM sessions WHERE expires_at <= ?", (self.now(),))
                conn.execute("DELETE FROM audit WHERE at < ?", (self.now() - AUDIT_KEEP_S,))

        await self._run(work)
