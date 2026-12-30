"""UI sessions: a random id in the `bsmcp_session` cookie, only its SHA-256 in the store.

Never log a session id, its hash or a CSRF token."""

from __future__ import annotations

import hashlib
import re
import secrets
from typing import TYPE_CHECKING

from starlette.requests import Request

from bookstack_mcp.accounts.store import Session, User

if TYPE_CHECKING:
    from bookstack_mcp.ui.app import Ui

__all__ = ["SESSION_COOKIE", "cookie_hash", "end", "load", "start"]

SESSION_COOKIE = "bsmcp_session"
_ID = re.compile(r"[A-Za-z0-9_-]{43}")
"""`secrets.token_urlsafe(32)`: 256 bits, base64url without padding."""


def _hash(value: str) -> bytes:
    return hashlib.sha256(value.encode("ascii")).digest()


def cookie_hash(request: Request) -> bytes | None:
    """The hash of the request's session cookie, `None` without a well-formed one."""
    value = request.cookies.get(SESSION_COOKIE, "")
    return _hash(value) if _ID.fullmatch(value) else None


async def start(ui: Ui, user: User, *, password_hash: str) -> tuple[str, str] | None:
    """A new session for `user`: returns the cookie value and the session's CSRF token, or
    `None` when `password_hash`, which the sign-in was checked against, is no longer theirs."""
    cookie, csrf = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
    expires_at = ui.store.now() + ui.settings.ui_session_minutes * 60
    started = await ui.store.create_session(
        _hash(cookie), user.id, csrf, expires_at, password_hash=password_hash
    )
    return (cookie, csrf) if started else None


async def load(ui: Ui, request: Request) -> tuple[Session, User, bytes] | None:
    """The request's session, its user and the session id's hash; `None` when there is no
    session, it expired, or its user is disabled."""
    id_hash = cookie_hash(request)
    if id_hash is None:
        return None
    found = await ui.store.session(id_hash)
    return None if found is None else (*found, id_hash)


async def end(ui: Ui, request: Request) -> None:
    """Delete the request's session in the store, if it has one."""
    id_hash = cookie_hash(request)
    if id_hash is not None:
        await ui.store.end_session(id_hash)
