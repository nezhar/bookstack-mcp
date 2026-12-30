"""The accounts store: file creation and mode, migrations, and every query."""

from __future__ import annotations

import base64
import hashlib
import os
import sqlite3
import stat
from collections.abc import AsyncIterator
from pathlib import Path

import pytest

from bookstack_mcp.accounts.connections import Connections
from bookstack_mcp.accounts.migrations import MIGRATIONS
from bookstack_mcp.accounts.store import (
    MAX_ENTRIES,
    MAX_OPEN_GRANTS,
    AllowanceChanged,
    GrantChanged,
    LastAdmin,
    LimitReached,
    NotAdmin,
    Store,
    StoreError,
)
from bookstack_mcp.config import parse_grant


class Clock:
    def __init__(self) -> None:
        self.now = 1_800_000_000

    def __call__(self) -> int:
        return self.now


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
async def store(tmp_path: Path, clock: Clock) -> AsyncIterator[Store]:
    opened = await Store.open(tmp_path / "store.sqlite3", clock=clock)
    yield opened
    await opened.close()


async def test_new_file_is_private_and_in_wal_mode(tmp_path: Path) -> None:
    path = tmp_path / "store.sqlite3"
    store = await Store.open(path)
    await store.close()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    with sqlite3.connect(path) as conn:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert conn.execute("PRAGMA user_version").fetchone()[0] == len(MIGRATIONS)


async def test_file_others_may_read_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "store.sqlite3"
    path.touch(mode=0o600)
    os.chmod(path, 0o644)
    with pytest.raises(StoreError, match="0600"):
        await Store.open(path)


async def test_missing_directory_is_refused(tmp_path: Path) -> None:
    with pytest.raises(StoreError, match="directory"):
        await Store.open(tmp_path / "nope" / "store.sqlite3")


async def test_newer_schema_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "store.sqlite3"
    await (await Store.open(path)).close()
    with sqlite3.connect(path) as conn:
        conn.execute(f"PRAGMA user_version = {len(MIGRATIONS) + 1}")
    with pytest.raises(StoreError, match="newer"):
        await Store.open(path)


async def test_reopening_migrates_nothing_twice(tmp_path: Path) -> None:
    path = tmp_path / "store.sqlite3"
    await (await Store.open(path)).close()
    store = await Store.open(path)
    assert store.schema_version == len(MIGRATIONS)
    await store.close()


async def test_users(store: Store) -> None:
    alice = await store.create_user("alice", "hash-a", role="admin", must_change_password=False)
    bob = await store.create_user("bob", "hash-b", role="user", must_change_password=True)
    assert (await store.user_by_name("alice")) == alice
    assert (await store.user(bob.id)) == bob
    assert [u.username for u in await store.users()] == ["alice", "bob"]
    assert "hash-a" not in repr(alice)
    with pytest.raises(StoreError, match="taken"):
        await store.create_user("alice", "x", role="user", must_change_password=False)
    await store.set_role(bob.id, "admin")
    assert await store.enabled_admins() == 2


async def test_disable_revokes_grants_and_ends_sessions(store: Store) -> None:
    bob = await store.create_user("bob", "h", role="user", must_change_password=False)
    grant = await store.create_grant(bob.id, "laptop")
    await store.set_grant_entries(grant.id, parse_grant("book:1=r"), {"book:1": "Handbook"})
    await store.issue_token(grant.id, b"\x01" * 32, expires_at=store.now() + 60)
    await store.create_session(b"\x02" * 32, bob.id, "csrf", store.now() + 60)
    assert await store.disable_user(bob.id, by=None) == 1
    assert await store.active_grant(b"\x01" * 32) is None
    assert await store.session(b"\x02" * 32) is None
    revoked = await store.grant(grant.id)
    assert revoked is not None and revoked.revoked_at is not None
    await store.enable_user(bob.id)
    assert await store.active_grant(b"\x01" * 32) is None  # grants stay revoked


async def test_active_grant_joins_owner_and_allowance(store: Store, clock: Clock) -> None:
    bob = await store.create_user("bob", "h", role="user", must_change_password=False)
    await store.set_allowance(bob.id, parse_grant("shelf:3=rcu"), {}, by=None)
    grant = await store.create_grant(bob.id, "laptop")
    await store.set_grant_entries(grant.id, parse_grant("book:1=ru"), {})
    assert await store.active_grant(b"\x03" * 32) is None  # a draft has no token
    await store.issue_token(grant.id, b"\x03" * 32, expires_at=clock.now + 60)
    active = await store.active_grant(b"\x03" * 32)
    assert active is not None
    assert (active.grant_id, active.owner_id, active.role) == (grant.id, bob.id, "user")
    assert [str(e) for e in active.entries] == ["book:1=ru"]
    assert active.allowance is not None and [str(e) for e in active.allowance] == ["shelf:3=rcu"]
    clock.now += 61
    assert await store.active_grant(b"\x03" * 32) is None  # expired


async def test_admin_has_no_allowance_and_user_without_one_has_an_empty_one(
    store: Store, clock: Clock
) -> None:
    root = await store.create_user("root", "h", role="admin", must_change_password=False)
    bob = await store.create_user("bob", "h", role="user", must_change_password=False)
    for owner, token in ((root, b"\x04" * 32), (bob, b"\x05" * 32)):
        grant = await store.create_grant(owner.id, "g")
        await store.set_grant_entries(grant.id, parse_grant("book:1=r"), {})
        await store.issue_token(grant.id, token, expires_at=clock.now + 60)
    admin_grant = await store.active_grant(b"\x04" * 32)
    user_grant = await store.active_grant(b"\x05" * 32)
    assert admin_grant is not None and admin_grant.allowance is None
    assert user_grant is not None and user_grant.allowance == ()


async def test_rotate_replaces_the_token_and_revoke_clears_it(store: Store, clock: Clock) -> None:
    bob = await store.create_user("bob", "h", role="user", must_change_password=False)
    grant = await store.create_grant(bob.id, "g")
    await store.issue_token(grant.id, b"\x06" * 32, expires_at=clock.now + 60)
    await store.issue_token(grant.id, b"\x07" * 32, expires_at=clock.now + 60)
    assert await store.active_grant(b"\x06" * 32) is None
    assert await store.active_grant(b"\x07" * 32) is not None
    assert await store.revoke_grant(grant.id, by=bob.id)
    assert not await store.revoke_grant(grant.id, by=bob.id)  # once only
    assert await store.active_grant(b"\x07" * 32) is None
    with pytest.raises(StoreError, match="revoked"):
        await store.issue_token(grant.id, b"\x08" * 32, expires_at=clock.now + 60)
    with pytest.raises(StoreError, match="revoked"):
        await store.set_grant_entries(grant.id, (), {})


async def test_open_grant_count_and_lists(store: Store) -> None:
    bob = await store.create_user("bob", "h", role="user", must_change_password=False)
    eve = await store.create_user("eve", "h", role="user", must_change_password=False)
    first = await store.create_grant(bob.id, "one")
    await store.create_grant(bob.id, "two")
    await store.create_grant(eve.id, "three")
    await store.revoke_grant(first.id, by=None)
    assert await store.open_grant_count(bob.id) == 1
    assert [g.name for g in await store.grants_of(bob.id)] == ["one", "two"]
    assert len(await store.all_grants()) == 3


async def test_a_password_change_holds_only_for_the_hash_and_session_it_was_checked_with(
    store: Store, clock: Clock
) -> None:
    bob = await store.create_user("bob", "h1", role="user", must_change_password=True)
    mine, other = b"\x09" * 32, b"\x0a" * 32
    for id_hash in (mine, other):
        await store.create_session(id_hash, bob.id, "csrf", clock.now + 10)
    assert not await store.change_password(bob.id, "h2", was="stale", session=mine)
    assert not await store.change_password(bob.id, "h2", was="h1", session=b"\x0b" * 32)
    assert await store.user(bob.id) == bob
    assert await store.session(other) is not None

    assert await store.change_password(bob.id, "h2", was="h1", session=mine)
    changed = await store.user(bob.id)
    assert changed is not None and changed.password_hash == "h2"  # noqa: S105
    assert not changed.must_change_password
    assert await store.session(mine) is not None and await store.session(other) is None
    actions = [row.action for row in await store.audit_rows(offset=0, count=10)]
    assert actions.count("password_changed") == 1

    clock.now += 10  # the session is over
    assert not await store.change_password(bob.id, "h3", was="h2", session=mine)


async def test_a_sign_in_holds_only_for_the_hash_it_was_checked_with(store: Store) -> None:
    bob = await store.create_user("bob", "h1", role="user", must_change_password=True)
    assert not await store.renew_hash(bob.id, "h2", was="stale")
    assert await store.renew_hash(bob.id, "h2", was="h1")
    renewed = await store.user(bob.id)
    assert renewed is not None and renewed.password_hash == "h2"  # noqa: S105
    assert renewed.must_change_password
    expires = store.now() + 60
    old, new = b"\x01" * 32, b"\x02" * 32
    assert not await store.create_session(old, bob.id, "csrf", expires, password_hash="h1")  # noqa: S106
    assert await store.session(old) is None
    assert await store.create_session(new, bob.id, "csrf", expires, password_hash="h2")  # noqa: S106
    assert await store.session(new) is not None


async def test_sessions_expire(store: Store, clock: Clock) -> None:
    bob = await store.create_user("bob", "h", role="user", must_change_password=False)
    await store.create_session(b"\x09" * 32, bob.id, "csrf-1", clock.now + 10)
    await store.create_session(b"\x0a" * 32, bob.id, "csrf-2", clock.now + 10)
    found = await store.session(b"\x09" * 32)
    assert found is not None and found[0].csrf == "csrf-1" and found[1].id == bob.id
    clock.now += 10
    assert await store.session(b"\x09" * 32) is None


async def test_audit_keeps_a_year(store: Store, clock: Clock) -> None:
    root = await store.create_user("root", "h", role="admin", must_change_password=False)
    await store.audit(root.id, "grant_created", "grant:1", "book:1=r")
    clock.now += 366 * 86400
    await store.audit(None, "login_failed")
    await store.prune()
    rows = await store.audit_rows(offset=0, count=10)
    assert [(r.action, r.actor_name) for r in rows] == [("login_failed", None)]


async def test_unknown_audit_action_is_refused(store: Store) -> None:
    with pytest.raises(ValueError, match="action"):
        await store.audit(None, "drop_tables")


async def test_dangling_symlink_directory_and_foreign_file_are_refused(tmp_path: Path) -> None:
    link = tmp_path / "link.sqlite3"
    link.symlink_to(tmp_path / "missing")
    with pytest.raises(StoreError):
        await Store.open(link)
    with pytest.raises(StoreError, match="regular"):
        await Store.open(tmp_path)
    junk = tmp_path / "junk.sqlite3"
    junk.write_bytes(b"this is not a database" * 100)
    os.chmod(junk, 0o600)
    with pytest.raises(StoreError, match="database"):
        await Store.open(junk)


async def test_unopenable_file_is_a_store_error(tmp_path: Path) -> None:
    path = tmp_path / "store.sqlite3"
    path.touch(mode=0o000)
    if os.access(path, os.R_OK):  # running as root
        pytest.skip("permissions do not bind this user")
    with pytest.raises(StoreError):
        await Store.open(path)


async def test_side_files_are_private_after_use(tmp_path: Path) -> None:
    path = tmp_path / "store.sqlite3"
    store = await Store.open(path)
    await store.create_user("bob", "h", role="user", must_change_password=False)
    wal, shm = tmp_path / "store.sqlite3-wal", tmp_path / "store.sqlite3-shm"
    assert wal.exists() and shm.exists()
    assert stat.S_IMODE(wal.stat().st_mode) == 0o600
    assert stat.S_IMODE(shm.stat().st_mode) == 0o600
    os.chmod(wal, 0o644)
    with pytest.raises(StoreError, match="-wal"):
        await Store.open(path)
    await store.close()


async def test_migrate_rereads_the_version_inside_the_transaction(tmp_path: Path) -> None:
    from bookstack_mcp.accounts.migrations import migrate

    conn = sqlite3.connect(tmp_path / "m.sqlite3", isolation_level=None)
    assert migrate(conn) == len(MIGRATIONS)
    assert migrate(conn) == len(MIGRATIONS)
    assert not conn.in_transaction
    conn.close()


def test_statements_split_the_way_sqlite_reads_them() -> None:
    from bookstack_mcp.accounts.migrations import _statements

    script = "CREATE TABLE t (a TEXT DEFAULT 'x;y'); -- a; comment\nCREATE TABLE u (b);"
    assert len(_statements(script)) == 2
    assert _statements(script)[0].startswith("CREATE TABLE t")


async def test_failed_commit_is_rolled_back(store: Store) -> None:
    def work(conn: sqlite3.Connection) -> bool:
        conn.execute("PRAGMA foreign_keys=ON")
        try:
            with store.transaction(conn, "test"):
                conn.execute("PRAGMA defer_foreign_keys=ON")
                conn.execute(
                    "INSERT INTO allowances (user_id, entries, updated_at) VALUES (99, '', 0)"
                )
        except sqlite3.IntegrityError:
            pass
        return conn.in_transaction

    assert await store.run(work) is False


async def test_only_the_username_conflict_is_taken(store: Store) -> None:
    def work(conn: sqlite3.Connection) -> None:
        conn.execute(
            "INSERT INTO users (username, password_hash, role, created_at)"
            " VALUES ('x', 'h', 'root', 0)"
        )

    with pytest.raises(sqlite3.IntegrityError):
        await store.run(work)
    with pytest.raises(StoreError) as info:
        await store.create_user("x", "h", role="bogus", must_change_password=False)  # type: ignore[arg-type]
    assert "taken" not in str(info.value)


async def test_unknown_user_is_refused(store: Store) -> None:
    with pytest.raises(StoreError, match="no such user"):
        await store.set_allowance(99, (), {}, by=None)
    with pytest.raises(StoreError, match="no such user"):
        await store.create_grant(99, "g")
    with pytest.raises(StoreError, match="no such user"):
        await store.create_session(b"\x01" * 32, 99, "c", store.now() + 1)


async def test_close_twice_and_use_after_close(tmp_path: Path) -> None:
    store = await Store.open(tmp_path / "store.sqlite3")
    await store.close()
    await store.close()
    with pytest.raises(StoreError, match="closed"):
        await store.users()


async def test_grant_labels_are_read_only(store: Store) -> None:
    bob = await store.create_user("bob", "h", role="user", must_change_password=False)
    grant = await store.create_grant(bob.id, "g")
    await store.set_grant_entries(grant.id, parse_grant("book:1=r"), {"book:1": "Handbook"})
    read = await store.grant(grant.id)
    assert read is not None and read.labels == {"book:1": "Handbook"}
    with pytest.raises(TypeError):
        read.labels["book:2"] = "x"  # type: ignore[index]


async def test_foreign_keys_are_on_and_tables_are_strict(store: Store, tmp_path: Path) -> None:
    assert await store.run(lambda c: c.execute("PRAGMA foreign_keys").fetchone()[0]) == 1

    def work(conn: sqlite3.Connection) -> None:
        conn.execute(
            "INSERT INTO users (username, password_hash, role, created_at)"
            " VALUES ('x', 'h', 'user', 'not a number')"
        )

    with pytest.raises(sqlite3.IntegrityError):
        await store.run(work)


async def test_allowance_is_read_and_overwritten(store: Store) -> None:
    bob = await store.create_user("bob", "h", role="user", must_change_password=False)
    assert await store.allowance(bob.id) == ((), {})
    await store.set_allowance(bob.id, parse_grant("book:1=r"), {"book:1": "A"}, by=None)
    await store.set_allowance(bob.id, parse_grant("book:2=ru"), {"book:2": "B"}, by=None)
    entries, labels = await store.allowance(bob.id)
    assert [str(e) for e in entries] == ["book:2=ru"]
    assert labels == {"book:2": "B"}


async def test_end_session(store: Store, clock: Clock) -> None:
    bob = await store.create_user("bob", "h", role="user", must_change_password=False)
    await store.create_session(b"\x01" * 32, bob.id, "c", clock.now + 10)
    await store.end_session(b"\x01" * 32)
    assert await store.session(b"\x01" * 32) is None


async def test_every_grant_state(store: Store, clock: Clock) -> None:
    bob = await store.create_user("bob", "h", role="user", must_change_password=False)
    draft = await store.create_grant(bob.id, "a")
    assert draft.state(clock.now) == "draft"
    await store.issue_token(draft.id, b"\x01" * 32, expires_at=clock.now + 10)
    issued = await store.grant(draft.id)
    assert issued is not None
    assert issued.state(clock.now) == "issued"
    assert issued.state(clock.now + 10) == "expired"
    await store.revoke_grant(draft.id, by=None)
    revoked = await store.grant(draft.id)
    assert revoked is not None and revoked.state(clock.now) == "revoked"


async def test_audit_pages_newest_first(store: Store) -> None:
    for number in range(5):
        await store.audit(None, "login_failed", detail=str(number))
    first = await store.audit_rows(offset=0, count=2)
    second = await store.audit_rows(offset=2, count=2)
    assert [r.detail for r in first] == ["4", "3"]
    assert [r.detail for r in second] == ["2", "1"]


async def test_session_of_a_disabled_user_is_gone(store: Store, clock: Clock) -> None:
    bob = await store.create_user("bob", "h", role="user", must_change_password=False)
    await store.create_session(b"\x01" * 32, bob.id, "c", clock.now + 10)
    await store.disable_user(bob.id, by=None)
    assert await store.session(b"\x01" * 32) is None


def test_statements_on_one_line_and_triggers() -> None:
    from bookstack_mcp.accounts.migrations import _statements

    assert _statements("CREATE TABLE a(x); CREATE TABLE b(y);") == [
        "CREATE TABLE a(x);",
        "CREATE TABLE b(y);",
    ]
    trigger = "CREATE TRIGGER t AFTER INSERT ON a BEGIN SELECT 1; SELECT 2; END;"
    assert _statements(trigger + " CREATE TABLE c(z);") == [trigger, "CREATE TABLE c(z);"]


async def test_foreign_key_failures_name_the_operation(store: Store) -> None:
    def work(conn: sqlite3.Connection) -> None:
        with store.transaction(conn, "some operation"):
            conn.execute("INSERT INTO allowances (user_id, entries, updated_at) VALUES (99, '', 0)")

    with pytest.raises(StoreError, match="some operation was refused") as info:
        await store.run(work)
    assert "no such user" not in str(info.value)


async def test_unknown_actor_is_no_such_user(store: Store) -> None:
    bob = await store.create_user("bob", "h", role="user", must_change_password=False)
    with pytest.raises(StoreError, match="no such user"):
        await store.set_allowance(bob.id, (), {}, by=99)
    with pytest.raises(StoreError, match="no such user"):
        await store.audit(99, "login")


async def test_create_user_audits_in_the_same_transaction(store: Store) -> None:
    user = await store.create_user(
        "bob", "h", role="user", must_change_password=False, audited_by=(None, "user")
    )
    rows = await store.audit_rows(offset=0, count=5)
    assert [(r.action, r.target, r.detail) for r in rows] == [
        ("user_created", f"user:{user.id}", "user")
    ]
    with pytest.raises(StoreError, match="taken"):
        await store.create_user(
            "bob", "h", role="user", must_change_password=False, audited_by=(None, "user")
        )
    assert len(await store.audit_rows(offset=0, count=5)) == 1


async def test_reset_password_is_one_transaction(store: Store, clock: Clock) -> None:
    bob = await store.create_user("bob", "h", role="user", must_change_password=True)
    await store.create_session(b"\x01" * 32, bob.id, "c", clock.now + 10)
    await store.reset_password(bob.id, "new-hash", by=None)
    changed = await store.user(bob.id)
    assert changed is not None and changed.password_hash == "new-hash"  # noqa: S105
    assert not changed.must_change_password
    assert await store.session(b"\x01" * 32) is None
    rows = await store.audit_rows(offset=0, count=5)
    assert [(r.action, r.target) for r in rows] == [("password_reset", f"user:{bob.id}")]
    with pytest.raises(StoreError, match="no such user"):
        await store.reset_password(99, "x", by=None)
    assert len(await store.audit_rows(offset=0, count=5)) == 1


async def test_touch_grant_sets_last_used_only(store: Store, clock: Clock) -> None:
    bob = await store.create_user("bob", "h", role="user", must_change_password=False)
    grant = await store.create_grant(bob.id, "laptop")
    await store.issue_token(grant.id, b"\x08" * 32, expires_at=clock.now + 60)
    before = await store.grant(grant.id)
    clock.now += 5
    await store.touch_grant(grant.id)
    after = await store.grant(grant.id)
    assert before is not None and after is not None
    assert after.last_used_at == clock.now
    assert after.updated_at == before.updated_at
    await store.revoke_grant(grant.id, by=None)
    clock.now += 5
    await store.touch_grant(grant.id)  # a revoked grant keeps its last use
    revoked = await store.grant(grant.id)
    assert revoked is not None and revoked.last_used_at == after.last_used_at


async def test_every_grant_change_raises_its_version_and_a_use_does_not(store: Store) -> None:
    user = await store.create_user("bob", "h", role="user", must_change_password=False)
    grant = await store.create_grant(user.id, "g")
    assert grant.version == 1
    assert await store.set_grant_entries(grant.id, parse_grant("book:1=r"), {}, version=1) == 2
    assert await store.issue_token(grant.id, b"x" * 32, expires_at=store.now() + 60) == 3
    await store.touch_grant(grant.id)
    await store.revoke_grant(grant.id, by=user.id)
    revoked = await store.grant(grant.id)
    assert revoked is not None and revoked.version == 4


async def test_a_stale_version_changes_nothing(store: Store) -> None:
    user = await store.create_user("bob", "h", role="user", must_change_password=False)
    grant = await store.create_grant(user.id, "g")
    await store.set_grant_entries(grant.id, parse_grant("book:1=r"), {}, version=1)
    with pytest.raises(GrantChanged):
        await store.set_grant_entries(grant.id, parse_grant("book:2=r"), {}, version=1)
    with pytest.raises(GrantChanged):
        await store.issue_token(grant.id, b"x" * 32, expires_at=store.now() + 60, version=1)
    kept = await store.grant(grant.id)
    assert kept is not None and [str(e) for e in kept.entries] == ["book:1=r"]
    assert kept.issued_at is None


async def test_the_store_holds_the_grant_limits(store: Store) -> None:
    user = await store.create_user("bob", "h", role="user", must_change_password=False)
    for n in range(MAX_OPEN_GRANTS):
        await store.create_grant(user.id, f"g{n}")
    with pytest.raises(LimitReached):
        await store.create_grant(user.id, "one more")
    too_many = parse_grant(",".join(f"page:{n}=r" for n in range(1, MAX_ENTRIES + 2)))
    with pytest.raises(LimitReached):
        await store.set_grant_entries(1, too_many, {})
    await store.revoke_grant(1, by=user.id)
    assert (await store.create_grant(user.id, "now")).name == "now"


async def test_migration_2_gives_old_grants_a_version(tmp_path: Path) -> None:
    path = tmp_path / "old.sqlite3"
    conn = sqlite3.connect(path)
    for statement in MIGRATIONS[0].split(";"):
        if statement.strip():
            conn.execute(statement)
    conn.execute("PRAGMA user_version = 1")
    conn.execute(
        "INSERT INTO users (username, password_hash, role, created_at) VALUES ('b', 'h', 'user', 0)"
    )
    conn.execute(
        "INSERT INTO grants (owner_id, name, created_at, updated_at) VALUES (1, 'g', 0, 0)"
    )
    conn.commit()
    conn.close()
    os.chmod(path, 0o600)
    store = await Store.open(path)
    try:
        grant = await store.grant(1)
        assert grant is not None and grant.version == 1
    finally:
        await store.close()


async def test_migration_4_keeps_accounts_and_tokens_and_takes_connections(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "old.sqlite3"
    with monkeypatch.context() as old:
        old.setattr("bookstack_mcp.accounts.migrations.MIGRATIONS", MIGRATIONS[:3])
        store = await Store.open(path)
        assert store.schema_version == 3
        user = await store.create_user("alice", "h", role="admin", must_change_password=False)
        grant = await store.create_grant(user.id, "laptop")
        await store.set_grant_entries(grant.id, parse_grant("book:1=r"), {})
        await store.issue_token(grant.id, b"t" * 32, expires_at=store.now() + 3600)
        await store.close()
    store = await Store.open(path)
    try:
        assert store.schema_version == 4
        active = await store.active_grant(b"t" * 32)
        assert active is not None and active.grant_id == grant.id
        connections = Connections(store)
        client = await connections.register_client("c", ["http://localhost:1/cb"])
        challenge = base64.urlsafe_b64encode(hashlib.sha256(b"v" * 43).digest())
        code = await connections.new_code(
            client_id=client.id,
            grant_id=grant.id,
            owner_id=user.id,
            redirect_uri="http://localhost:1/cb",
            challenge=challenge.rstrip(b"=").decode(),
        )
        pair = await connections.exchange_code(
            code, client_id=client.id, redirect_uri="http://localhost:1/cb", verifier="v" * 43
        )
        assert pair.grant_id == grant.id
    finally:
        await store.close()


async def test_the_last_enabled_admin_cannot_be_disabled_or_demoted(store: Store) -> None:
    alice = await store.create_user("alice", "h", role="admin", must_change_password=False)
    with pytest.raises(LastAdmin):
        await store.disable_user(alice.id, by=alice.id)
    with pytest.raises(LastAdmin):
        await store.set_role(alice.id, "user", by=alice.id)
    kept = await store.user(alice.id)
    assert kept is not None and kept.role == "admin" and not kept.disabled
    assert await store.audit_rows(offset=0, count=5) == []
    carol = await store.create_user("carol", "h", role="admin", must_change_password=False)
    await store.disable_user(carol.id, by=alice.id)
    with pytest.raises(LastAdmin):  # a disabled admin does not count
        await store.set_role(alice.id, "user", by=alice.id)
    await store.enable_user(carol.id, by=alice.id)
    await store.set_role(alice.id, "user", by=carol.id)
    with pytest.raises(LastAdmin):
        await store.disable_user(carol.id, by=carol.id)
    demoted = await store.user(alice.id)
    assert demoted is not None and demoted.role == "user"


async def test_user_changes_are_audited_in_their_transaction(store: Store) -> None:
    alice = await store.create_user("alice", "h", role="admin", must_change_password=False)
    bob = await store.create_user("bob", "h", role="user", must_change_password=False)
    for name in ("a", "b"):
        await store.create_grant(bob.id, name)
    await store.set_role(bob.id, "admin", by=alice.id)
    await store.set_role(bob.id, "user", by=alice.id)
    assert await store.disable_user(bob.id, by=alice.id) == 2
    await store.enable_user(bob.id, by=alice.id)
    await store.set_allowance(bob.id, parse_grant("book:1=r,page:4="), {}, by=alice.id)
    rows = await store.audit_rows(offset=0, count=10)
    target = f"user:{bob.id}"
    assert [(r.actor_id, r.action, r.target, r.detail) for r in reversed(rows)] == [
        (alice.id, "role_changed", target, "admin"),
        (alice.id, "role_changed", target, "user"),
        (alice.id, "user_disabled", target, "2 grants revoked"),
        (alice.id, "user_enabled", target, ""),
        (alice.id, "allowance_set", target, "book:1=r,page:4="),
    ]
    with pytest.raises(StoreError, match="no such user"):
        await store.disable_user(99, by=alice.id)
    with pytest.raises(StoreError, match="no such user"):
        await store.set_role(99, "user", by=alice.id)


async def test_allowances_have_versions(store: Store) -> None:
    bob = await store.create_user("bob", "h", role="user", must_change_password=False)
    none = await store.allowance_record(bob.id)
    assert (none.entries, dict(none.labels), none.version) == ((), {}, 0)
    await store.set_allowance(bob.id, parse_grant("book:1=r"), {"book:1": "A"}, by=None, version=0)
    first = await store.allowance_record(bob.id)
    assert first.version == 1 and dict(first.labels) == {"book:1": "A"}
    with pytest.raises(AllowanceChanged):
        await store.set_allowance(bob.id, (), {}, by=None, version=0)
    await store.set_allowance(bob.id, (), {}, by=None, version=1)
    assert (await store.allowance_record(bob.id)).version == 2
    await store.set_allowance(bob.id, parse_grant("book:2=r"), {}, by=None)  # no check
    assert (await store.allowance_record(bob.id)).version == 3
    many = parse_grant(",".join(f"book:{n}=r" for n in range(1, MAX_ENTRIES + 2)))
    with pytest.raises(LimitReached):
        await store.set_allowance(bob.id, many, {}, by=None)


async def test_a_reset_may_force_a_password_change(store: Store) -> None:
    bob = await store.create_user("bob", "h", role="user", must_change_password=False)
    await store.reset_password(bob.id, "new-hash", by=None, must_change_password=True)
    changed = await store.user(bob.id)
    assert changed is not None and changed.must_change_password


async def _actors(store: Store) -> tuple[int, int, int]:
    """An enabled admin, a demoted one (a user now) and a disabled admin."""
    root = await store.create_user("root", "h", role="admin", must_change_password=False)
    demoted = await store.create_user("dee", "h", role="admin", must_change_password=False)
    disabled = await store.create_user("dis", "h", role="admin", must_change_password=False)
    await store.set_role(demoted.id, "user", by=root.id)
    await store.disable_user(disabled.id, by=root.id)
    return root.id, demoted.id, disabled.id


async def test_every_admin_change_needs_an_enabled_admin(store: Store) -> None:
    root, demoted, disabled = await _actors(store)
    bob = await store.create_user("bob", "h", role="user", must_change_password=False)
    before = len(await store.audit_rows(offset=0, count=100))
    for actor in (demoted, disabled):
        changes = [
            store.disable_user(bob.id, by=actor),
            store.enable_user(bob.id, by=actor),
            store.set_role(bob.id, "admin", by=actor),
            store.reset_password(bob.id, "x", by=actor, must_change_password=True),
            store.set_allowance(bob.id, parse_grant("book:1=r"), {}, by=actor),
            store.create_user(
                f"new{actor}",
                "h",
                role="admin",
                must_change_password=True,
                audited_by=(actor, "admin"),
            ),
        ]
        for change in changes:
            with pytest.raises(NotAdmin):
                await change
    kept = await store.user(bob.id)
    assert kept is not None and kept.role == "user" and not kept.disabled
    assert kept.password_hash == "h" and not kept.must_change_password  # noqa: S105
    assert await store.allowance(bob.id) == ((), {})
    assert [u.username for u in await store.users()] == ["root", "dee", "dis", "bob"]
    assert len(await store.audit_rows(offset=0, count=100)) == before
    await store.set_role(bob.id, "admin", by=root)  # an enabled admin still may
    await store.set_role(bob.id, "user", by=None)  # and the CLI


async def test_revoking_anothers_grant_needs_an_enabled_admin(store: Store) -> None:
    root, demoted, disabled = await _actors(store)
    bob = await store.create_user("bob", "h", role="user", must_change_password=False)
    grant = await store.create_grant(bob.id, "laptop")
    for actor in (demoted, disabled):
        with pytest.raises(NotAdmin):
            await store.revoke_grant(grant.id, by=actor)
    kept = await store.grant(grant.id)
    assert kept is not None and kept.revoked_at is None
    assert await store.revoke_grant(grant.id, by=root)
    own = await store.create_grant(bob.id, "own")
    assert await store.revoke_grant(own.id, by=bob.id)  # an owner revokes their own


async def test_inspect_store_leaves_the_directory_unchanged(tmp_path: Path) -> None:
    from bookstack_mcp.accounts.store import inspect_store

    path = tmp_path / "store.sqlite3"
    store = await Store.open(path)
    await store.create_user("bob", "h", role="user", must_change_password=False)
    await store.close()
    for side in tmp_path.glob("store.sqlite3-*"):
        side.unlink()
    before = sorted(p.name for p in tmp_path.iterdir())
    found = inspect_store(path)
    assert found.state == "current" and found.users == 1
    assert sorted(p.name for p in tmp_path.iterdir()) == before


async def test_grant_changes_write_their_audit_row_in_the_same_transaction(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    bob = await store.create_user("bob", "h", role="user", must_change_password=False)
    grant = await store.create_grant(bob.id, "g", audited=True)
    entries = parse_grant("book:1=r")
    await store.set_grant_entries(grant.id, entries, {}, audited_by=bob.id)
    await store.issue_token(grant.id, b"t" * 32, expires_at=1_900_000_000, audited_by=bob.id)
    await store.issue_token(
        grant.id, b"u" * 32, expires_at=1_900_000_000, audited_by=bob.id, rotated=True
    )
    assert await store.revoke_grant(grant.id, by=bob.id, audited=True)
    assert not await store.revoke_grant(grant.id, by=bob.id, audited=True)
    rows = await store.audit_rows(offset=0, count=20)
    assert [(r.action, r.target, r.detail) for r in reversed(rows)][-5:] == [
        ("grant_created", f"grant:{grant.id}", ""),
        ("grant_updated", f"grant:{grant.id}", "book:1=r"),
        ("grant_issued", f"grant:{grant.id}", "book:1=r"),
        ("grant_rotated", f"grant:{grant.id}", "book:1=r"),
        ("grant_revoked", f"grant:{grant.id}", ""),
    ]

    def failing(*args: object, **kwargs: object) -> None:
        raise sqlite3.OperationalError("audit insert failed")

    carol = await store.create_user("carol", "h", role="user", must_change_password=False)
    open_grant = await store.create_grant(carol.id, "h")
    await store.set_grant_entries(open_grant.id, entries, {})
    before = await store.grant(open_grant.id)
    monkeypatch.setattr(Store, "audit_in", staticmethod(failing))
    with pytest.raises(sqlite3.OperationalError):
        await store.create_grant(carol.id, "i", audited=True)
    with pytest.raises(sqlite3.OperationalError):
        await store.set_grant_entries(open_grant.id, (), {}, audited_by=carol.id)
    with pytest.raises(sqlite3.OperationalError):
        await store.issue_token(open_grant.id, b"v" * 32, expires_at=1, audited_by=carol.id)
    with pytest.raises(sqlite3.OperationalError):
        await store.revoke_grant(open_grant.id, by=carol.id, audited=True)
    assert await store.grant(open_grant.id) == before
    assert len(await store.grants_of(carol.id)) == 1
