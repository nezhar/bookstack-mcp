"""The HTTP transport against a real Keycloak: its tokens, and the realm the metadata names.

Skipped unless ``RUN_KEYCLOAK=1``, with Keycloak at ``KEYCLOAK_URL`` (default
``http://localhost:8080``) and the realms in ``tests/keycloak/realms`` imported, as the Keycloak
job of the integration workflow runs it:

    docker run --rm -p 8080:8080 \\
      -v "$PWD/tests/keycloak/realms:/opt/keycloak/data/import:ro" \\
      quay.io/keycloak/keycloak:26.8.3 start-dev --import-realm

BookStack is the protocol tests' fake; the tokens, the realm's keys and its metadata are
Keycloak's. Every name and password in the realms is a test-only value.
"""

from __future__ import annotations

import base64
import json
import logging
import os
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from typing import Any

import httpx2
import pytest
from fastmcp.utilities.tests import ASGIServer, asgi_server
from protocol.conftest import BASE_URL, FakeBookStack, RegistryCheck, make_settings, system_info

from bookstack_mcp.client import BookStackClient
from bookstack_mcp.http_transport import (
    MCP_PATH,
    Health,
    add_health_route,
    build_auth,
    http_options,
)
from bookstack_mcp.server import build_server
from bookstack_mcp.tools.list_tags import list_tags

pytestmark = pytest.mark.skipif(
    os.environ.get("RUN_KEYCLOAK") != "1",
    reason="needs Keycloak with the realms in tests/keycloak/realms; set RUN_KEYCLOAK=1",
)

KEYCLOAK_URL = os.environ.get("KEYCLOAK_URL", "http://localhost:8080")
OTHER_HOST_URL = os.environ.get(
    "KEYCLOAK_OTHER_HOST_URL", KEYCLOAK_URL.replace("://localhost", "://127.0.0.1", 1)
)
"""The same Keycloak under another host name. In development mode Keycloak takes the issuer
from the request's host, so tokens fetched here carry another `iss`."""
REALM = "bsmcp-it"
OTHER_REALM = "bsmcp-it-other"
ISSUER = f"{KEYCLOAK_URL}/realms/{REALM}"
PUBLIC_URL = "https://mcp.bsmcp.test"
"""The audience the realm's `bsmcp-it-agent` client adds to its tokens."""
AGENT = "bsmcp-it-agent"
STRANGER = "bsmcp-it-stranger"
USER, PASSWORD = "alice", "bsmcp-it-alice"
READY_TIMEOUT_S = 240.0
METADATA_PATH = "/.well-known/oauth-protected-resource/mcp"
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


@pytest.fixture(scope="module", autouse=True)
def keycloak() -> None:
    """Wait until Keycloak serves both realms."""
    deadline = time.monotonic() + READY_TIMEOUT_S
    urls = [
        f"{KEYCLOAK_URL}/realms/{realm}/.well-known/openid-configuration"
        for realm in (REALM, OTHER_REALM)
    ]
    with httpx2.Client(trust_env=False, timeout=5) as http:
        while True:
            try:
                if all(http.get(url).status_code == 200 for url in urls):
                    return
            except httpx2.TransportError:
                pass
            if time.monotonic() > deadline:
                pytest.fail(f"Keycloak did not serve the test realms within {READY_TIMEOUT_S:g} s")
            time.sleep(2)


def keycloak_tokens(
    realm: str = REALM, client_id: str = AGENT, *, keycloak_url: str = KEYCLOAK_URL
) -> dict[str, Any]:
    """The test user's token response from Keycloak's token endpoint: `access_token`,
    `id_token` and `refresh_token`."""
    with httpx2.Client(trust_env=False, timeout=30) as http:
        response = http.post(
            f"{keycloak_url}/realms/{realm}/protocol/openid-connect/token",
            data={
                "grant_type": "password",
                "client_id": client_id,
                "username": USER,
                "password": PASSWORD,
                "scope": "openid",
            },
        )
    assert response.status_code == 200, response.text
    return dict(response.json())


def keycloak_token(realm: str = REALM, client_id: str = AGENT) -> str:
    """An access token for the test user."""
    return str(keycloak_tokens(realm, client_id)["access_token"])


def _decode(part: str) -> dict[str, Any]:
    return dict(json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4))))


def claims(token: str) -> dict[str, Any]:
    """The token's claims, unchecked."""
    return _decode(token.split(".")[1])


def header(token: str) -> dict[str, Any]:
    """The token's header, unchecked."""
    return _decode(token.split(".")[0])


@pytest.fixture
def refusals(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> Callable[[], list[str]]:
    """Call the result for why tokens were refused so far: the warnings of FastMCP's verifier
    and of `AccessTokenVerifier`, and FastMCP's debug lines for tokens it could not check."""
    monkeypatch.setattr(logging.getLogger("fastmcp"), "propagate", True)
    caplog.set_level(logging.DEBUG, logger="fastmcp")
    caplog.set_level(logging.DEBUG, logger="bookstack_mcp.http_transport")

    def read() -> list[str]:
        reasons = ("Bearer token rejected", "Token validation failed")
        return [r.getMessage() for r in caplog.records if r.getMessage().startswith(reasons)]

    return read


@asynccontextmanager
async def serve(
    fake: FakeBookStack, *, any_scope: bool = False, **overrides: Any
) -> AsyncIterator[ASGIServer]:
    """The HTTP app as `bookstack-mcp` builds it, on the realm `ISSUER`; the realm's keys come
    from Keycloak. With `any_scope`, its verifier asks for no scopes, so that a token without
    them reaches the checks after that one."""
    settings = make_settings(
        transport="http", public_url=PUBLIC_URL, oauth_issuer=ISSUER, **overrides
    )
    auth = build_auth(settings)
    if any_scope:
        auth.token_verifier.required_scopes = []
    registry = RegistryCheck(fake.handler)
    async with BookStackClient(
        BASE_URL, "id", "secret", transport=httpx2.MockTransport(registry)
    ) as client:
        mcp = build_server(settings, client, system_info(), tools=[list_tags], auth=auth)
        add_health_route(mcp, Health(client))
        async with asgi_server(mcp, path=MCP_PATH, **http_options(settings)) as server:
            yield server
    registry.verify()


async def initialize(server: ASGIServer, token: str) -> httpx2.Response:
    async with server.http_client() as http:
        return await http.post(
            MCP_PATH, json=INITIALIZE, headers=MCP_HEADERS | {"Authorization": f"Bearer {token}"}
        )


async def test_metadata_names_the_realm_keycloak_serves() -> None:
    async with serve(FakeBookStack()) as server, server.http_client() as http:
        metadata = (await http.get(METADATA_PATH)).json()
    [realm] = metadata["authorization_servers"]
    with httpx2.Client(trust_env=False, timeout=30) as http:
        discovery = http.get(f"{realm}/.well-known/openid-configuration").json()

    assert realm == ISSUER
    assert discovery["issuer"] == ISSUER
    assert discovery["jwks_uri"] == f"{ISSUER}/protocol/openid-connect/certs"
    assert discovery["registration_endpoint"].startswith(ISSUER)


async def test_keycloak_token_lists_and_calls_tools(caplog: pytest.LogCaptureFixture) -> None:
    fake = FakeBookStack()
    fake.add("GET", "/api/tags/names", {"data": [], "total": 0})
    token = keycloak_token()
    caplog.set_level(logging.INFO)

    async with serve(fake) as server, server.client(auth=token) as mcp:
        tools = {tool.name for tool in await mcp.list_tools()}
        result = await mcp.call_tool("list_tags", {})

    assert tools == {"list_tags"}
    assert not result.is_error
    [call] = [r for r in caplog.records if r.getMessage() == "tool call"]
    assert call.sub == claims(token)["sub"]  # type: ignore[attr-defined]
    assert call.azp == AGENT  # type: ignore[attr-defined]
    assert claims(token)["iss"] == ISSUER
    assert claims(token)["typ"] == "Bearer"


async def test_token_without_the_audience_is_refused(refusals: Callable[[], list[str]]) -> None:
    token = keycloak_token(client_id=STRANGER)
    assert PUBLIC_URL not in json.dumps(claims(token).get("aud"))

    async with serve(FakeBookStack()) as server:
        response = await initialize(server, token)

    assert response.status_code == 401
    [reason] = refusals()
    assert reason.startswith(f"Bearer token rejected for client {STRANGER}: audience mismatch")


async def test_token_from_another_realm_is_refused(refusals: Callable[[], list[str]]) -> None:
    """Another realm signs with keys of its own, so its token fails on the key lookup, before
    the issuer is compared (see the next test for that)."""
    token = keycloak_token(realm=OTHER_REALM)
    assert PUBLIC_URL in json.dumps(claims(token)["aud"])

    async with serve(FakeBookStack()) as server:
        response = await initialize(server, token)

    assert response.status_code == 401
    [reason] = refusals()
    assert reason.startswith("Token validation failed: ")
    assert f"Key ID '{header(token)['kid']}' not found in JWKS" in reason


async def test_token_of_the_realm_under_another_host_name_is_refused(
    refusals: Callable[[], list[str]],
) -> None:
    """The same realm and keys, but the issuer is the realm under another host name."""
    if OTHER_HOST_URL == KEYCLOAK_URL:
        pytest.skip("set KEYCLOAK_OTHER_HOST_URL to Keycloak under another host name")
    token = str(keycloak_tokens(keycloak_url=OTHER_HOST_URL)["access_token"])
    other_issuer = f"{OTHER_HOST_URL}/realms/{REALM}"
    assert claims(token)["iss"] == other_issuer

    async with serve(FakeBookStack()) as server:
        response = await initialize(server, token)

    assert response.status_code == 401
    [reason] = refusals()
    assert reason == (
        f"Bearer token rejected for client {AGENT}: issuer mismatch "
        f"(got {other_issuer!r}, expected {ISSUER!r})"
    )


async def test_id_and_refresh_tokens_are_refused(refusals: Callable[[], list[str]]) -> None:
    """The ID token carries the audience (the realm's mapper adds it there too) but no scope,
    and is no access token; Keycloak signs the refresh token with an HMAC key it does not
    publish."""
    tokens = keycloak_tokens()
    id_token, refresh_token = str(tokens["id_token"]), str(tokens["refresh_token"])
    assert (claims(id_token)["typ"], claims(refresh_token)["typ"]) == ("ID", "Refresh")
    assert PUBLIC_URL in json.dumps(claims(id_token)["aud"])
    assert header(refresh_token)["alg"].startswith("HS")

    async with serve(FakeBookStack()) as server:
        id_response = await initialize(server, id_token)
        refresh_response = await initialize(server, refresh_token)

    assert (id_response.status_code, refresh_response.status_code) == (401, 401)
    [id_reason, refresh_reason] = refusals()
    assert id_reason.startswith(
        f"Bearer token rejected for client {AGENT}: missing required scopes (has []"
    )
    assert refresh_reason.startswith("Token validation failed: ")
    assert "JWKS" in refresh_reason


async def test_id_token_is_refused_for_its_type(refusals: Callable[[], list[str]]) -> None:
    """Its missing scopes aside, an ID token is refused as no access token."""
    id_token = str(keycloak_tokens()["id_token"])

    async with serve(FakeBookStack(), any_scope=True) as server:
        response = await initialize(server, id_token)

    assert response.status_code == 401
    [reason] = refusals()
    assert reason == (
        f"Bearer token rejected for client {AGENT}: not an access token (typ 'ID', "
        "expected 'Bearer')"
    )


async def test_token_without_a_required_scope_is_refused(
    refusals: Callable[[], list[str]],
) -> None:
    token = keycloak_token()

    async with serve(FakeBookStack(), oauth_required_scopes=("bookstack-admin",)) as server:
        refused = await initialize(server, token)
    async with serve(FakeBookStack()) as server:
        accepted = await initialize(server, token)

    assert refused.status_code == 401
    assert accepted.status_code == 200
    [reason] = refusals()
    assert reason.startswith(f"Bearer token rejected for client {AGENT}: missing required scopes")
    assert "bookstack-admin" in reason
