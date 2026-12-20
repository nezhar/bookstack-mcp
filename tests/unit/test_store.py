"""The accounts store: file creation and mode, migrations, and every query."""

from __future__ import annotations

import os
import sqlite3
import stat
from collections.abc import AsyncIterator
from pathlib import Path

import pytest

from bookstack_mcp.accounts.migrations import MIGRATIONS
from bookstack_mcp.accounts.store import Store, StoreError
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
    await store.set_password(bob.id, "hash-b2", must_change_password=False)
    changed = await store.user(bob.id)
    assert changed is not None and changed.password_hash == "hash-b2"  # noqa: S105
    assert not changed.must_change_password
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


async def test_sessions_expire(store: Store, clock: Clock) -> None:
    bob = await store.create_user("bob", "h", role="user", must_change_password=False)
    await store.create_session(b"\x09" * 32, bob.id, "csrf-1", clock.now + 10)
    await store.create_session(b"\x0a" * 32, bob.id, "csrf-2", clock.now + 10)
    found = await store.session(b"\x09" * 32)
    assert found is not None and found[0].csrf == "csrf-1" and found[1].id == bob.id
    await store.end_sessions(bob.id, keep=b"\x09" * 32)
    assert await store.session(b"\x0a" * 32) is None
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
