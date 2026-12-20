"""`bookstack-mcp admin ...`: accounts from the command line.

A password is read from the terminal prompt or the first line of stdin, never from an
argument or the environment, and never printed or logged."""

from __future__ import annotations

import argparse
import getpass
import sys
from typing import Any

from bookstack_mcp.accounts.passwords import (
    MAX_PASSWORD,
    PasswordProblem,
    check_password_policy,
    check_username,
    hash_password,
)
from bookstack_mcp.accounts.store import Store, StoreError
from bookstack_mcp.config import Settings

__all__ = ["add_admin_parser", "run_admin"]


def add_admin_parser(commands: argparse._SubParsersAction[Any]) -> None:
    admin = commands.add_parser("admin", help="manage the accounts of the web UI")
    actions = admin.add_subparsers(dest="admin_command", required=True)
    create = actions.add_parser("create", help="create a user; the password comes from a prompt")
    create.add_argument("--username", required=True)
    create.add_argument("--role", choices=["admin", "user"], default="admin")
    reset = actions.add_parser("reset-password", help="set a new password for a user")
    reset.add_argument("--username", required=True)
    actions.add_parser("list", help="list the users")


def _say(message: str) -> None:
    print(f"bookstack-mcp: {message}", file=sys.stderr)


def _read_password() -> str:
    if sys.stdin.isatty():
        first = getpass.getpass("Password: ")
        if getpass.getpass("Again: ") != first:
            raise PasswordProblem("the two passwords differ")
        return first
    raw = sys.stdin.readline(MAX_PASSWORD + 2)
    if not raw:
        raise PasswordProblem("no password on stdin")
    if len(raw) == MAX_PASSWORD + 2 and not raw.endswith("\n"):
        raise PasswordProblem(f"the password must have at most {MAX_PASSWORD} characters")
    return raw.removesuffix("\n").removesuffix("\r")


async def run_admin(args: argparse.Namespace, settings: Settings) -> int:
    """Run an admin command; returns the exit code (2 for a missing setting or store)."""
    if settings.db_path is None:
        _say("the admin commands need BOOKSTACK_MCP_DB_PATH")
        return 2
    try:
        store = await Store.open(settings.db_path)
    except StoreError as error:
        _say(str(error))
        return 2
    try:
        match args.admin_command:
            case "create":
                return await _create(store, args.username, args.role)
            case "reset-password":
                return await _reset(store, args.username)
            case _:
                for user in await store.users():
                    flag = "  disabled" if user.disabled else ""
                    print(f"{user.username}  {user.role}{flag}", file=sys.stderr)
                return 0
    except (StoreError, PasswordProblem) as error:
        _say(str(error))
        return 1
    finally:
        await store.close()


async def _create(store: Store, username: str, role: str) -> int:
    name = check_username(username)
    password = _read_password()
    check_password_policy(password, username=name)
    hashed = await hash_password(password)
    await store.create_user(
        name,
        hashed,
        role="admin" if role == "admin" else "user",
        must_change_password=False,
        audited_by=(None, role),
    )
    return 0


async def _reset(store: Store, username: str) -> int:
    user = await store.user_by_name(username.lower())
    if user is None:
        _say("no such user")
        return 1
    password = _read_password()
    check_password_policy(password, username=user.username)
    await store.reset_password(user.id, await hash_password(password), by=None)
    return 0
