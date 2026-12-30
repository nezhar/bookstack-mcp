"""The consent page of the built-in OAuth server: an MCP client sent the signed-in user here
to connect. They pick one of their own grants and approve, or deny.

The client's name is what it called itself, so the page also shows where the answer goes.
Nothing is sent to the client before the user decides. The answer is a redirect to another
origin, which this page's `form-action` therefore names, on top of the UI's policy."""

from __future__ import annotations

from typing import TYPE_CHECKING
from urllib.parse import parse_qsl

from starlette.requests import Request
from starlette.responses import Response

from bookstack_mcp.accounts.connections import InvalidGrant
from bookstack_mcp.accounts.store import Grant
from bookstack_mcp.oauth import (
    AUTHORIZE_PATH,
    AuthorizeProblem,
    AuthorizeRequest,
    answer_url,
    parse_authorize,
    redirect_origin,
)
from bookstack_mcp.ui.security import (
    SECURITY_HEADERS,
    Endpoint,
    Signed,
    error_page,
    guarded,
    note_grant,
    outcome,
    redirect,
    render,
)

if TYPE_CHECKING:
    from bookstack_mcp.ui.app import Ui

__all__ = ["routes"]

_CSP = "Content-Security-Policy"


async def _usable(ui: Ui, signed: Signed) -> list[Grant]:
    """The user's grants a client can be connected to: not revoked, and giving something."""
    grants = await ui.store.grants_of(signed.user.id)
    return [
        grant
        for grant in reversed(grants)
        if grant.revoked_at is None and any(entry.rights for entry in grant.entries)
    ]


async def _page(
    ui: Ui, signed: Signed, asked: AuthorizeRequest, *, message: str | None = None
) -> Response:
    origin = redirect_origin(asked.redirect_uri) or ""
    response = render(
        ui,
        "authorize.html",
        signed=signed,
        title="Connect a client",
        client=asked.client.name,
        origin=origin,
        local=origin.startswith("http://"),
        fields=asked.fields,
        grants=await _usable(ui, signed),
        message=message,
    )
    response.headers[_CSP] = SECURITY_HEADERS[_CSP].replace(
        "form-action 'self'", f"form-action 'self' {origin}"
    )
    return response


async def _authorize(ui: Ui, request: Request, signed: Signed) -> Response:
    post = request.method == "POST"
    pairs = [] if post else parse_qsl(request.url.query, keep_blank_values=True)
    params = dict(signed.form) if post else dict(pairs)
    try:
        if len(params) != len(pairs) and not post:
            raise AuthorizeProblem("The client's sign-in request names a parameter twice.")
        asked = await parse_authorize(params, ui.connections, ui.settings)
    except AuthorizeProblem as problem:
        outcome(request, "refused")
        return error_page(ui, 400, str(problem), signed=signed)
    if not post:
        return await _page(ui, signed, asked)
    if signed.form.get("decision") != "approve":
        outcome(request, "refused")
        return redirect(answer_url(asked, ui.settings, error="access_denied"))
    chosen = signed.form.get("grant", "")
    grant = next((g for g in await _usable(ui, signed) if str(g.id) == chosen), None)
    if grant is None:
        return await _page(ui, signed, asked, message="Pick one of your grants.")
    note_grant(request, grant.id)
    try:
        code = await ui.connections.new_code(
            client_id=asked.client.id,
            grant_id=grant.id,
            owner_id=signed.user.id,
            redirect_uri=asked.redirect_uri,
            challenge=asked.challenge,
        )
    except InvalidGrant:  # revoked meanwhile
        return await _page(ui, signed, asked, message="That grant was revoked meanwhile.")
    return redirect(answer_url(asked, ui.settings, code=code))


def routes(ui: Ui) -> list[tuple[str, list[str], Endpoint]]:
    async def authorize(request: Request, signed: Signed) -> Response:
        return await _authorize(ui, request, signed)

    return [(AUTHORIZE_PATH, ["GET", "POST"], guarded(ui, authorize, action="authorize"))]
