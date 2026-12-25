"""The streamable HTTP transport: an OAuth resource server in front of the tools, and `/health`.

With `BOOKSTACK_MCP_TRANSPORT=http` the server serves MCP at `/mcp`, stateless (no state lives
in a session), and accepts only requests that carry an access token from the Keycloak realm
`BOOKSTACK_MCP_OAUTH_ISSUER`. Then it never issues OAuth tokens nor sees Keycloak passwords:

- `build_auth` checks each token on the realm's signing keys (its JWKS, RS256): its signature,
  issuer (the realm URL), audience (`BOOKSTACK_MCP_OAUTH_AUDIENCE`, by default the public URL),
  scopes (`openid` and `BOOKSTACK_MCP_OAUTH_REQUIRED_SCOPES`), and with `AccessTokenVerifier`
  that it is an access token (`typ` `Bearer`) with a user (`sub`), an expiry (`exp`) that has
  not passed and no `nbf` still to come. A request without a valid token gets a 401 whose
  `WWW-Authenticate` header points at the protected resource metadata (RFC 9728,
  `/.well-known/oauth-protected-resource/mcp`), which names the realm as the authorization
  server.
- `http_options` turns on FastMCP's Host and Origin checks against DNS rebinding: the `Host`
  header must name the public URL's host, a host from `BOOKSTACK_MCP_ALLOWED_HOSTS` or a
  loopback address, and an `Origin` header the public URL (or the request's own origin).
- `Health` answers `GET /health` without a token: 200 `{"status": "ok"}` when BookStack
  answered `/api/system` at the last check, 503 `{"status": "unavailable"}` otherwise. It asks
  BookStack at most once every `HEALTH_TTL_S` seconds, whoever calls, and says nothing more.

Without `BOOKSTACK_MCP_OAUTH_ISSUER` there is no Keycloak: the server is its own
authorization server (`bookstack_mcp.oauth`), and takes only its own access tokens and grant
tokens, all from the accounts store.

With `BOOKSTACK_MCP_DB_PATH` set, a request may also carry a grant token (`bsmcp_gt_...`)
from the accounts store instead: `build_auth(settings, store=...)` checks it against the store
on every request and never against the realm (`accounts.tokens`).

Every request acts as the one BookStack user of `BOOKSTACK_TOKEN_ID`, whoever the token's user
is: OAuth decides who may use the server, BookStack sees one account. The BookStack URL and
token come from the environment only, never from a request. Each tool call's log line names
the token's `sub` and `azp` (`tools._base.caller`), never the token.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from typing import Any, TypedDict
from urllib.parse import urlsplit

import httpx2
from fastmcp import FastMCP
from fastmcp.server.auth import AccessToken, AuthProvider, RemoteAuthProvider, TokenVerifier
from fastmcp.server.auth.providers.jwt import JWTVerifier
from fastmcp.server.auth.providers.keycloak import KeycloakAuthProvider
from pydantic import AnyHttpUrl
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from bookstack_mcp.accounts.connections import Connections
from bookstack_mcp.accounts.store import Store
from bookstack_mcp.accounts.tokens import GrantTokenVerifier
from bookstack_mcp.client import BookStackClient
from bookstack_mcp.config import ConfigError, Settings
from bookstack_mcp.logs import printable
from bookstack_mcp.oauth import OAUTH_SCOPE
from bookstack_mcp.ui.security import UiHeaders

__all__ = [
    "DRAIN_TIMEOUT_S",
    "HEALTH_PATH",
    "HEALTH_REQUESTS_PER_MINUTE",
    "HEALTH_TIMEOUT_S",
    "HEALTH_TTL_S",
    "MCP_PATH",
    "NBF_LEEWAY_S",
    "REQUIRED_SCOPES",
    "AccessTokenVerifier",
    "Health",
    "HttpOptions",
    "add_health_route",
    "build_auth",
    "drain_grant_writes",
    "http_options",
    "run_http",
]

logger = logging.getLogger(__name__)

MCP_PATH = "/mcp"
HEALTH_PATH = "/health"
HEALTH_TTL_S = 10.0
"""How long one answer to the health check's `/api/system` request counts."""
HEALTH_TIMEOUT_S = 5.0
"""How long the health check waits for BookStack."""
HEALTH_REQUESTS_PER_MINUTE = 12
"""The rate limit of the health check's own BookStack client, whatever
`BOOKSTACK_MCP_REQUESTS_PER_MINUTE` says: twice the six a minute that `HEALTH_TTL_S` lets
through, so that the limiter never holds a check up past `HEALTH_TIMEOUT_S`."""
REQUIRED_SCOPES = ("openid",)
"""Scopes every token needs, before `BOOKSTACK_MCP_OAUTH_REQUIRED_SCOPES`: `openid`, which
FastMCP's Keycloak provider names in its 401 and its metadata. (It does not bring `sub`: in
Keycloak 26 the realm's `basic` client scope does; `AccessTokenVerifier` requires it.)"""
NBF_LEEWAY_S = 30
"""How far in the future a token's `nbf` may be, for a realm whose clock runs ahead."""


def _public_url(settings: Settings) -> str:
    """The public URL, which `Settings` requires for the HTTP transport."""
    if settings.public_url is None:
        raise ConfigError("the HTTP transport needs BOOKSTACK_MCP_PUBLIC_URL")
    return settings.public_url


def _claims_problem(claims: dict[str, Any], now: float) -> str | None:
    """Why `claims`, of a token whose signature, issuer, audience and scopes passed, are not
    those of a usable Keycloak access token; `None` if they are."""
    typ = claims.get("typ")
    if typ != "Bearer":
        # Keycloak signs its ID tokens (`ID`) with the same key, and they can carry the audience.
        return f"not an access token (typ {printable(str(typ), 20)!r}, expected 'Bearer')"
    sub = claims.get("sub")
    if not isinstance(sub, str) or not printable(sub):
        return "no sub claim (in Keycloak 26 the realm's basic client scope adds it)"
    exp = claims.get("exp")
    if not isinstance(exp, int) or isinstance(exp, bool):
        return "no integer exp claim"
    nbf = claims.get("nbf")
    if nbf is None:
        return None
    if not isinstance(nbf, int | float) or isinstance(nbf, bool):
        return "nbf claim is not a number"
    if nbf > now + NBF_LEEWAY_S:
        return "not valid yet (nbf)"
    return None


class AccessTokenVerifier(JWTVerifier):
    """FastMCP's JWT verifier with the checks it leaves out, for Keycloak access tokens.

    FastMCP's checks the signature, `exp` if there is one, the issuer, audience and scopes.
    This one also refuses a token that is not an access token (`typ` other than `Bearer`),
    names no user (`sub` missing or empty), has no integer `exp` (it would never expire) or an
    `nbf` more than `NBF_LEEWAY_S` ahead. And it ignores JWKS keys published for anything
    but signatures (`use` other than `sig`, such as Keycloak's `enc` key).

    A refused token gets a warning naming the client and the reason, never the token.
    """

    async def load_access_token(self, token: str) -> AccessToken | None:
        access = await super().load_access_token(token)
        if access is None:
            return None
        problem = _claims_problem(access.claims, time.time())
        if problem is not None:
            logger.warning(
                "Bearer token rejected for client %s: %s", printable(access.client_id), problem
            )
            return None
        return access

    async def _fetch_jwks(self) -> dict[str, Any]:
        jwks = await super()._fetch_jwks()
        keys = jwks.get("keys") if isinstance(jwks, dict) else None
        if not isinstance(keys, list):
            return jwks
        signing = [k for k in keys if not isinstance(k, dict) or k.get("use", "sig") == "sig"]
        return {**jwks, "keys": signing}


def build_auth(
    settings: Settings,
    *,
    jwks_client: httpx2.AsyncClient | None = None,
    store: Store | None = None,
) -> RemoteAuthProvider:
    """The OAuth resource server for `settings`. Without an issuer, for tokens of the built-in
    OAuth server (`bookstack_mcp.oauth`), which `store` holds. With one, FastMCP's Keycloak
    provider with an `AccessTokenVerifier` on the realm's JWKS, RS256, issuer the realm URL, the
    configured audience and scopes.

    The JWKS is fetched when a token first needs it and again for a key id it does not know
    (at most every 30 s). `jwks_client` fetches it instead of a new client per fetch; the
    caller closes it (tests pass one on a mock transport).

    With `store` (the accounts store of `BOOKSTACK_MCP_DB_PATH`), grant tokens (`bsmcp_gt_`)
    are checked against it instead (`accounts.tokens.GrantTokenVerifier`); without one they
    get a 401 like any other token the realm did not sign.
    """
    public_url, issuer = _public_url(settings), settings.oauth_issuer
    if issuer is None:
        if store is None:
            raise ConfigError(
                "the HTTP transport needs BOOKSTACK_MCP_DB_PATH or BOOKSTACK_MCP_OAUTH_ISSUER"
            )
        return RemoteAuthProvider(
            GrantTokenVerifier(
                None, store, required_scopes=[OAUTH_SCOPE], connections=Connections(store)
            ),
            [AnyHttpUrl(public_url)],
            public_url,
        )
    scopes = list(dict.fromkeys((*REQUIRED_SCOPES, *settings.oauth_required_scopes)))
    verifier = AccessTokenVerifier(
        jwks_uri=f"{issuer}/protocol/openid-connect/certs",
        issuer=issuer,
        audience=settings.oauth_audience or public_url,
        algorithm="RS256",
        required_scopes=scopes,
        http_client=jwks_client,
    )
    token_verifier: TokenVerifier = verifier
    if store is not None:
        token_verifier = GrantTokenVerifier(verifier, store, required_scopes=scopes)
    return KeycloakAuthProvider(
        realm_url=issuer, base_url=public_url, token_verifier=token_verifier
    )


DRAIN_TIMEOUT_S = 5.0
"""How long the server waits at shutdown for grant tokens' `last_used_at` writes."""


async def drain_grant_writes(auth: AuthProvider | None) -> None:
    """Wait, up to `DRAIN_TIMEOUT_S`, for the `last_used_at` writes of grant tokens accepted
    just before the server stopped, so they reach the store before it is closed."""
    verifier = getattr(auth, "token_verifier", None)
    if not isinstance(verifier, GrantTokenVerifier):
        return
    try:
        await asyncio.wait_for(verifier.drain(), DRAIN_TIMEOUT_S)
    except TimeoutError:
        logger.warning("grant tokens' last use could not all be written before shutdown")


class HttpOptions(TypedDict):
    """The arguments of FastMCP's `http_app` and `run_http_async` the server always sets."""

    stateless_http: bool
    host_origin_protection: bool
    allowed_hosts: list[str]
    allowed_origins: list[str]
    middleware: list[Middleware]


def http_options(settings: Settings) -> HttpOptions:
    """Stateless streamable HTTP with FastMCP's strict Host and Origin checks.

    Allowed in `Host`: the public URL's host, `BOOKSTACK_MCP_ALLOWED_HOSTS`, and (FastMCP's
    own) `localhost`, `127.0.0.1`, `::1` and the address the request came in on. Allowed in
    `Origin`: the public URL, and the request's own origin. With the accounts store, the web
    UI's `UiHeaders` middleware.
    """
    public_url = _public_url(settings)
    public_host = urlsplit(public_url).hostname or ""
    return {
        "stateless_http": True,
        "host_origin_protection": True,
        "allowed_hosts": list(dict.fromkeys((public_host, *settings.allowed_hosts))),
        "allowed_origins": [public_url],
        # The web UI's headers on every /admin response, also those no view makes.
        "middleware": [Middleware(UiHeaders)] if settings.db_path is not None else [],
    }


class Health:
    """Whether BookStack answers `GET /api/system`, asked at most once every `ttl_s` seconds.

    Calls that come while a check runs wait for its answer, so however many requests reach
    `/health`, BookStack gets at most one every `ttl_s` seconds. A check that fails, or takes
    longer than `timeout_s`, counts as unavailable for as long as one that succeeds counts as
    available.
    """

    def __init__(
        self,
        client: BookStackClient,
        *,
        ttl_s: float = HEALTH_TTL_S,
        timeout_s: float = HEALTH_TIMEOUT_S,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._client = client
        self._ttl_s = ttl_s
        self._timeout_s = timeout_s
        self._clock = clock
        self._lock = asyncio.Lock()
        self._checked_at: float | None = None
        self._available = False

    async def available(self) -> bool:
        async with self._lock:
            if self._checked_at is None or self._clock() - self._checked_at >= self._ttl_s:
                available = await self._check()
                if available != self._available and self._checked_at is not None:
                    if available:
                        logger.info("BookStack answers /api/system again")
                    else:
                        logger.warning("BookStack stopped answering /api/system")
                self._available = available
                self._checked_at = self._clock()
            return self._available

    async def _check(self) -> bool:
        try:
            async with asyncio.timeout(self._timeout_s):
                await self._client.system()
        except Exception as exc:
            logger.debug("health check failed", extra={"outcome": type(exc).__name__})
            return False
        return True

    async def endpoint(self, _request: Request) -> Response:
        """`GET /health`: the status and nothing else, since it answers without a token."""
        ok = await self.available()
        return JSONResponse(
            {"status": "ok" if ok else "unavailable"},
            status_code=200 if ok else 503,
            headers={"Cache-Control": "no-store"},
        )


def add_health_route(mcp: FastMCP[Any], health: Health) -> None:
    """Serve `health` at `GET /health`. Custom routes bypass the token check."""
    mcp.custom_route(HEALTH_PATH, methods=["GET"], include_in_schema=False)(health.endpoint)


async def run_http(mcp: FastMCP[Any], settings: Settings, health: Health) -> None:
    """Serve `mcp` over streamable HTTP at `/mcp` on `BOOKSTACK_MCP_HOST` and
    `BOOKSTACK_MCP_PORT` until stopped, with `/health`.

    `mcp` must have been built with `build_auth(settings)`. Uvicorn logs through the JSON
    handler and writes no access log, whose lines would carry query strings.
    """
    add_health_route(mcp, health)
    await mcp.run_http_async(
        show_banner=False,
        transport="http",
        host=settings.host,
        port=settings.port,
        path=MCP_PATH,
        uvicorn_config={"log_config": None, "access_log": False, "server_header": False},
        **http_options(settings),
    )
