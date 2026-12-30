"""Pieces of the HTTP transport's protocol tests, shared by `test_http.py` and
`test_grant_tokens.py`: the realm (a local RSA key, its JWKS on a mock transport), tokens
signed with it, HTTP settings and requests. Test modules import the fixtures to use them."""

from __future__ import annotations

import time
from collections.abc import AsyncIterator, Callable
from typing import Any

import httpx2
import pytest
from fastmcp.utilities.tests import ASGIServer
from joserfc import jwt
from joserfc.jwk import RSAKey

from bookstack_mcp.client import BookStackClient, RetryPolicy
from bookstack_mcp.config import Settings
from bookstack_mcp.http_transport import MCP_PATH

from .conftest import BASE_URL, RegistryCheck, make_settings

PUBLIC_URL = "https://mcp.example.com"
ISSUER = "https://keycloak.example.com/realms/team"
JWKS_URL = f"{ISSUER}/protocol/openid-connect/certs"
METADATA_PATH = "/.well-known/oauth-protected-resource/mcp"
KID = "realm-key"

INITIALIZE = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-06-18",
        "capabilities": {},
        "clientInfo": {"name": "test", "version": "1"},
    },
}
MCP_HEADERS = {"Accept": "application/json, text/event-stream"}
TAGS = {"data": [{"name": "Status", "values": 1, "usages": 1}], "total": 1}
SYSTEM = {
    "version": "v26.09.2",
    "instance_id": "abc",
    "app_name": "BookStack",
    "app_logo": None,
    "base_url": BASE_URL,
}


@pytest.fixture(scope="module")
def realm_key() -> RSAKey:
    return RSAKey.generate_key(2048, parameters={"kid": KID})


@pytest.fixture(scope="module")
def other_key() -> RSAKey:
    """A key the realm does not publish, with the realm key's id."""
    return RSAKey.generate_key(2048, parameters={"kid": KID})


@pytest.fixture
def jwks_requests() -> list[httpx2.Request]:
    return []


@pytest.fixture
async def jwks_client(
    realm_key: RSAKey, jwks_requests: list[httpx2.Request]
) -> AsyncIterator[httpx2.AsyncClient]:
    """Serves the realm's JWKS at its Keycloak URL, and nothing else."""

    def handler(request: httpx2.Request) -> httpx2.Response:
        jwks_requests.append(request)
        if str(request.url) != JWKS_URL:
            return httpx2.Response(404)
        return httpx2.Response(200, json={"keys": [realm_key.as_dict(private=False)]})

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(handler)) as client:
        yield client


MakeToken = Callable[..., str]


@pytest.fixture
def make_token(realm_key: RSAKey) -> MakeToken:
    """`make_token(aud=..., exp=None, ...)`: a token as Keycloak issues them for this server,
    with claims replaced (`None` drops one) and signed with `key` (the realm's by default)."""

    def factory(*, key: RSAKey | None = None, kid: str = KID, **claims: Any) -> str:
        now = int(time.time())
        values: dict[str, Any] = {
            "iss": ISSUER,
            "aud": PUBLIC_URL,
            "sub": "4f1c2a9e-user",
            "azp": "desktop-client",
            "scope": "openid profile email",
            "typ": "Bearer",
            "iat": now,
            "exp": now + 300,
        }
        values.update(claims)
        values = {name: value for name, value in values.items() if value is not None}
        return jwt.encode({"alg": "RS256", "kid": kid}, values, key or realm_key)

    return factory


def http_settings(**overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "transport": "http",
        "public_url": PUBLIC_URL,
        "oauth_issuer": ISSUER,
    }
    values.update(overrides)
    return make_settings(**values)


@pytest.fixture
async def health_client(registry_check: RegistryCheck) -> AsyncIterator[BookStackClient]:
    """The health check's own client on the fake BookStack: one attempt per check, as
    `bookstack-mcp` makes it."""
    async with BookStackClient(
        BASE_URL,
        "id",
        "secret",
        transport=httpx2.MockTransport(registry_check),
        retry=RetryPolicy(max_attempts=1),
    ) as client:
        yield client


async def initialize(server: ASGIServer, **headers: str) -> httpx2.Response:
    async with server.http_client() as http:
        return await http.post(MCP_PATH, json=INITIALIZE, headers=MCP_HEADERS | headers)


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}
