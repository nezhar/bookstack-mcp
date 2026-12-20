"""The store's schema, as ordered SQL scripts. Script n brings `PRAGMA user_version` from
n - 1 to n; never edit a released script, add one."""

from __future__ import annotations

import sqlite3

__all__ = ["MIGRATIONS", "migrate"]

MIGRATIONS: tuple[str, ...] = (
    """
    CREATE TABLE users (
      id INTEGER PRIMARY KEY,
      username TEXT NOT NULL UNIQUE,
      password_hash TEXT NOT NULL,
      role TEXT NOT NULL CHECK (role IN ('admin', 'user')),
      disabled INTEGER NOT NULL DEFAULT 0 CHECK (disabled IN (0, 1)),
      must_change_password INTEGER NOT NULL DEFAULT 0 CHECK (must_change_password IN (0, 1)),
      created_at INTEGER NOT NULL
    ) STRICT;
    CREATE TABLE allowances (
      user_id INTEGER PRIMARY KEY REFERENCES users(id),
      entries TEXT NOT NULL,
      labels TEXT NOT NULL DEFAULT '{}',
      updated_at INTEGER NOT NULL,
      updated_by INTEGER REFERENCES users(id)
    ) STRICT;
    CREATE TABLE grants (
      id INTEGER PRIMARY KEY,
      owner_id INTEGER NOT NULL REFERENCES users(id),
      name TEXT NOT NULL,
      entries TEXT NOT NULL DEFAULT '',
      labels TEXT NOT NULL DEFAULT '{}',
      created_at INTEGER NOT NULL,
      updated_at INTEGER NOT NULL,
      issued_at INTEGER,
      expires_at INTEGER,
      token_hash BLOB UNIQUE,
      revoked_at INTEGER,
      revoked_by INTEGER REFERENCES users(id),
      last_used_at INTEGER
    ) STRICT;
    CREATE INDEX grants_owner ON grants(owner_id);
    CREATE TABLE sessions (
      id_hash BLOB PRIMARY KEY,
      user_id INTEGER NOT NULL REFERENCES users(id),
      csrf TEXT NOT NULL,
      created_at INTEGER NOT NULL,
      expires_at INTEGER NOT NULL
    ) STRICT;
    CREATE INDEX sessions_user ON sessions(user_id);
    CREATE TABLE audit (
      id INTEGER PRIMARY KEY,
      at INTEGER NOT NULL,
      actor_id INTEGER REFERENCES users(id),
      action TEXT NOT NULL,
      target TEXT NOT NULL DEFAULT '',
      detail TEXT NOT NULL DEFAULT ''
    ) STRICT;
    """,
    # 2: a version per grant, raised by every change, so that an edit or a token made from a
    # page that is out of date (another tab, a reloaded POST) is refused instead of applied.
    """
    ALTER TABLE grants ADD COLUMN version INTEGER NOT NULL DEFAULT 1;
    """,
    # 3: a version per allowance, the same way: an edit made from an allowance page that is
    # out of date is refused. A user without an allowance row is at version 0.
    """
    ALTER TABLE allowances ADD COLUMN version INTEGER NOT NULL DEFAULT 1;
    """,
)


def _statements(script: str) -> list[str]:
    """Split a script into complete statements the way SQLite reads them: a `;` inside a
    literal, a comment or a trigger body does not end one, and several may share a line."""
    statements: list[str] = []
    buffer = ""
    for char in script:
        buffer += char
        if char == ";" and sqlite3.complete_statement(buffer):
            statements.append(buffer.strip())
            buffer = ""
    if buffer.strip():
        statements.append(buffer.strip())
    return statements


def migrate(conn: sqlite3.Connection) -> int:
    """Run the scripts the database lacks, each in its own transaction with its version bump.
    The version is read again inside the transaction, so two processes migrating at once run
    each script once. Returns the version reached. Raises `ValueError` for a database newer
    than this code."""
    while True:
        conn.execute("BEGIN IMMEDIATE")
        try:
            version: int = conn.execute("PRAGMA user_version").fetchone()[0]
            if version > len(MIGRATIONS):
                raise ValueError(f"schema version {version} is newer than this server knows")
            if version == len(MIGRATIONS):
                conn.execute("COMMIT")
                return version
            for statement in _statements(MIGRATIONS[version]):
                conn.execute(statement)
            conn.execute(f"PRAGMA user_version = {version + 1}")
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
