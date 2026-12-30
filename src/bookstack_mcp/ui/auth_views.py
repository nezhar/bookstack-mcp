"""Sign-in, sign-out, the password change, the stylesheet and the landing redirects.

Sign-in fails with one message whatever the reason (unknown name, wrong password, disabled
user, too many attempts), and unknown names are checked against a dummy hash. The sign-in
form carries a double-submit token (cookie `bsmcp_login` and form field `login`), since there is
no session yet to hold a CSRF token. Never log a user name, password or any token."""

from __future__ import annotations

import secrets
from typing import TYPE_CHECKING
from urllib.parse import parse_qsl, urlencode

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
from bookstack_mcp.oauth import AUTHORIZE_PATH
from bookstack_mcp.ui import sessions
from bookstack_mcp.ui.app import stylesheet_bytes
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
    refuse_origin,
    render,
    run,
    same_token,
    set_cookie,
    with_next,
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


_NEXT_MAX = 16_000


def _next(query: str) -> str:
    """The consent page's query to come back to, rebuilt; empty for none or an odd one."""
    if len(query) > _NEXT_MAX:
        return ""
    try:
        return urlencode(parse_qsl(query, keep_blank_values=True, max_num_fields=20))
    except ValueError:
        return ""


def _onward(ui: Ui, back: str) -> str:
    """Where a user goes once signed in with a password of their own: the consent page with
    the query `back`, or their grants."""
    return f"{AUTHORIZE_PATH}?{back}" if back and ui.oauth else HOME_PATH


async def _login_form(
    ui: Ui, *, status: int = 200, message: str | None = None, back: str = ""
) -> Response:
    """The sign-in page with a fresh double-submit token in the form and the cookie. `back` is
    the query of the consent page to go on to."""
    token = secrets.token_urlsafe(32)
    response = render(
        ui,
        "login.html",
        signed=None,
        status=status,
        title="Sign in",
        login=token,
        next=back,
        message=message,
        no_admin=await ui.store.enabled_admins() == 0,
    )
    set_cookie(response, LOGIN_COOKIE, token, settings=ui.settings, max_age=LOGIN_COOKIE_S)
    return response


async def _sign_in(ui: Ui, request: Request) -> Response:
    if not check_origin(request, ui.settings):
        return refuse_origin(ui, request)
    form = await read_form(request)
    if not same_token(form.get("login", ""), request.cookies.get(LOGIN_COOKIE, "")):
        raise HTTPException(403)
    back = _next(form.get("next", ""))
    name, password = form.get("username", ""), form.get("password", "")
    address = _address(request)
    try:
        canonical: str | None = check_username(name)
    except PasswordProblem:
        canonical = None  # counts as unknown
    key = canonical or name
    # Counted before the first await, so attempts running at once cannot all pass the limit.
    if not ui.throttle.reserve(key, address):
        outcome(request, "throttled")
        return await _login_form(ui, message=SIGN_IN_FAILED, back=back)
    user = await ui.store.user_by_name(canonical) if canonical else None
    usable = user is not None and not user.disabled
    ok = await verify_password(user.password_hash if user and usable else None, password)

    async def failed() -> Response:
        outcome(request, "failed", user.id if user else None)
        await ui.store.audit(None, "login_failed", f"user:{user.id}" if user else "")
        return await _login_form(ui, message=SIGN_IN_FAILED, back=back)

    if not ok or user is None:
        return await failed()
    checked = user.password_hash
    if needs_rehash(checked):
        renewed = await hash_password(password)
        if await ui.store.renew_hash(user.id, renewed, was=checked):
            checked = renewed
    started = await sessions.start(ui, user, password_hash=checked)
    if started is None:  # the password was reset, or the user disabled, meanwhile
        return await failed()
    cookie, _csrf = started
    ui.throttle.release(key, address)
    outcome(request, "ok", user.id)
    await sessions.end(ui, request)  # a new session id at every sign-in
    await ui.store.audit(user.id, "login", f"user:{user.id}")
    forced = user.must_change_password
    response = redirect(with_next(PASSWORD_PATH, back) if forced else _onward(ui, back))
    max_age = ui.settings.ui_session_minutes * 60
    set_cookie(response, sessions.SESSION_COOKIE, cookie, settings=ui.settings, max_age=max_age)
    clear_cookie(response, LOGIN_COOKIE, settings=ui.settings)
    return response


async def _password_form(
    ui: Ui, signed: Signed, *, back: str, message: str | None = None
) -> Response:
    """The password page. `back` is the query of the consent page to go on to."""
    return render(
        ui,
        "password.html",
        signed=signed,
        title="Change password",
        forced=signed.user.must_change_password,
        next=back,
        message=message,
    )


async def _change_password(ui: Ui, request: Request, signed: Signed) -> Response:
    user: User = signed.user
    form = signed.form
    current, new, again = form.get("current", ""), form.get("new", ""), form.get("again", "")
    back = _next(form.get("next", ""))
    address = _address(request)
    if not ui.throttle.reserve(user.username, address):
        outcome(request, "throttled")
        return await _password_form(
            ui, signed, back=back, message="Too many failed attempts. Try later."
        )
    if not await verify_password(user.password_hash, current):
        outcome(request, "failed")
        return await _password_form(ui, signed, back=back, message="The current password is wrong.")
    ui.throttle.release(user.username, address)
    if new != again:
        return await _password_form(
            ui, signed, back=back, message="The new passwords do not match."
        )
    try:
        check_password_policy(new, username=user.username)
    except PasswordProblem as problem:
        return await _password_form(ui, signed, back=back, message=_sentence(str(problem)))
    if await verify_password(user.password_hash, new):
        return await _password_form(
            ui, signed, back=back, message="The new password must differ from the current one."
        )
    changed = await ui.store.change_password(
        user.id, await hash_password(new), was=user.password_hash, session=signed.id_hash
    )
    if not changed:  # an admin reset it, or it was changed elsewhere, meanwhile
        outcome(request, "refused")
        return redirect(with_next(LOGIN_PATH, back))
    return redirect(_onward(ui, back))


def routes(ui: Ui) -> list[tuple[str, list[str], Endpoint]]:
    css = stylesheet_bytes()

    async def login_page(request: Request) -> Response:
        back = _next(request.query_params.get("next", ""))
        return await run(ui, request, "login_page", lambda: _login_form(ui, back=back))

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
        back = _next(request.query_params.get("next", ""))
        return await _password_form(ui, signed, back=back)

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
        ("/admin", ["GET"], home),
        ("/admin/", ["GET"], home),
        ("/admin/static/ui.css", ["GET"], stylesheet),
    ]
