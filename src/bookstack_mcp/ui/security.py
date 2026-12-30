"""The web UI's protections: response headers, cookies, the Origin and CSRF checks, form
limits, and the wrappers every view runs through (`run`, `guarded`).

Never log a password, cookie, CSRF token, session id or form value: a UI log line carries
`action`, `user_id`, `grant_id`, `outcome` and `status` only."""

from __future__ import annotations

import hmac
import logging
import re
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal
from urllib.parse import parse_qsl, urlencode, urlsplit

from starlette.datastructures import MutableHeaders
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response

from bookstack_mcp.accounts.store import NotAdmin, Session, User
from bookstack_mcp.config import Settings
from bookstack_mcp.oauth import AUTHORIZE_PATH
from bookstack_mcp.ui import sessions

if TYPE_CHECKING:
    from bookstack_mcp.ui.app import Ui

__all__ = [
    "LOGIN_PATH",
    "LOGOUT_PATH",
    "MAX_FIELD_BYTES",
    "MAX_FORM_BYTES",
    "MAX_FORM_FIELDS",
    "NOT_ADMIN_NOW",
    "PASSWORD_PATH",
    "SECURITY_HEADERS",
    "Signed",
    "UiHeaders",
    "check_origin",
    "clear_cookie",
    "error_page",
    "guarded",
    "not_found",
    "note_grant",
    "outcome",
    "parse_id",
    "public_origin",
    "read_form",
    "redirect",
    "refuse_origin",
    "render",
    "run",
    "same_token",
    "secure_cookies",
    "set_cookie",
]

logger = logging.getLogger(__name__)

_PREFIX = "/admin"
LOGIN_PATH = f"{_PREFIX}/login"
LOGOUT_PATH = f"{_PREFIX}/logout"
PASSWORD_PATH = f"{_PREFIX}/password"

SECURITY_HEADERS: Mapping[str, str] = {
    # No script at all; styles only from the stylesheet; forms post only here; no framing.
    "Content-Security-Policy": (
        "default-src 'none'; style-src 'self'; img-src 'self'; form-action 'self'; "
        "frame-ancestors 'none'; base-uri 'none'"
    ),
    "X-Frame-Options": "DENY",
    "X-Content-Type-Options": "nosniff",
    # Not `no-referrer`: under it Chromium and Firefox send `Origin: null` on same-origin form
    # posts, which `check_origin` must refuse. `same-origin` sends nothing to other sites.
    "Referrer-Policy": "same-origin",
    "Cross-Origin-Opener-Policy": "same-origin",
    "Cross-Origin-Resource-Policy": "same-origin",
}
NO_STORE = "no-store"

MAX_FORM_BYTES = 256 * 1024
"""The largest form body read; a larger one is refused (413) before it is parsed."""
MAX_FORM_FIELDS = 1000
MAX_FIELD_BYTES = 64 * 1024
_FORM_TYPE = "application/x-www-form-urlencoded"

_ID = re.compile(r"[1-9][0-9]{0,17}")
"""A positive integer below 10^18, ASCII digits only."""

_MESSAGES = {
    400: "The request could not be read.",
    403: "The request was refused. Reload the page and try again.",
    404: "No such page.",
    405: "No such page.",
    413: "The form is too large.",
}

NOT_ADMIN_NOW = (
    "You are no longer an enabled admin: nothing was changed. Ask another admin if this is "
    "unexpected."
)

Outcome = Literal["ok", "refused", "failed", "throttled", "error"]


@dataclass(frozen=True)
class Signed:
    """A request with a valid session: its session, user, session id hash and (for a POST)
    the form, whose CSRF token has been checked."""

    session: Session
    user: User
    id_hash: bytes = field(repr=False)
    form: Mapping[str, str] = field(repr=False)


def secure_cookies(settings: Settings) -> bool:
    """Cookies are `Secure` unless the public URL is plain http, which `config` allows only on
    loopback."""
    return (settings.public_url or "").startswith("https://")


def set_cookie(
    response: Response, name: str, value: str, *, settings: Settings, max_age: int
) -> None:
    response.set_cookie(
        name,
        value,
        max_age=max_age,
        path=_PREFIX,
        secure=secure_cookies(settings),
        httponly=True,
        samesite="strict",
    )


def clear_cookie(response: Response, name: str, *, settings: Settings) -> None:
    response.delete_cookie(
        name, path=_PREFIX, secure=secure_cookies(settings), httponly=True, samesite="strict"
    )


def _origin(url: str) -> str | None:
    """`scheme://host:port` of an http(s) URL with nothing after the host; else `None`."""
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return None
    scheme, host = parts.scheme.lower(), parts.hostname
    if scheme not in ("http", "https") or not host or parts.username or parts.password:
        return None
    if parts.path not in ("", "/") or parts.query or parts.fragment:
        return None
    if port is None:
        port = 443 if scheme == "https" else 80
    host = f"[{host}]" if ":" in host else host
    return f"{scheme}://{host}:{port}"


def public_origin(settings: Settings) -> str | None:
    """The origin a browser sends for pages under the public URL; `None` if it has none."""
    return None if settings.public_url is None else _origin(settings.public_url)


def check_origin(request: Request, settings: Settings) -> bool:
    """Whether the request carries an `Origin` header naming the public URL's origin. Every UI
    POST needs one: FastMCP's guard lets a request without `Origin` through."""
    origin = request.headers.get("origin")
    mine = public_origin(settings)
    return bool(origin) and mine is not None and _origin(origin or "") == mine


async def read_form(request: Request) -> dict[str, str]:
    """The request's url-encoded form, first value per name. At most `MAX_FORM_BYTES` read
    (413 past it), `MAX_FORM_FIELDS` fields and `MAX_FIELD_BYTES` per field (400); any other
    content type gives an empty form, unread."""
    content_type = request.headers.get("content-type", "").split(";")[0].strip().lower()
    if content_type != _FORM_TYPE:
        return {}  # no CSRF token in it either: the caller refuses it with 403
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > MAX_FORM_BYTES:
            raise HTTPException(413)
    try:
        text = body.decode("ascii")
        pairs = parse_qsl(
            text,
            keep_blank_values=True,
            max_num_fields=MAX_FORM_FIELDS,
            encoding="utf-8",
            errors="strict",
        )
    except (UnicodeDecodeError, ValueError):
        raise HTTPException(400) from None
    form: dict[str, str] = {}
    for name, value in pairs:
        if len(name) + len(value.encode()) > MAX_FIELD_BYTES:
            raise HTTPException(400)
        form.setdefault(name, value)
    return form


def parse_id(text: str) -> int:
    """A positive id below 10^18, or 400."""
    if _ID.fullmatch(text) is None:
        raise HTTPException(400)
    return int(text)


def same_token(given: str, expected: str) -> bool:
    """Constant-time comparison; an empty token never matches."""
    if not given or not expected:
        return False
    return hmac.compare_digest(given.encode(), expected.encode())


def with_next(path: str, back: str) -> str:
    """`path`, the sign-in or password page, told to go on to the consent page with the query
    `back` afterwards; the query is only ever put after that page's own path."""
    return f"{path}?{urlencode({'next': back})}" if back else path


def detour(request: Request, path: str) -> Response:
    """To the sign-in or password page, which comes back to the consent page with its query,
    the one page a user reaches from outside."""
    asked = request.method == "GET" and request.url.path == AUTHORIZE_PATH
    return redirect(with_next(path, request.url.query if asked else ""))


def refuse_origin(ui: Ui, request: Request) -> Response:
    """The answer to a POST `check_origin` refused: 403, with the right address when the user
    opened the UI under another host name than the public URL's."""
    outcome(request, "refused")
    public = ui.settings.public_url or ""
    if request.url.hostname != urlsplit(public).hostname:
        return error_page(ui, 403, f"Open this page at {public}/admin instead.")
    return error_page(ui, 403)


def redirect(path: str) -> Response:
    return RedirectResponse(path, status_code=303)


def render(
    ui: Ui, name: str, *, signed: Signed | None, status: int = 200, **context: Any
) -> HTMLResponse:
    """Render a template with the signed-in user (or `None`) and the session's CSRF token."""
    html = ui.templates.get_template(name).render(
        user=signed.user if signed else None,
        csrf=signed.session.csrf if signed else "",
        **context,
    )
    return HTMLResponse(html, status_code=status)


def error_page(
    ui: Ui, status: int, message: str | None = None, *, signed: Signed | None = None
) -> HTMLResponse:
    text = message or _MESSAGES.get(status, "The request was refused.")
    return render(ui, "error.html", signed=signed, status=status, title="Error", message=text)


def outcome(request: Request, value: Outcome, user_id: int | None = None) -> None:
    """Set the outcome (and user) the request's log line reports."""
    request.state.ui_outcome = value
    if user_id is not None:
        request.state.ui_user_id = user_id


def note_grant(request: Request, grant_id: int) -> None:
    """Name the grant the request's log line is about."""
    request.state.ui_grant_id = grant_id


async def run(
    ui: Ui,
    request: Request,
    action: str,
    work: Callable[[], Awaitable[Response]],
    *,
    cache: str = NO_STORE,
) -> Response:
    """Run a view: HTTP errors become an error page, anything else a 500 page that says
    nothing about the cause; every response gets `SECURITY_HEADERS` and `cache`; one log line
    per request."""
    try:
        response = await work()
    except HTTPException as exc:
        response = error_page(ui, exc.status_code)
    except NotAdmin:
        # Demoted or disabled after `guarded` read the role: the store refused the change.
        outcome(request, "refused")
        response = error_page(ui, 403, NOT_ADMIN_NOW)
    except Exception as exc:
        # The type only: an exception's text may quote a form value.
        logger.error("ui request failed", extra={"action": action, "outcome": type(exc).__name__})
        outcome(request, "error")
        response = error_page(ui, 500, "Something went wrong. Try again.")
    for name, value in SECURITY_HEADERS.items():
        response.headers.setdefault(name, value)  # the consent page has a policy of its own
    response.headers["Cache-Control"] = cache
    status = response.status_code
    extra: dict[str, Any] = {
        "action": action,
        "outcome": getattr(request.state, "ui_outcome", "ok" if status < 400 else "refused"),
        "status": status,
    }
    user_id = getattr(request.state, "ui_user_id", None)
    if user_id is not None:
        extra["user_id"] = user_id
    grant_id = getattr(request.state, "ui_grant_id", None)
    if grant_id is not None:
        extra["grant_id"] = grant_id
    logger.info("ui request", extra=extra)
    return response


Endpoint = Callable[[Request], Awaitable[Response]]
View = Callable[[Request, Signed], Awaitable[Response]]


def guarded(
    ui: Ui, view: View, *, action: str, role: Literal["user", "admin"] = "user"
) -> Endpoint:
    """A view that needs a session. No session: 303 to the sign-in page. A user who must
    change their password: 303 to that page, except for it and sign-out. `role="admin"` and
    no admin: 403. A POST needs the public `Origin` and the session's CSRF token in the form
    field `csrf` (403 otherwise). The bearer token of an MCP client counts for nothing here."""

    async def endpoint(request: Request) -> Response:
        async def work() -> Response:
            post = request.method == "POST"
            if post and not check_origin(request, ui.settings):
                return refuse_origin(ui, request)
            loaded = await sessions.load(ui, request)
            if loaded is None:
                outcome(request, "refused")
                return detour(request, LOGIN_PATH)
            session, user, id_hash = loaded
            outcome(request, "ok", user.id)
            if user.must_change_password and request.url.path not in (
                PASSWORD_PATH,
                LOGOUT_PATH,
            ):
                return detour(request, PASSWORD_PATH)
            signed = Signed(session, user, id_hash, {})
            if role == "admin" and user.role != "admin":
                outcome(request, "refused")
                return error_page(ui, 403, "This page is for admins.", signed=signed)
            if post:
                form = await read_form(request)
                if not same_token(form.get("csrf", ""), session.csrf):
                    outcome(request, "refused")
                    raise HTTPException(403)
                signed = Signed(session, user, id_hash, form)
            return await view(request, signed)

        return await run(ui, request, action, work)

    return endpoint


def not_found(ui: Ui) -> Endpoint:
    async def endpoint(request: Request) -> Response:
        async def work() -> Response:
            return error_page(ui, 404)

        return await run(ui, request, "not_found", work)

    return endpoint


class UiHeaders:
    """ASGI middleware: every response under `/admin` gets `SECURITY_HEADERS`, and
    `Cache-Control: no-store` unless it set its own, including those no view makes (Starlette's
    405 for a method a route does not take). It runs inside FastMCP's Host and Origin guard,
    whose own 421 and 403 answers carry no page."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        path = scope.get("path", "") if scope["type"] == "http" else ""
        if path != _PREFIX and not path.startswith(f"{_PREFIX}/"):
            await self.app(scope, receive, send)
            return

        async def send_with_headers(message: Any) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                for name, value in SECURITY_HEADERS.items():
                    if name not in headers:
                        headers[name] = value
                if "cache-control" not in headers:
                    headers["Cache-Control"] = NO_STORE
            await send(message)

        await self.app(scope, receive, send_with_headers)
