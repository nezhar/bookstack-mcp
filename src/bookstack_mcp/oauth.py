"""The built-in OAuth 2.1 authorization server, for a server without Keycloak.

An MCP client registers itself (`POST /oauth/register`, RFC 7591), sends the user's browser to
`/admin/authorize` (`ui.authorize_views`: sign in to the web UI, pick a grant, approve) and
exchanges the code it gets back at `POST /oauth/token`, where it later refreshes its tokens;
`POST /oauth/revoke` (RFC 7009) gives them up. `/.well-known/oauth-authorization-server`
(RFC 8414) names these endpoints; the resource metadata FastMCP serves names this server.

- Public clients only: there are no client secrets, PKCE (`S256`) is required instead.
- A redirect URI is `http` on `localhost` or 127.0.0.1, where only the port may differ from the
  registered one (RFC 8252), or `https`, which must be the registered one exactly.
- Registering needs no sign-in, so a client's name and URIs are untrusted, and prove nothing:
  the consent page shows where the user would be sent. Registrations are limited per address.

The endpoints take no cookie and send no CORS headers. Never log a code, token, state or URI.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit

from fastmcp import FastMCP
from pydantic import AnyHttpUrl
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from bookstack_mcp.accounts.connections import (
    ACCESS_S,
    Connections,
    InvalidGrant,
    OAuthClient,
    TokenPair,
)
from bookstack_mcp.accounts.store import LimitReached
from bookstack_mcp.accounts.throttle import ReadLimit, address_key
from bookstack_mcp.config import Settings
from bookstack_mcp.logs import printable

__all__ = [
    "AUTHORIZE_PATH",
    "OAUTH_SCOPE",
    "AuthorizeProblem",
    "AuthorizeRequest",
    "add_oauth_routes",
    "answer_url",
    "issuer",
    "parse_authorize",
    "redirect_allowed",
    "redirect_origin",
]

logger = logging.getLogger(__name__)

OAUTH_SCOPE = "bookstack"
"""The one scope; what a token may do is its grant's business."""
METADATA_PATH = "/.well-known/oauth-authorization-server"
REGISTER_PATH = "/oauth/register"
TOKEN_PATH = "/oauth/token"  # noqa: S105 - a path
REVOKE_PATH = "/oauth/revoke"
AUTHORIZE_PATH = "/admin/authorize"
"""Under `/admin`, where the web UI's session cookie is sent."""

MAX_BODY_BYTES = 32 * 1024
MAX_REDIRECT_URIS = 10
MAX_URI = 2000
MAX_STATE = 4000
NAME_MAX = 100
REGISTRATIONS_PER_HOUR = 30
"""Registrations taken from one client address (IPv6: its /64) in an hour."""

_HOST = re.compile(r"[a-z0-9]([a-z0-9.-]{0,251}[a-z0-9])?")
_CHALLENGE = re.compile(r"[A-Za-z0-9_-]{43}")
_VERIFIER = re.compile(r"[A-Za-z0-9._~-]{43,128}")
_LOOPBACK = ("localhost", "127.0.0.1")
_PRINTABLE = re.compile(r"[\x21-\x7e]+")


def issuer(settings: Settings) -> str:
    """This server's issuer identifier, written as FastMCP's resource metadata writes it."""
    return str(AnyHttpUrl(settings.public_url or ""))


def redirect_origin(uri: str) -> str | None:
    """`scheme://host[:port]` of a redirect URI this server takes; `None` for any other. The
    result is safe in a `Content-Security-Policy` source list."""
    if len(uri) > MAX_URI or _PRINTABLE.fullmatch(uri) is None or "#" in uri or "\\" in uri:
        return None
    try:
        parts = urlsplit(uri)
        port = parts.port
    except ValueError:
        return None
    host = parts.hostname or ""
    if "@" in parts.netloc or _HOST.fullmatch(host) is None:
        return None
    if parts.scheme != "https" and not (parts.scheme == "http" and host in _LOOPBACK):
        return None
    return f"{parts.scheme}://{host}" + (f":{port}" if port is not None else "")


def redirect_allowed(uri: str, client: OAuthClient) -> bool:
    """Whether `uri` is one the client registered; on loopback the port may differ, since a
    native client listens on whichever is free."""
    if redirect_origin(uri) is None:
        return False
    if uri in client.redirect_uris:
        return True
    parts = urlsplit(uri)
    if parts.scheme != "http":
        return False
    wanted = (parts.scheme, parts.hostname, parts.path, parts.query)
    return any(
        (known.scheme, known.hostname, known.path, known.query) == wanted
        for known in map(urlsplit, client.redirect_uris)
    )


class AuthorizeProblem(Exception):
    """An authorization request that cannot go on; the message is for the user. It is shown,
    never sent to the redirect URI: anyone may register one, and nobody approved it yet."""


@dataclass(frozen=True)
class AuthorizeRequest:
    client: OAuthClient
    redirect_uri: str
    challenge: str
    state: str | None
    fields: Mapping[str, str]
    """The checked parameters, to send along with the consent form."""


_BROKEN = "The client sent a sign-in request this server cannot use"


async def parse_authorize(
    params: Mapping[str, str], connections: Connections, settings: Settings
) -> AuthorizeRequest:
    """The authorization request in `params`, checked. Raises `AuthorizeProblem`."""
    client = await connections.client(params.get("client_id", "")[:100])
    if client is None:
        raise AuthorizeProblem(
            "This client is not registered here (any more). Clear its sign-in for this server, "
            "or remove the server from the client and add it again, then sign in from there."
        )
    uri = params.get("redirect_uri", "")
    if not redirect_allowed(uri, client):
        raise AuthorizeProblem(f"{_BROKEN}: it did not register the address to return to.")
    if params.get("response_type") != "code":
        raise AuthorizeProblem(f"{_BROKEN}: response_type must be code.")
    challenge = params.get("code_challenge", "")
    if params.get("code_challenge_method") != "S256" or _CHALLENGE.fullmatch(challenge) is None:
        raise AuthorizeProblem(f"{_BROKEN}: it needs PKCE with S256.")
    resource = params.get("resource")
    if resource is not None and not _our_resource(resource, settings):
        raise AuthorizeProblem(f"{_BROKEN}: it asks for access to another server.")
    state = params.get("state")
    if state is not None and len(state) > MAX_STATE:
        raise AuthorizeProblem(f"{_BROKEN}: its state is too long.")
    names = (
        "client_id",
        "redirect_uri",
        "response_type",
        "code_challenge",
        "code_challenge_method",
        "resource",
        "state",
    )
    fields = {name: params[name] for name in names if name in params}
    return AuthorizeRequest(client, uri, challenge, state, fields)


def _our_resource(resource: str, settings: Settings) -> bool:
    public = (settings.public_url or "").rstrip("/")
    return resource.rstrip("/") in (public, f"{public}/mcp")


def answer_url(request: AuthorizeRequest, settings: Settings, **answer: str) -> str:
    """The redirect URI with the answer (`code`, or `error`), the client's `state` and this
    server's `iss` (RFC 9207)."""
    params = dict(answer)
    if request.state is not None:
        params["state"] = request.state
    params["iss"] = issuer(settings)
    joint = "&" if urlsplit(request.redirect_uri).query else "?"
    return f"{request.redirect_uri}{joint}{urlencode(params)}"


class _Refused(Exception):
    def __init__(self, error: str, description: str, status: int = 400) -> None:
        super().__init__(error)
        self.error, self.description, self.status = error, description, status


async def _body(request: Request, content_type: str) -> bytes:
    given = request.headers.get("content-type", "").split(";")[0].strip().lower()
    if given != content_type:
        raise _Refused("invalid_request", f"the body must be {content_type}")
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > MAX_BODY_BYTES:
            raise _Refused("invalid_request", "the body is too large", 413)
    return bytes(body)


async def _form(request: Request) -> dict[str, str]:
    body = await _body(request, "application/x-www-form-urlencoded")
    try:
        pairs = parse_qsl(
            body.decode("ascii"), keep_blank_values=True, max_num_fields=50, errors="strict"
        )
    except ValueError:
        raise _Refused("invalid_request", "the form cannot be read") from None
    form = dict(pairs)
    if len(form) != len(pairs):
        raise _Refused("invalid_request", "a parameter is given twice")
    return form


def _registration(body: bytes) -> tuple[str, list[str]]:
    """The name and redirect URIs of a registration; everything else in it is ignored."""
    try:
        data = json.loads(body)
    except (ValueError, RecursionError):
        data = None
    if not isinstance(data, dict):
        raise _Refused("invalid_client_metadata", "the body must be a JSON object")
    uris = data.get("redirect_uris")
    if (
        not isinstance(uris, list)
        or not 1 <= len(uris) <= MAX_REDIRECT_URIS
        or not all(isinstance(uri, str) and redirect_origin(uri) is not None for uri in uris)
    ):
        raise _Refused(
            "invalid_redirect_uri",
            f"redirect_uris needs 1 to {MAX_REDIRECT_URIS} URLs, each https, or http on "
            "localhost or 127.0.0.1, without a fragment",
        )
    name = data.get("client_name")
    name = printable(name, NAME_MAX).strip() if isinstance(name, str) else ""
    return name or "Unnamed client", uris


class _Endpoints:
    def __init__(self, settings: Settings, connections: Connections) -> None:
        self._settings = settings
        self._connections = connections
        self._registrations = ReadLimit(per_window=REGISTRATIONS_PER_HOUR, window_s=3600)

    async def metadata(self, _request: Request) -> Response:
        public = (self._settings.public_url or "").rstrip("/")
        return JSONResponse(
            {
                "issuer": issuer(self._settings),
                "authorization_endpoint": f"{public}{AUTHORIZE_PATH}",
                "token_endpoint": f"{public}{TOKEN_PATH}",
                "registration_endpoint": f"{public}{REGISTER_PATH}",
                "revocation_endpoint": f"{public}{REVOKE_PATH}",
                "scopes_supported": [OAUTH_SCOPE],
                "response_types_supported": ["code"],
                "grant_types_supported": ["authorization_code", "refresh_token"],
                "token_endpoint_auth_methods_supported": ["none"],
                "revocation_endpoint_auth_methods_supported": ["none"],
                "code_challenge_methods_supported": ["S256"],
                "authorization_response_iss_parameter_supported": True,
            }
        )

    async def register(self, request: Request) -> Response:
        address = request.client.host if request.client else "unknown"
        if not self._registrations.take(address_key(address)):
            raise _Refused("temporarily_unavailable", "too many registrations; try later", 429)
        name, uris = _registration(await _body(request, "application/json"))
        try:
            client = await self._connections.register_client(name, uris)
        except LimitReached:
            raise _Refused(
                "temporarily_unavailable", "too many registrations; try later", 503
            ) from None
        return JSONResponse(
            {
                "client_id": client.id,
                "client_name": client.name,
                "redirect_uris": uris,
                "grant_types": ["authorization_code", "refresh_token"],
                "response_types": ["code"],
                "token_endpoint_auth_method": "none",
                "scope": OAUTH_SCOPE,
            },
            status_code=201,
        )

    async def token(self, request: Request) -> Response:
        form = await _form(request)
        resource = form.get("resource")
        if resource is not None and not _our_resource(resource, self._settings):
            raise _Refused("invalid_target", "resource names another server")
        client_id = form.get("client_id", "")
        if await self._connections.client(client_id) is None:
            raise _Refused("invalid_client", "unknown client; register again", 401)
        kind = form.get("grant_type")
        try:
            if kind == "authorization_code":
                verifier = form.get("code_verifier", "")
                if _VERIFIER.fullmatch(verifier) is None:
                    raise _Refused("invalid_request", "code_verifier is missing or malformed")
                pair = await self._connections.exchange_code(
                    form.get("code", ""),
                    client_id=client_id,
                    redirect_uri=form.get("redirect_uri", ""),
                    verifier=verifier,
                )
            elif kind == "refresh_token":
                pair = await self._connections.refresh(
                    form.get("refresh_token", ""), client_id=client_id
                )
            else:
                raise _Refused(
                    "unsupported_grant_type",
                    "grant_type must be authorization_code or refresh_token",
                )
        except InvalidGrant as exc:
            raise _Refused("invalid_grant", f"{exc}; sign in again") from None
        request.state.oauth_grant_id = pair.grant_id
        return _token_answer(pair)

    async def revoke(self, request: Request) -> Response:
        form = await _form(request)
        await self._connections.revoke(form.get("token", ""), client_id=form.get("client_id", ""))
        return Response(status_code=200)  # also for an unknown token (RFC 7009)


def _token_answer(pair: TokenPair) -> Response:
    return JSONResponse(
        {
            "access_token": pair.access,
            "token_type": "Bearer",
            "expires_in": ACCESS_S,
            "refresh_token": pair.refresh,
            "scope": OAUTH_SCOPE,
        }
    )


def _endpoint(
    action: str, work: Callable[[Request], Awaitable[Response]]
) -> Callable[[Request], Awaitable[Response]]:
    """Run an endpoint: a refusal becomes OAuth's JSON error, anything unexpected a
    `server_error` that says nothing about the cause; never cached; one log line."""

    async def endpoint(request: Request) -> Response:
        outcome = "ok"
        try:
            response = await work(request)
        except _Refused as exc:
            outcome = "refused"
            response = JSONResponse(
                {"error": exc.error, "error_description": exc.description},
                status_code=exc.status,
            )
        except Exception as exc:
            # The type only: an exception's text may quote a parameter.
            outcome = type(exc).__name__
            logger.error("oauth request failed", extra={"action": action, "outcome": outcome})
            response = JSONResponse({"error": "server_error"}, status_code=500)
        response.headers["Cache-Control"] = "no-store"
        extra: dict[str, Any] = {
            "action": action,
            "outcome": outcome,
            "status": response.status_code,
        }
        grant_id = getattr(request.state, "oauth_grant_id", None)
        if grant_id is not None:
            extra["grant_id"] = grant_id
        logger.info("oauth request", extra=extra)
        return response

    return endpoint


def add_oauth_routes(mcp: FastMCP[Any], settings: Settings, connections: Connections) -> None:
    """Serve the metadata, registration, token and revocation endpoints (custom routes, behind
    FastMCP's Host and Origin checks); `add_ui_routes` serves the authorization page."""
    endpoints = _Endpoints(settings, connections)
    for path, method, action, work in (
        (METADATA_PATH, "GET", "oauth_metadata", endpoints.metadata),
        (REGISTER_PATH, "POST", "oauth_register", endpoints.register),
        (TOKEN_PATH, "POST", "oauth_token", endpoints.token),
        (REVOKE_PATH, "POST", "oauth_revoke", endpoints.revoke),
    ):
        mcp.custom_route(path, methods=[method], include_in_schema=False)(_endpoint(action, work))
