"""The streamable HTTP transport: an OAuth resource server in front of the tools, and `/health`.

With `BOOKSTACK_MCP_TRANSPORT=http` the server serves MCP at `/mcp`, stateless (no state lives
in a session), and accepts only requests that carry an access token from the Keycloak realm
`BOOKSTACK_MCP_OAUTH_ISSUER`. It never issues tokens and never sees passwords:

- `build_auth` checks each token on the realm's keys (its JWKS, RS256): its signature, expiry,
  issuer (the realm URL), audience (`BOOKSTACK_MCP_OAUTH_AUDIENCE`, by default the public URL)
  and scopes (`openid` and `BOOKSTACK_MCP_OAUTH_REQUIRED_SCOPES`). A request without a valid
  token gets a 401 whose `WWW-Authenticate` header points at the protected resource metadata
  (RFC 9728, `/.well-known/oauth-protected-resource/mcp`), which names the realm as the
  authorization server.
- `http_options` turns on FastMCP's Host and Origin checks against DNS rebinding: the `Host`
  header must name the public URL's host, a host from `BOOKSTACK_MCP_ALLOWED_HOSTS` or a
  loopback address, and an `Origin` header the public URL (or the request's own origin).
- `Health` answers `GET /health` without a token: 200 `{"status": "ok"}` when BookStack
  answered `/api/system` at the last check, 503 `{"status": "unavailable"}` otherwise. It asks
  BookStack at most once every `HEALTH_TTL_S` seconds, whoever calls, and says nothing more.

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
from fastmcp.server.auth.providers.jwt import JWTVerifier
from fastmcp.server.auth.providers.keycloak import KeycloakAuthProvider
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from bookstack_mcp.client import BookStackClient
from bookstack_mcp.config import ConfigError, Settings

__all__ = [
    "HEALTH_PATH",
    "HEALTH_TIMEOUT_S",
    "HEALTH_TTL_S",
    "MCP_PATH",
    "REQUIRED_SCOPES",
    "Health",
    "HttpOptions",
    "add_health_route",
    "build_auth",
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
REQUIRED_SCOPES = ("openid",)
"""Scopes every token needs, before `BOOKSTACK_MCP_OAUTH_REQUIRED_SCOPES`: `openid`, as
FastMCP's Keycloak provider asks, so that the token names its user (`sub`)."""


def _http_settings(settings: Settings) -> tuple[str, str]:
    """The issuer and public URL, which `Settings` requires for the HTTP transport."""
    if settings.oauth_issuer is None or settings.public_url is None:
        raise ConfigError(
            "the HTTP transport needs BOOKSTACK_MCP_OAUTH_ISSUER and BOOKSTACK_MCP_PUBLIC_URL"
        )
    return settings.oauth_issuer, settings.public_url


def build_auth(
    settings: Settings, *, jwks_client: httpx2.AsyncClient | None = None
) -> KeycloakAuthProvider:
    """The OAuth resource server for `settings`: FastMCP's Keycloak provider with a JWT
    verifier on the realm's JWKS, RS256, issuer the realm URL, the configured audience and
    scopes.

    The JWKS is fetched when a token first needs it and again for a key id it does not know
    (at most every 30 s). `jwks_client` fetches it instead of a new client per fetch; the
    caller closes it (tests pass one on a mock transport).
    """
    issuer, public_url = _http_settings(settings)
    scopes = list(dict.fromkeys((*REQUIRED_SCOPES, *settings.oauth_required_scopes)))
    verifier = JWTVerifier(
        jwks_uri=f"{issuer}/protocol/openid-connect/certs",
        issuer=issuer,
        audience=settings.oauth_audience or public_url,
        algorithm="RS256",
        required_scopes=scopes,
        http_client=jwks_client,
    )
    return KeycloakAuthProvider(realm_url=issuer, base_url=public_url, token_verifier=verifier)


class HttpOptions(TypedDict):
    """The arguments of FastMCP's `http_app` and `run_http_async` the server always sets."""

    stateless_http: bool
    host_origin_protection: bool
    allowed_hosts: list[str]
    allowed_origins: list[str]


def http_options(settings: Settings) -> HttpOptions:
    """Stateless streamable HTTP with FastMCP's strict Host and Origin checks.

    Allowed in `Host`: the public URL's host, `BOOKSTACK_MCP_ALLOWED_HOSTS`, and (FastMCP's
    own) `localhost`, `127.0.0.1`, `::1` and the address the request came in on. Allowed in
    `Origin`: the public URL, and the request's own origin.
    """
    _, public_url = _http_settings(settings)
    public_host = urlsplit(public_url).hostname or ""
    return {
        "stateless_http": True,
        "host_origin_protection": True,
        "allowed_hosts": list(dict.fromkeys((public_host, *settings.allowed_hosts))),
        "allowed_origins": [public_url],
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
