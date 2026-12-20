"""Sign-in, sign-out, the password change, the stylesheet and the landing redirects.

Sign-in fails with one message whatever the reason (unknown name, wrong password, disabled
user, too many attempts), and unknown names are checked against a dummy hash. The sign-in
form carries a double-submit token (cookie `bsmcp_login` and form field `login`), since there is
no session yet to hold a CSRF token. Never log a user name, password or any token."""

from __future__ import annotations

import secrets
from importlib import resources
from typing import TYPE_CHECKING

from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import Response

from bookstack_mcp.accounts.passwords import (
    PasswordProblem,
    check_password_policy,
    check_username,
    hash_password,
    needs_rehash,
    verify_password,
)
from bookstack_mcp.accounts.store import User
from bookstack_mcp.ui import sessions
from bookstack_mcp.ui.security import (
    LOGIN_PATH,
    LOGOUT_PATH,
    PASSWORD_PATH,
    Endpoint,
    Signed,
    check_origin,
    clear_cookie,
    guarded,
    outcome,
    read_form,
    redirect,
    render,
    run,
    same_token,
    set_cookie,
)

if TYPE_CHECKING:
    from bookstack_mcp.ui.app import Ui

__all__ = ["LOGIN_COOKIE", "SIGN_IN_FAILED", "routes"]

LOGIN_COOKIE = "bsmcp_login"
LOGIN_COOKIE_S = 600
SIGN_IN_FAILED = "Sign-in failed."
HOME_PATH = "/admin/grants"
STATIC_CACHE = "max-age=3600"


def _sentence(text: str) -> str:
    return f"{text[:1].upper()}{text[1:]}."


def _address(request: Request) -> str:
    """The client's address as uvicorn gives it (it applies `X-Forwarded-For` only from
    `FORWARDED_ALLOW_IPS`)."""
    return request.client.host if request.client else "unknown"


async def _login_form(ui: Ui, *, status: int = 200, message: str | None = None) -> Response:
    """The sign-in page with a fresh double-submit token in the form and the cookie."""
    token = secrets.token_urlsafe(32)
    response = render(
        ui,
        "login.html",
        signed=None,
        status=status,
        title="Sign in",
        login=token,
        message=message,
        no_admin=await ui.store.enabled_admins() == 0,
    )
    set_cookie(response, LOGIN_COOKIE, token, settings=ui.settings, max_age=LOGIN_COOKIE_S)
    return response


async def _sign_in(ui: Ui, request: Request) -> Response:
    if not check_origin(request, ui.settings):
        raise HTTPException(403)
    form = await read_form(request)
    if not same_token(form.get("login", ""), request.cookies.get(LOGIN_COOKIE, "")):
        raise HTTPException(403)
    name, password = form.get("username", ""), form.get("password", "")
    address = _address(request)
    try:
        canonical: str | None = check_username(name)
    except PasswordProblem:
        canonical = None  # counts as unknown
    key = canonical or name
    if ui.throttle.blocked(key, address):
        outcome(request, "throttled")
        return await _login_form(ui, message=SIGN_IN_FAILED)
    user = await ui.store.user_by_name(canonical) if canonical else None
    usable = user is not None and not user.disabled
    ok = await verify_password(user.password_hash if user and usable else None, password)
    if not ok or user is None:
        ui.throttle.failed(key, address)
        outcome(request, "failed", user.id if user else None)
        await ui.store.audit(None, "login_failed", f"user:{user.id}" if user else "")
        return await _login_form(ui, message=SIGN_IN_FAILED)
    ui.throttle.succeeded(key)
    outcome(request, "ok", user.id)
    if needs_rehash(user.password_hash):
        await ui.store.set_password(
            user.id,
            await hash_password(password),
            must_change_password=user.must_change_password,
        )
    await sessions.end(ui, request)  # a new session id at every sign-in
    cookie, _csrf = await sessions.start(ui, user)
    await ui.store.audit(user.id, "login", f"user:{user.id}")
    response = redirect(PASSWORD_PATH if user.must_change_password else HOME_PATH)
    max_age = ui.settings.ui_session_minutes * 60
    set_cookie(response, sessions.SESSION_COOKIE, cookie, settings=ui.settings, max_age=max_age)
    clear_cookie(response, LOGIN_COOKIE, settings=ui.settings)
    return response


async def _password_form(ui: Ui, signed: Signed, *, message: str | None = None) -> Response:
    return render(
        ui,
        "password.html",
        signed=signed,
        title="Change password",
        forced=signed.user.must_change_password,
        message=message,
    )


async def _change_password(ui: Ui, request: Request, signed: Signed) -> Response:
    user: User = signed.user
    form = signed.form
    current, new, again = form.get("current", ""), form.get("new", ""), form.get("again", "")
    address = _address(request)
    if ui.throttle.blocked(user.username, address):
        outcome(request, "throttled")
        return await _password_form(ui, signed, message="Too many failed attempts. Try later.")
    if not await verify_password(user.password_hash, current):
        ui.throttle.failed(user.username, address)
        outcome(request, "failed")
        return await _password_form(ui, signed, message="The current password is wrong.")
    if new != again:
        return await _password_form(ui, signed, message="The new passwords do not match.")
    try:
        check_password_policy(new, username=user.username)
    except PasswordProblem as problem:
        return await _password_form(ui, signed, message=_sentence(str(problem)))
    if await verify_password(user.password_hash, new):
        return await _password_form(
            ui, signed, message="The new password must differ from the current one."
        )
    await ui.store.set_password(user.id, await hash_password(new), must_change_password=False)
    await ui.store.end_sessions(user.id, keep=signed.id_hash)
    await ui.store.audit(user.id, "password_changed", f"user:{user.id}")
    return redirect(HOME_PATH)


def routes(ui: Ui) -> list[tuple[str, list[str], Endpoint]]:
    css = (resources.files("bookstack_mcp.ui") / "static" / "ui.css").read_bytes()

    async def login_page(request: Request) -> Response:
        return await run(ui, request, "login_page", lambda: _login_form(ui))

    async def login(request: Request) -> Response:
        return await run(ui, request, "login", lambda: _sign_in(ui, request))

    async def logout(request: Request, signed: Signed) -> Response:
        await ui.store.end_session(signed.id_hash)
        await ui.store.audit(signed.user.id, "logout", f"user:{signed.user.id}")
        response = redirect(LOGIN_PATH)
        clear_cookie(response, sessions.SESSION_COOKIE, settings=ui.settings)
        return response

    async def password(request: Request, signed: Signed) -> Response:
        if request.method == "POST":
            return await _change_password(ui, request, signed)
        return await _password_form(ui, signed)

    async def grants(request: Request, signed: Signed) -> Response:
        return render(ui, "grants.html", signed=signed, title="My grants")

    async def home(request: Request) -> Response:
        async def work() -> Response:
            return redirect(HOME_PATH)

        return await run(ui, request, "home", work)

    async def stylesheet(request: Request) -> Response:
        async def work() -> Response:
            return Response(css, media_type="text/css")

        return await run(ui, request, "stylesheet", work, cache=STATIC_CACHE)

    return [
        (LOGIN_PATH, ["GET"], login_page),
        (LOGIN_PATH, ["POST"], login),
        (LOGOUT_PATH, ["POST"], guarded(ui, logout, action="logout")),
        (PASSWORD_PATH, ["GET", "POST"], guarded(ui, password, action="password")),
        (HOME_PATH, ["GET"], guarded(ui, grants, action="grants")),
        ("/admin", ["GET"], home),
        ("/admin/", ["GET"], home),
        ("/admin/static/ui.css", ["GET"], stylesheet),
    ]
