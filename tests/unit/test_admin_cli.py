"""`bookstack-mcp admin ...`: accounts from the command line; passwords never from argv."""

from __future__ import annotations

import asyncio
import io
import os
from pathlib import Path

import pytest

from bookstack_mcp import __main__ as cli
from bookstack_mcp.accounts.passwords import verify_password
from bookstack_mcp.accounts.store import Store


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("BOOKSTACK_URL", "https://docs.example.com")
    monkeypatch.setenv("BOOKSTACK_TOKEN_ID", "id")
    monkeypatch.setenv("BOOKSTACK_TOKEN_SECRET", "secret")
    monkeypatch.setenv("BOOKSTACK_MCP_ENV_FILE", os.devnull)
    db = tmp_path / "store.sqlite3"
    monkeypatch.setenv("BOOKSTACK_MCP_DB_PATH", str(db))
    return db


def run(argv: list[str], stdin: str, monkeypatch: pytest.MonkeyPatch) -> int:
    monkeypatch.setattr("sys.stdin", io.StringIO(stdin))
    with pytest.raises(SystemExit) as exit_info:
        cli.main(argv)
    return int(exit_info.value.code or 0)


async def _user(db: Path, name: str):  # type: ignore[no-untyped-def]
    store = await Store.open(db)
    try:
        return await store.user_by_name(name)
    finally:
        await store.close()


def test_admin_create_reads_the_password_from_stdin(
    env: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert run(["admin", "create", "--username", "Alice"], "a long password!\n", monkeypatch) == 0
    user = asyncio.run(_user(env, "alice"))
    assert user is not None and user.role == "admin" and not user.must_change_password
    assert asyncio.run(verify_password(user.password_hash, "a long password!"))
    out = capsys.readouterr()
    assert out.out == ""
    assert "a long password!" not in out.err


def test_admin_create_refuses_a_short_password(env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert run(["admin", "create", "--username", "alice"], "short\n", monkeypatch) == 1
    assert asyncio.run(_user(env, "alice")) is None


def test_there_is_no_password_option(env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    code = run(
        ["admin", "create", "--username", "alice", "--password", "a long password!"],
        "",
        monkeypatch,
    )
    assert code == 2  # argparse refuses the unknown option


def test_admin_needs_the_db_path(env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("BOOKSTACK_MCP_DB_PATH")
    assert run(["admin", "list"], "", monkeypatch) == 2


def test_reset_password_and_list(
    env: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    run(
        ["admin", "create", "--username", "bob", "--role", "user"], "first password!\n", monkeypatch
    )
    assert (
        run(["admin", "reset-password", "--username", "bob"], "second password!\n", monkeypatch)
        == 0
    )
    user = asyncio.run(_user(env, "bob"))
    assert user is not None and asyncio.run(verify_password(user.password_hash, "second password!"))
    capsys.readouterr()
    assert run(["admin", "list"], "", monkeypatch) == 0
    assert "bob  user" in capsys.readouterr().err
    assert (
        run(["admin", "reset-password", "--username", "nobody"], "x" * 20 + "\n", monkeypatch) == 1
    )


class _Tty(io.StringIO):
    def isatty(self) -> bool:
        return True


def test_tty_prompt_mismatch_exits_1(env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import getpass

    answers = iter(["a long password!", "another password!"])
    monkeypatch.setattr(getpass, "getpass", lambda _prompt="": next(answers))
    monkeypatch.setattr("sys.stdin", _Tty())
    with pytest.raises(SystemExit) as exit_info:
        cli.main(["admin", "create", "--username", "alice"])
    assert exit_info.value.code == 1
    assert asyncio.run(_user(env, "alice")) is None


def test_duplicate_create_exits_1(
    env: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert run(["admin", "create", "--username", "alice"], "a long password!\n", monkeypatch) == 0
    capsys.readouterr()
    assert run(["admin", "create", "--username", "alice"], "a long password!\n", monkeypatch) == 1
    assert "taken" in capsys.readouterr().err


def test_crlf_is_stripped_and_empty_stdin_refused(
    env: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert run(["admin", "create", "--username", "alice"], "a long password!\r\n", monkeypatch) == 0
    user = asyncio.run(_user(env, "alice"))
    assert user is not None and asyncio.run(verify_password(user.password_hash, "a long password!"))
    capsys.readouterr()
    assert run(["admin", "create", "--username", "bob"], "", monkeypatch) == 1
    assert "no password on stdin" in capsys.readouterr().err


def test_overlong_stdin_is_refused(env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert run(["admin", "create", "--username", "alice"], "x" * 10_000 + "\n", monkeypatch) == 1
    assert asyncio.run(_user(env, "alice")) is None


def test_list_marks_disabled_users(
    env: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    run(
        ["admin", "create", "--username", "bob", "--role", "user"], "first password!\n", monkeypatch
    )

    async def disable() -> None:
        store = await Store.open(env)
        try:
            user = await store.user_by_name("bob")
            assert user is not None
            await store.disable_user(user.id, by=None)
        finally:
            await store.close()

    asyncio.run(disable())
    capsys.readouterr()
    assert run(["admin", "list"], "", monkeypatch) == 0
    assert "bob  user  disabled" in capsys.readouterr().err


def test_reset_password_ends_sessions_and_audits(
    env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run(
        ["admin", "create", "--username", "bob", "--role", "user"], "first password!\n", monkeypatch
    )

    async def session() -> None:
        store = await Store.open(env)
        try:
            user = await store.user_by_name("bob")
            assert user is not None
            await store.create_session(b"\x01" * 32, user.id, "c", store.now() + 600)
        finally:
            await store.close()

    async def after() -> tuple[bool, list[str]]:
        store = await Store.open(env)
        try:
            return (
                await store.session(b"\x01" * 32) is None,
                [r.action for r in await store.audit_rows(offset=0, count=10)],
            )
        finally:
            await store.close()

    asyncio.run(session())
    assert (
        run(["admin", "reset-password", "--username", "bob"], "second password!\n", monkeypatch)
        == 0
    )
    ended, actions = asyncio.run(after())
    assert ended
    assert actions == ["password_reset", "user_created"]
