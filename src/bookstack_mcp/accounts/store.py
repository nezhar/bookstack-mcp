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
from types import MappingProxyType
from typing import Literal, Self

from bookstack_mcp.accounts.migrations import MIGRATIONS, migrate
from bookstack_mcp.config import GrantEntry, parse_grant

__all__ = [
    "AUDIT_ACTIONS",
    "AUDIT_KEEP_S",
    "MAX_ENTRIES",
    "MAX_OPEN_GRANTS",
    "ActiveGrant",
    "Allowance",
    "AllowanceChanged",
    "AuditRow",
    "Grant",
    "GrantChanged",
    "Inspection",
    "LastAdmin",
    "LimitReached",
    "NotAdmin",
    "Role",
    "Session",
    "Store",
    "StoreError",
    "User",
    "inspect_store",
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
        "client_connected",
        "client_disconnected",
        "client_token_reused",
    }
)
AUDIT_KEEP_S = 365 * 86400
MAX_ENTRIES = 100
"""The most entries a grant may hold; `set_grant_entries` refuses more."""
MAX_OPEN_GRANTS = 50
"""The most grants a user may hold that are not revoked; `create_grant` refuses more."""
_LABEL_MAX = 200


class StoreError(Exception):
    """The store cannot be opened, or a change was refused. Messages hold no secrets."""


class GrantChanged(StoreError):
    """The grant's version is not the one the caller read: it changed meanwhile."""


class LimitReached(StoreError):
    """A user's open grants or a grant's or allowance's entries would pass their limit."""


class AllowanceChanged(StoreError):
    """The allowance's version is not the one the caller read: it changed meanwhile."""


class NotAdmin(StoreError):
    """The acting user is no longer an enabled admin (demoted or disabled meanwhile)."""

    def __init__(self) -> None:
        super().__init__("the acting user is no longer an enabled admin")


class LastAdmin(StoreError):
    """The change would leave no enabled admin."""

    def __init__(self) -> None:
        super().__init__("the last enabled admin cannot be disabled or demoted")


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
    labels: Mapping[str, str]
    created_at: int
    updated_at: int
    issued_at: int | None
    expires_at: int | None
    revoked_at: int | None
    revoked_by: int | None
    last_used_at: int | None
    version: int
    """Raised by every change (entries, token, revocation), never by a use."""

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
    connection_id: int | None = None
    """The connection whose access token this is; `None` for a grant token."""


@dataclass(frozen=True)
class Allowance:
    entries: tuple[GrantEntry, ...]
    labels: Mapping[str, str]
    version: int
    """0 while the user has none; raised by every `set_allowance`."""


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
        labels=MappingProxyType(json.loads(row["labels"])),
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        issued_at=row["issued_at"],
        expires_at=row["expires_at"],
        revoked_at=row["revoked_at"],
        revoked_by=row["revoked_by"],
        last_used_at=row["last_used_at"],
        version=row["version"],
    )


def _create_file(path: Path) -> None:
    with suppress(FileExistsError):
        os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))


def _check_file(path: Path, what: str) -> None:
    """Refuse a file that is not a regular file or that group or other may access."""
    try:
        info = path.stat()
    except OSError:
        raise StoreError(f"the {what} cannot be read; check the path and its permissions") from None
    if not stat.S_ISREG(info.st_mode):
        raise StoreError(f"the {what} is not a regular file")
    if stat.S_IMODE(info.st_mode) & 0o077:
        raise StoreError(f"the {what} must be readable by its owner only (chmod 0600)")


def _prepare(path: Path) -> None:
    if not path.parent.is_dir():
        raise StoreError("the store's directory does not exist; create it before starting")
    if not os.path.lexists(path):
        _create_file(path)
    _check_file(path, "store file")
    for suffix in ("-wal", "-shm"):
        side = path.with_name(path.name + suffix)
        if os.path.lexists(side):
            _check_file(side, f"store's {suffix} file")


def _connect(path: Path) -> sqlite3.Connection:
    try:
        _prepare(path)
        conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
    except OSError:
        raise StoreError(
            "the store file cannot be opened; check the path and its permissions"
        ) from None
    except sqlite3.Error:
        raise StoreError("the store file cannot be opened as a database") from None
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
    except sqlite3.Error:
        conn.close()
        raise StoreError("the store file is not a usable database (is it a SQLite file?)") from None
    except BaseException:
        conn.close()
        raise
    return conn


@dataclass(frozen=True)
class Inspection:
    """What `inspect_store` found, without creating or migrating anything."""

    state: Literal["missing", "current", "old"]
    version: int
    target: int
    users: int = 0
    admins: int = 0


def inspect_store(path: Path) -> Inspection:
    """Look at the store file read-only, for `check`: it is not created, migrated or written,
    and no `-wal` or `-shm` file appears. It opens the file `immutable`, so it ignores the
    write-ahead log: while the server runs, it may show data from before the last checkpoint.
    Raises `StoreError` for an unusable file or one newer than this code."""
    try:
        if not path.parent.is_dir():
            raise StoreError("the store's directory does not exist; create it before starting")
        target = len(MIGRATIONS)
        if not os.path.lexists(path):
            return Inspection("missing", 0, target)
        _check_file(path, "store file")
        for suffix in ("-wal", "-shm"):
            side = path.with_name(path.name + suffix)
            if os.path.lexists(side):
                _check_file(side, f"store's {suffix} file")
        conn = sqlite3.connect(f"{path.as_uri()}?mode=ro&immutable=1", uri=True)
    except OSError:
        raise StoreError(
            "the store file cannot be opened; check the path and its permissions"
        ) from None
    except sqlite3.Error:
        raise StoreError("the store file cannot be opened as a database") from None
    try:
        version: int = conn.execute("PRAGMA user_version").fetchone()[0]
        if version > target:
            raise StoreError(f"the store is schema {version}, newer than this server knows")
        if version < target:
            return Inspection("old", version, target)
        users = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        admins = conn.execute(
            "SELECT COUNT(*) FROM users WHERE role = 'admin' AND disabled = 0"
        ).fetchone()[0]
        return Inspection("current", version, target, users, admins)
    except sqlite3.Error:
        raise StoreError("the store file is not a usable database (is it a SQLite file?)") from None
    finally:
        conn.close()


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
        self._closed = False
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
        if self._closed:
            return
        self._closed = True
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(self._executor, self._conn.close)
        self._executor.shutdown(wait=True)

    async def run[T](self, fn: Callable[[sqlite3.Connection], T]) -> T:
        """Run `fn` on the store's worker thread (also for `accounts.connections`)."""
        if self._closed:
            raise StoreError("the store is closed")
        return await asyncio.get_running_loop().run_in_executor(
            self._executor, lambda: fn(self._conn)
        )

    @contextmanager
    def transaction(self, conn: sqlite3.Connection, operation: str) -> Iterator[sqlite3.Connection]:
        """One transaction: committed at the end of the block, rolled back when it raises."""
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield conn
        except BaseException as error:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            if isinstance(error, sqlite3.IntegrityError) and "FOREIGN KEY" in str(error):
                raise StoreError(
                    f"{operation} was refused: it refers to a missing record"
                ) from None
            raise
        try:
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise

    @staticmethod
    def _require_user(conn: sqlite3.Connection, user_id: int | None) -> None:
        if user_id is None:
            return
        if conn.execute("SELECT 1 FROM users WHERE id = ?", (user_id,)).fetchone() is None:
            raise StoreError("no such user")

    @staticmethod
    def _require_admin(conn: sqlite3.Connection, user_id: int | None) -> None:
        """Inside an admin change's transaction: the actor must still be an enabled admin
        (`NotAdmin`), whatever the page checked before; `None` is the CLI on the host."""
        if user_id is None:
            return
        row = conn.execute("SELECT role, disabled FROM users WHERE id = ?", (user_id,)).fetchone()
        if row is None:
            raise StoreError("no such user")
        if row["role"] != "admin" or row["disabled"]:
            raise NotAdmin

    @staticmethod
    def audit_in(
        conn: sqlite3.Connection,
        now: int,
        actor_id: int | None,
        action: str,
        target: str = "",
        detail: str = "",
    ) -> None:
        if action not in AUDIT_ACTIONS:
            raise ValueError(f"unknown audit action {action!r}")
        conn.execute(
            "INSERT INTO audit (at, actor_id, action, target, detail) VALUES (?, ?, ?, ?, ?)",
            (now, actor_id, action, target, detail),
        )

    # users

    async def create_user(
        self,
        username: str,
        password_hash: str,
        *,
        role: Role,
        must_change_password: bool,
        audited_by: tuple[int | None, str] | None = None,
    ) -> User:
        """Create a user. With `audited_by=(actor, detail)` the `user_created` audit row is
        written in the same transaction."""

        def work(conn: sqlite3.Connection) -> User:
            now = self.now()
            try:
                with self.transaction(conn, "create user"):
                    cursor = conn.execute(
                        "INSERT INTO users (username, password_hash, role, must_change_password,"
                        " created_at) VALUES (?, ?, ?, ?, ?)",
                        (username, password_hash, role, int(must_change_password), now),
                    )
                    row = conn.execute("SELECT * FROM users WHERE id = ?", (cursor.lastrowid,))
                    created = _user(row.fetchone())
                    if audited_by is not None:
                        self._require_admin(conn, audited_by[0])
                        self.audit_in(
                            conn,
                            now,
                            audited_by[0],
                            "user_created",
                            f"user:{created.id}",
                            audited_by[1],
                        )
                    return created
            except sqlite3.IntegrityError as error:
                if "users.username" in str(error):
                    raise StoreError("that user name is taken") from None
                raise StoreError("the user was refused by the store") from None

        return await self.run(work)

    async def user(self, user_id: int) -> User | None:
        def work(conn: sqlite3.Connection) -> User | None:
            row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
            return _user(row) if row else None

        return await self.run(work)

    async def user_by_name(self, username: str) -> User | None:
        def work(conn: sqlite3.Connection) -> User | None:
            row = conn.execute("SELECT * FROM users WHERE username = ?", (username,)).fetchone()
            return _user(row) if row else None

        return await self.run(work)

    async def users(self) -> list[User]:
        return await self.run(
            lambda conn: [_user(r) for r in conn.execute("SELECT * FROM users ORDER BY id")]
        )

    async def enabled_admins(self) -> int:
        return await self.run(
            lambda conn: conn.execute(
                "SELECT COUNT(*) FROM users WHERE role = 'admin' AND disabled = 0"
            ).fetchone()[0]
        )

    async def renew_hash(self, user_id: int, password_hash: str, *, was: str) -> bool:
        """Store another hash of the same password in place of `was`; `False` when the user's
        hash is no longer `was`, as after a reset made meanwhile: then nothing changes."""

        def work(conn: sqlite3.Connection) -> bool:
            with self.transaction(conn, "renew hash"):
                done = conn.execute(
                    "UPDATE users SET password_hash = ? WHERE id = ? AND password_hash = ?",
                    (password_hash, user_id, was),
                )
                return done.rowcount == 1

        return await self.run(work)

    async def change_password(
        self, user_id: int, password_hash: str, *, was: str, session: bytes
    ) -> bool:
        """A user's change of their own password, from their session (its id's hash `session`):
        set it, end their other sessions and audit it, in one transaction. `False`, with
        nothing changed, when the session has ended or the hash is no longer `was`, the one the
        current password was checked against: an admin's reset made meanwhile stands."""

        def work(conn: sqlite3.Connection) -> bool:
            now = self.now()
            with self.transaction(conn, "change password"):
                done = conn.execute(
                    "UPDATE users SET password_hash = ?, must_change_password = 0"
                    " WHERE id = ? AND password_hash = ? AND disabled = 0 AND EXISTS"
                    " (SELECT 1 FROM sessions WHERE id_hash = ? AND user_id = users.id"
                    " AND expires_at > ?)",
                    (password_hash, user_id, was, session, now),
                )
                if done.rowcount != 1:
                    return False
                conn.execute(
                    "DELETE FROM sessions WHERE user_id = ? AND id_hash != ?", (user_id, session)
                )
                self.audit_in(conn, now, user_id, "password_changed", f"user:{user_id}")
                return True

        return await self.run(work)

    async def reset_password(
        self,
        user_id: int,
        password_hash: str,
        *,
        by: int | None,
        must_change_password: bool = False,
    ) -> None:
        """Set a new password, end the user's sessions and audit it, in one transaction."""

        def work(conn: sqlite3.Connection) -> None:
            now = self.now()
            with self.transaction(conn, "reset password"):
                self._require_user(conn, user_id)
                self._require_admin(conn, by)
                conn.execute(
                    "UPDATE users SET password_hash = ?, must_change_password = ? WHERE id = ?",
                    (password_hash, int(must_change_password), user_id),
                )
                conn.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))
                self.audit_in(conn, now, by, "password_reset", f"user:{user_id}")

        await self.run(work)

    @staticmethod
    def _keep_an_admin(conn: sqlite3.Connection, user_id: int) -> None:
        """Raise `LastAdmin` when `user_id` is the only enabled admin; also `StoreError` for
        a missing user. Inside the change's transaction, so two admins changing each other at
        once cannot both pass."""
        row = conn.execute("SELECT role, disabled FROM users WHERE id = ?", (user_id,)).fetchone()
        if row is None:
            raise StoreError("no such user")
        if row["role"] != "admin" or row["disabled"]:
            return
        admins = conn.execute(
            "SELECT COUNT(*) FROM users WHERE role = 'admin' AND disabled = 0"
        ).fetchone()[0]
        if admins <= 1:
            raise LastAdmin

    async def set_role(self, user_id: int, role: Role, *, by: int | None = None) -> None:
        """Change a user's role and audit it (`role_changed`, the new role), in one
        transaction. Raises `LastAdmin` when it would demote the last enabled admin."""

        def work(conn: sqlite3.Connection) -> None:
            now = self.now()
            with self.transaction(conn, "set role"):
                self._require_admin(conn, by)
                if role != "admin":
                    self._keep_an_admin(conn, user_id)
                else:
                    self._require_user(conn, user_id)
                conn.execute("UPDATE users SET role = ? WHERE id = ?", (role, user_id))
                self.audit_in(conn, now, by, "role_changed", f"user:{user_id}", role)

        await self.run(work)

    async def disable_user(self, user_id: int, *, by: int | None) -> int:
        """Disable a user, revoke their open grants, end their sessions and audit it
        (`user_disabled`, with the number of grants revoked), in one transaction; returns the
        grants revoked. Raises `LastAdmin` for the last enabled admin."""

        def work(conn: sqlite3.Connection) -> int:
            now = self.now()
            with self.transaction(conn, "disable user"):
                self._require_admin(conn, by)
                self._keep_an_admin(conn, user_id)
                conn.execute("UPDATE users SET disabled = 1 WHERE id = ?", (user_id,))
                revoked = conn.execute(
                    "UPDATE grants SET revoked_at = ?, revoked_by = ?, token_hash = NULL,"
                    " updated_at = ?, version = version + 1"
                    " WHERE owner_id = ? AND revoked_at IS NULL",
                    (now, by, now, user_id),
                ).rowcount
                conn.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))
                self.audit_in(
                    conn, now, by, "user_disabled", f"user:{user_id}", f"{revoked} grants revoked"
                )
                return revoked

        return await self.run(work)

    async def enable_user(self, user_id: int, *, by: int | None = None) -> None:
        """Enable a user and audit it; their revoked grants stay revoked."""

        def work(conn: sqlite3.Connection) -> None:
            now = self.now()
            with self.transaction(conn, "enable user"):
                self._require_admin(conn, by)
                self._require_user(conn, user_id)
                conn.execute("UPDATE users SET disabled = 0 WHERE id = ?", (user_id,))
                self.audit_in(conn, now, by, "user_enabled", f"user:{user_id}")

        await self.run(work)

    # allowances

    async def set_allowance(
        self,
        user_id: int,
        entries: Sequence[GrantEntry],
        labels: Mapping[str, str],
        *,
        by: int | None,
        version: int | None = None,
    ) -> int:
        """Replace a user's allowance and audit it (`allowance_set`, with the entries), in one
        transaction; returns its new version. With `version` (0: none yet), raises
        `AllowanceChanged` unless the allowance is still at that version. Raises
        `LimitReached` past `MAX_ENTRIES` entries."""
        if len(entries) > MAX_ENTRIES:
            raise LimitReached(f"at most {MAX_ENTRIES} entries")

        def work(conn: sqlite3.Connection) -> int:
            now = self.now()
            with self.transaction(conn, "set allowance"):
                self._require_user(conn, user_id)
                self._require_admin(conn, by)
                row = conn.execute(
                    "SELECT version FROM allowances WHERE user_id = ?", (user_id,)
                ).fetchone()
                current: int = row["version"] if row else 0
                if version is not None and current != version:
                    raise AllowanceChanged("the allowance changed meanwhile")
                conn.execute(
                    "INSERT INTO allowances (user_id, entries, labels, updated_at, updated_by,"
                    " version) VALUES (?, ?, ?, ?, ?, 1) ON CONFLICT(user_id) DO UPDATE SET"
                    " entries = excluded.entries, labels = excluded.labels,"
                    " updated_at = excluded.updated_at, updated_by = excluded.updated_by,"
                    " version = allowances.version + 1",
                    (user_id, _join(entries), _labels(labels), now, by),
                )
                self.audit_in(conn, now, by, "allowance_set", f"user:{user_id}", _join(entries))
                return current + 1

        return await self.run(work)

    async def allowance_record(self, user_id: int) -> Allowance:
        def work(conn: sqlite3.Connection) -> Allowance:
            row = conn.execute(
                "SELECT entries, labels, version FROM allowances WHERE user_id = ?", (user_id,)
            ).fetchone()
            if row is None:
                return Allowance((), MappingProxyType({}), 0)
            return Allowance(
                _entries(row["entries"]),
                MappingProxyType(json.loads(row["labels"])),
                row["version"],
            )

        return await self.run(work)

    async def allowance(self, user_id: int) -> tuple[tuple[GrantEntry, ...], Mapping[str, str]]:
        record = await self.allowance_record(user_id)
        return record.entries, record.labels

    # grants

    async def create_grant(self, owner_id: int, name: str, *, audited: bool = False) -> Grant:
        """A new draft grant. Raises `LimitReached` when the owner already holds
        `MAX_OPEN_GRANTS` grants that are not revoked, counted in the same transaction. With
        `audited`, the `grant_created` audit row is written in that transaction too."""

        def work(conn: sqlite3.Connection) -> Grant:
            now = self.now()
            with self.transaction(conn, "create grant"):
                self._require_user(conn, owner_id)
                held = conn.execute(
                    "SELECT COUNT(*) FROM grants WHERE owner_id = ? AND revoked_at IS NULL",
                    (owner_id,),
                ).fetchone()[0]
                if held >= MAX_OPEN_GRANTS:
                    raise LimitReached(f"at most {MAX_OPEN_GRANTS} grants that are not revoked")
                cursor = conn.execute(
                    "INSERT INTO grants (owner_id, name, created_at, updated_at)"
                    " VALUES (?, ?, ?, ?)",
                    (owner_id, name, now, now),
                )
                if audited:
                    target = f"grant:{cursor.lastrowid}"
                    self.audit_in(conn, now, owner_id, "grant_created", target)
                row = conn.execute("SELECT * FROM grants WHERE id = ?", (cursor.lastrowid,))
                return _grant(row.fetchone())

        return await self.run(work)

    async def grant(self, grant_id: int) -> Grant | None:
        def work(conn: sqlite3.Connection) -> Grant | None:
            row = conn.execute("SELECT * FROM grants WHERE id = ?", (grant_id,)).fetchone()
            return _grant(row) if row else None

        return await self.run(work)

    async def grants_of(self, owner_id: int) -> list[Grant]:
        return await self.run(
            lambda conn: [
                _grant(r)
                for r in conn.execute(
                    "SELECT * FROM grants WHERE owner_id = ? ORDER BY id", (owner_id,)
                )
            ]
        )

    async def all_grants(self) -> list[Grant]:
        return await self.run(
            lambda conn: [_grant(r) for r in conn.execute("SELECT * FROM grants ORDER BY id")]
        )

    async def open_grant_count(self, owner_id: int) -> int:
        return await self.run(
            lambda conn: conn.execute(
                "SELECT COUNT(*) FROM grants WHERE owner_id = ? AND revoked_at IS NULL",
                (owner_id,),
            ).fetchone()[0]
        )

    async def set_grant_entries(
        self,
        grant_id: int,
        entries: Sequence[GrantEntry],
        labels: Mapping[str, str],
        *,
        version: int | None = None,
        audited_by: int | None = None,
    ) -> int:
        """Replace the grant's entries and labels; returns its new version. With `version`,
        raises `GrantChanged` unless the grant is still at that version. Raises `LimitReached`
        past `MAX_ENTRIES` entries. With `audited_by` (a user id), the `grant_updated` audit
        row, with the entries, is written in the same transaction."""
        if len(entries) > MAX_ENTRIES:
            raise LimitReached(f"at most {MAX_ENTRIES} entries")

        def work(conn: sqlite3.Connection) -> int:
            now = self.now()
            with self.transaction(conn, "set grant entries"):
                self._require_open(conn, grant_id, version)
                conn.execute(
                    "UPDATE grants SET entries = ?, labels = ?, updated_at = ?,"
                    " version = version + 1 WHERE id = ?",
                    (_join(entries), _labels(labels), now, grant_id),
                )
                if audited_by is not None:
                    self.audit_in(
                        conn,
                        now,
                        audited_by,
                        "grant_updated",
                        f"grant:{grant_id}",
                        _join(entries),
                    )
                return self._version(conn, grant_id)

        return await self.run(work)

    async def issue_token(
        self,
        grant_id: int,
        token_hash: bytes,
        *,
        expires_at: int,
        version: int | None = None,
        audited_by: int | None = None,
        rotated: bool = False,
    ) -> int:
        """Set the grant's token (a new one replaces the old) and its expiry; returns the
        grant's new version. With `version`, raises `GrantChanged` unless the grant is still at
        that version, so a replayed request cannot rotate the token a second time. With
        `audited_by` (a user id), the `grant_issued` (`grant_rotated` when `rotated`) audit row,
        with the grant's entries, is written in the same transaction."""

        def work(conn: sqlite3.Connection) -> int:
            now = self.now()
            with self.transaction(conn, "issue token"):
                self._require_open(conn, grant_id, version)
                conn.execute(
                    "UPDATE grants SET token_hash = ?, expires_at = ?, updated_at = ?,"
                    " issued_at = COALESCE(issued_at, ?), version = version + 1 WHERE id = ?",
                    (token_hash, expires_at, now, now, grant_id),
                )
                if audited_by is not None:
                    entries = conn.execute(
                        "SELECT entries FROM grants WHERE id = ?", (grant_id,)
                    ).fetchone()[0]
                    self.audit_in(
                        conn,
                        now,
                        audited_by,
                        "grant_rotated" if rotated else "grant_issued",
                        f"grant:{grant_id}",
                        entries,
                    )
                return self._version(conn, grant_id)

        return await self.run(work)

    @staticmethod
    def _version(conn: sqlite3.Connection, grant_id: int) -> int:
        version: int = conn.execute(
            "SELECT version FROM grants WHERE id = ?", (grant_id,)
        ).fetchone()[0]
        return version

    @staticmethod
    def _require_open(conn: sqlite3.Connection, grant_id: int, version: int | None = None) -> None:
        row = conn.execute(
            "SELECT revoked_at, version FROM grants WHERE id = ?", (grant_id,)
        ).fetchone()
        if row is None:
            raise StoreError("no such grant")
        if row["revoked_at"] is not None:
            raise StoreError("the grant is revoked")
        if version is not None and row["version"] != version:
            raise GrantChanged("the grant changed meanwhile")

    async def revoke_grant(self, grant_id: int, *, by: int | None, audited: bool = False) -> bool:
        """Revoke the grant; false when it was revoked already. With `audited` (and a `by`),
        the `grant_revoked` audit row is written in the same transaction when it revokes."""

        def work(conn: sqlite3.Connection) -> bool:
            now = self.now()
            with self.transaction(conn, "revoke grant"):
                owner = conn.execute(
                    "SELECT owner_id FROM grants WHERE id = ?", (grant_id,)
                ).fetchone()
                if by is not None and (owner is None or owner["owner_id"] != by):
                    self._require_admin(conn, by)  # another's grant: admins only
                else:
                    self._require_user(conn, by)
                revoked = (
                    conn.execute(
                        "UPDATE grants SET revoked_at = ?, revoked_by = ?, token_hash = NULL,"
                        " updated_at = ?, version = version + 1"
                        " WHERE id = ? AND revoked_at IS NULL",
                        (now, by, now, grant_id),
                    ).rowcount
                    == 1
                )
                if revoked and audited:
                    self.audit_in(conn, now, by, "grant_revoked", f"grant:{grant_id}")
                return revoked

        return await self.run(work)

    async def touch_grant(self, grant_id: int, connection_id: int | None = None) -> None:
        """Set the `last_used_at` of the grant, unless it is revoked, and of the connection
        to now. Not audited, and `updated_at` stays: a use is no change."""

        def work(conn: sqlite3.Connection) -> None:
            now = self.now()
            with self.transaction(conn, "touch grant"):
                conn.execute(
                    "UPDATE grants SET last_used_at = ? WHERE id = ? AND revoked_at IS NULL",
                    (now, grant_id),
                )
                conn.execute(
                    "UPDATE connections SET last_used_at = ? WHERE id = ?", (now, connection_id)
                )

        await self.run(work)

    async def active_grant(self, token_hash: bytes) -> ActiveGrant | None:
        def work(conn: sqlite3.Connection) -> ActiveGrant | None:
            row = conn.execute(
                "SELECT id, expires_at FROM grants WHERE token_hash = ? AND expires_at > ?",
                (token_hash, self.now()),
            ).fetchone()
            if row is None:
                return None
            return self.grant_rights(conn, row["id"], expires_at=row["expires_at"])

        return await self.run(work)

    @staticmethod
    def grant_rights(
        conn: sqlite3.Connection,
        grant_id: int,
        *,
        expires_at: int,
        connection_id: int | None = None,
    ) -> ActiveGrant | None:
        """What a grant allows now, for a token of it that lasts until `expires_at`; `None`
        when it is revoked or its owner disabled."""
        row = conn.execute(
            "SELECT g.owner_id, g.entries, u.role, a.entries AS allowance"
            " FROM grants g JOIN users u ON u.id = g.owner_id"
            " LEFT JOIN allowances a ON a.user_id = u.id"
            " WHERE g.id = ? AND g.revoked_at IS NULL AND u.disabled = 0",
            (grant_id,),
        ).fetchone()
        if row is None:
            return None
        return ActiveGrant(
            grant_id=grant_id,
            owner_id=row["owner_id"],
            role=row["role"],
            entries=_entries(row["entries"]),
            allowance=None if row["role"] == "admin" else _entries(row["allowance"] or ""),
            expires_at=expires_at,
            connection_id=connection_id,
        )

    # sessions

    async def create_session(
        self,
        id_hash: bytes,
        user_id: int,
        csrf: str,
        expires_at: int,
        *,
        password_hash: str | None = None,
    ) -> bool:
        """Start a session. With `password_hash`, the one a sign-in was checked against: only
        while the user is enabled and still has it, else `False` and no session."""

        def work(conn: sqlite3.Connection) -> bool:
            now = self.now()
            with self.transaction(conn, "create session"):
                self._require_user(conn, user_id)
                if password_hash is not None:
                    held = conn.execute(
                        "SELECT 1 FROM users WHERE id = ? AND password_hash = ? AND disabled = 0",
                        (user_id, password_hash),
                    ).fetchone()
                    if held is None:
                        return False
                conn.execute(
                    "INSERT INTO sessions (id_hash, user_id, csrf, created_at, expires_at)"
                    " VALUES (?, ?, ?, ?, ?)",
                    (id_hash, user_id, csrf, now, expires_at),
                )
                return True

        return await self.run(work)

    async def session(self, id_hash: bytes) -> tuple[Session, User] | None:
        def work(conn: sqlite3.Connection) -> tuple[Session, User] | None:
            now = self.now()
            row = conn.execute(
                "SELECT s.csrf, s.expires_at, u.* FROM sessions s JOIN users u"
                " ON u.id = s.user_id WHERE s.id_hash = ? AND s.expires_at > ?"
                " AND u.disabled = 0",
                (id_hash, now),
            ).fetchone()
            if row is None:
                return None
            return Session(row["id"], row["csrf"], row["expires_at"]), _user(row)

        return await self.run(work)

    async def end_session(self, id_hash: bytes) -> None:
        def work(conn: sqlite3.Connection) -> None:
            with self.transaction(conn, "end session"):
                conn.execute("DELETE FROM sessions WHERE id_hash = ?", (id_hash,))

        await self.run(work)

    # audit

    async def audit(
        self, actor_id: int | None, action: str, target: str = "", detail: str = ""
    ) -> None:
        if action not in AUDIT_ACTIONS:
            raise ValueError(f"unknown audit action {action!r}")

        def work(conn: sqlite3.Connection) -> None:
            now = self.now()
            with self.transaction(conn, "audit"):
                self._require_user(conn, actor_id)
                conn.execute(
                    "INSERT INTO audit (at, actor_id, action, target, detail)"
                    " VALUES (?, ?, ?, ?, ?)",
                    (now, actor_id, action, target, detail),
                )

        await self.run(work)

    async def audit_rows(self, *, offset: int, count: int) -> list[AuditRow]:
        def work(conn: sqlite3.Connection) -> list[AuditRow]:
            rows = conn.execute(
                "SELECT a.id, a.at, a.actor_id, u.username AS actor_name, a.action, a.target,"
                " a.detail FROM audit a LEFT JOIN users u ON u.id = a.actor_id"
                " ORDER BY a.id DESC LIMIT ? OFFSET ?",
                (count, offset),
            )
            return [AuditRow(**dict(r)) for r in rows]

        return await self.run(work)

    async def prune(self) -> None:
        def work(conn: sqlite3.Connection) -> None:
            now = self.now()
            with self.transaction(conn, "prune"):
                conn.execute("DELETE FROM sessions WHERE expires_at <= ?", (now,))
                conn.execute("DELETE FROM audit WHERE at < ?", (now - AUDIT_KEEP_S,))

        await self.run(work)
