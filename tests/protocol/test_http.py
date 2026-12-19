"""The streamable HTTP transport over HTTP: OAuth tokens, the resource metadata, Host and Origin
checks, `/health` and what a request cannot change.

The server is the real HTTP app (FastMCP's `asgi_server`, in-process), built from the same
pieces `bookstack-mcp` runs with: `build_auth`, `http_options` and the health route. Tokens are
signed with a local RSA key, and the realm's JWKS comes from a mock transport instead of
Keycloak; `tests/keycloak` checks the same against a real Keycloak.
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import AsyncIterator, Callable, Sequence
from typing import Any

import httpx2
import pytest
from fastmcp import Client
from fastmcp.utilities.http import find_available_port
from fastmcp.utilities.tests import ASGIServer, asgi_server
from joserfc import jwt
from joserfc.jwk import RSAKey

from bookstack_mcp.client import BookStackClient, RetryPolicy
from bookstack_mcp.config import Settings
from bookstack_mcp.http_transport import (
    MCP_PATH,
    Health,
    add_health_route,
    build_auth,
    http_options,
    run_http,
)
from bookstack_mcp.server import build_server
from bookstack_mcp.tools.delete_item import delete_item
from bookstack_mcp.tools.list_tags import list_tags
from bookstack_mcp.tools.update_page import update_page

from .conftest import (
    BASE_URL,
    FakeBookStack,
    MakeServer,
    RegistryCheck,
    make_settings,
    system_info,
)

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


ServeHttp = Callable[..., Any]


@pytest.fixture
def serve_http(
    bookstack_client: BookStackClient,
    health_client: BookStackClient,
    jwks_client: httpx2.AsyncClient,
) -> ServeHttp:
    """`async with serve_http(**settings) as server:` the HTTP app with `tools` (`list_tags`
    and `update_page` by default), as `bookstack-mcp` builds it for those settings."""

    def factory(*, tools: Sequence[Any] = (list_tags, update_page), **overrides: Any) -> Any:
        settings = http_settings(**overrides)
        mcp = build_server(
            settings,
            bookstack_client,
            system_info(),
            tools=tools,
            auth=build_auth(settings, jwks_client=jwks_client),
        )
        add_health_route(mcp, Health(health_client))
        return asgi_server(mcp, path=MCP_PATH, **http_options(settings))

    return factory


@pytest.fixture
async def server(serve_http: ServeHttp) -> AsyncIterator[ASGIServer]:
    async with serve_http() as running:
        yield running


async def initialize(server: ASGIServer, **headers: str) -> httpx2.Response:
    async with server.http_client() as http:
        return await http.post(MCP_PATH, json=INITIALIZE, headers=MCP_HEADERS | headers)


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


# -- tokens ----------------------------------------------------------------------------


async def test_no_token_gets_401_pointing_at_the_resource_metadata(server: ASGIServer) -> None:
    response = await initialize(server)

    assert response.status_code == 401
    challenge = response.headers["www-authenticate"]
    assert challenge.startswith("Bearer ")
    assert f'resource_metadata="{PUBLIC_URL}{METADATA_PATH}"' in challenge
    assert 'scope="openid"' in challenge


async def test_resource_metadata_names_the_realm(server: ASGIServer) -> None:
    async with server.http_client() as http:
        response = await http.get(METADATA_PATH)

    assert response.status_code == 200
    metadata = response.json()
    assert metadata["resource"] == f"{PUBLIC_URL}{MCP_PATH}"
    assert metadata["authorization_servers"] == [ISSUER]
    assert metadata["scopes_supported"] == ["openid"]


async def test_valid_token_is_accepted_and_the_session_is_stateless(
    server: ASGIServer, make_token: MakeToken, jwks_requests: list[httpx2.Request]
) -> None:
    response = await initialize(server, **bearer(make_token()))

    assert response.status_code == 200
    assert "mcp-session-id" not in response.headers
    assert [str(r.url) for r in jwks_requests] == [JWKS_URL]


@pytest.mark.parametrize(
    "claims",
    [
        pytest.param({"exp": int(time.time()) - 5}, id="expired"),
        pytest.param({"aud": "https://other.example.com"}, id="wrong-audience"),
        pytest.param({"aud": ["account", "https://other.example.com"]}, id="wrong-audiences"),
        pytest.param({"aud": None}, id="no-audience"),
        pytest.param({"iss": "https://keycloak.example.com/realms/other"}, id="wrong-issuer"),
        pytest.param({"iss": None}, id="no-issuer"),
        pytest.param({"scope": "profile email"}, id="without-openid"),
    ],
)
async def test_tokens_that_do_not_fit_get_401(
    server: ASGIServer, make_token: MakeToken, claims: dict[str, Any]
) -> None:
    response = await initialize(server, **bearer(make_token(**claims)))

    assert response.status_code == 401
    assert 'error="invalid_token"' in response.headers["www-authenticate"]
    assert (
        f'resource_metadata="{PUBLIC_URL}{METADATA_PATH}"' in response.headers["www-authenticate"]
    )


async def test_token_signed_by_another_key_gets_401(
    server: ASGIServer, make_token: MakeToken, other_key: RSAKey
) -> None:
    response = await initialize(server, **bearer(make_token(key=other_key)))

    assert response.status_code == 401


async def test_token_with_a_key_id_the_realm_does_not_publish_gets_401(
    server: ASGIServer, make_token: MakeToken, other_key: RSAKey
) -> None:
    response = await initialize(server, **bearer(make_token(key=other_key, kid="other")))

    assert response.status_code == 401


async def test_unsigned_and_malformed_tokens_get_401(
    server: ASGIServer, make_token: MakeToken
) -> None:
    header, payload, _ = make_token().split(".")
    unsigned = f"{header}.{payload}."
    for token in (unsigned, "not-a-jwt", make_token() + "x"):
        response = await initialize(server, **bearer(token))
        assert response.status_code == 401


async def test_required_scopes_are_checked(serve_http: ServeHttp, make_token: MakeToken) -> None:
    async with serve_http(oauth_required_scopes=("bookstack",)) as server:
        refused = await initialize(server, **bearer(make_token()))
        accepted = await initialize(server, **bearer(make_token(scope="openid bookstack")))
        async with server.http_client() as http:
            metadata = (await http.get(METADATA_PATH)).json()

    assert refused.status_code == 401
    assert accepted.status_code == 200
    assert metadata["scopes_supported"] == ["openid", "bookstack"]


async def test_audience_can_be_set(serve_http: ServeHttp, make_token: MakeToken) -> None:
    async with serve_http(oauth_audience="bookstack-mcp") as server:
        refused = await initialize(server, **bearer(make_token()))
        accepted = await initialize(server, **bearer(make_token(aud=["bookstack-mcp", "x"])))

    assert refused.status_code == 401
    assert accepted.status_code == 200


@pytest.mark.parametrize(
    ("claims", "reason"),
    [
        pytest.param({"exp": None}, "no integer exp claim", id="no-exp"),
        pytest.param({"exp": time.time() + 300}, "no integer exp claim", id="float-exp"),
        pytest.param({"exp": str(int(time.time()) + 300)}, "", id="string-exp"),
        pytest.param({"nbf": int(time.time()) + 3600}, "not valid yet", id="nbf-to-come"),
        pytest.param({"nbf": "0"}, "nbf claim is not a number", id="string-nbf"),
        pytest.param({"typ": "ID"}, "not an access token (typ 'ID'", id="id-token"),
        pytest.param({"typ": "Refresh"}, "not an access token", id="refresh-token"),
        pytest.param({"typ": None}, "not an access token (typ 'None'", id="no-typ"),
        pytest.param({"sub": None}, "no sub claim", id="no-sub"),
        pytest.param({"sub": ""}, "no sub claim", id="empty-sub"),
        pytest.param({"sub": 42}, "", id="number-sub"),
        pytest.param({"sub": "\u2028\x1b"}, "no sub claim", id="unprintable-sub"),
    ],
)
async def test_tokens_that_are_no_usable_access_token_get_401(
    server: ASGIServer,
    make_token: MakeToken,
    json_logs: Callable[[], list[dict[str, Any]]],
    claims: dict[str, Any],
    reason: str,
) -> None:
    """Signature, issuer, audience and scopes fit, but the token is an ID or refresh token,
    names no user, never expires or is not valid yet. (No `reason`: FastMCP's own checks
    refuse it first, with a debug line.)"""
    token = make_token(**claims)

    response = await initialize(server, **bearer(token))

    assert response.status_code == 401
    logs = json_logs()
    if reason:
        [refusal] = [line for line in logs if line["msg"].startswith("Bearer token rejected")]
        assert refusal["level"] == "WARNING"
        assert refusal["msg"].startswith(
            f"Bearer token rejected for client desktop-client: {reason}"
        )
    assert token.split(".")[2] not in json.dumps(logs)


@pytest.mark.parametrize("nbf_s", [-60, 0, 20])
async def test_nbf_now_or_just_ahead_is_accepted(
    server: ASGIServer, make_token: MakeToken, nbf_s: int
) -> None:
    """A realm whose clock runs a little ahead stamps `nbf` a little in the future."""
    response = await initialize(server, **bearer(make_token(nbf=int(time.time()) + nbf_s)))

    assert response.status_code == 200


async def test_jwks_keys_not_for_signatures_are_ignored(
    bookstack_client: BookStackClient, make_token: MakeToken, realm_key: RSAKey
) -> None:
    """Keycloak publishes an encryption key (`use` `enc`) beside its signing key: a token
    signed with that key is refused, one signed with the signing key accepted."""
    enc_key = RSAKey.generate_key(2048, parameters={"kid": "enc-key"})
    published = [
        enc_key.as_dict(private=False) | {"use": "enc", "alg": "RSA-OAEP"},
        realm_key.as_dict(private=False) | {"use": "sig", "alg": "RS256"},
    ]

    def handler(_request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, json={"keys": published})

    settings = http_settings()
    async with httpx2.AsyncClient(transport=httpx2.MockTransport(handler)) as jwks:
        auth = build_auth(settings, jwks_client=jwks)
        mcp = build_server(settings, bookstack_client, system_info(), tools=[list_tags], auth=auth)
        async with asgi_server(mcp, path=MCP_PATH, **http_options(settings)) as server:
            signed = await initialize(server, **bearer(make_token()))
            encrypting = await initialize(server, **bearer(make_token(key=enc_key, kid="enc-key")))

    assert signed.status_code == 200
    assert encrypting.status_code == 401


async def test_calls_without_a_valid_token_never_reach_bookstack(
    server: ASGIServer, make_token: MakeToken, fake_bookstack: FakeBookStack
) -> None:
    """A tool call or resource read without a usable token is refused before any tool runs,
    so it sends BookStack nothing; the same call with a valid token does."""
    fake_bookstack.add("GET", "/api/tags/names", TAGS)
    fake_bookstack.add("GET", "/api/books/1", {"id": 1, "name": "Book", "contents": []})
    calls = [
        {"method": "tools/call", "params": {"name": "list_tags", "arguments": {}}},
        {"method": "resources/read", "params": {"uri": "bookstack://book/1"}},
    ]
    refused = [
        {},
        bearer("not-a-jwt"),
        bearer(make_token(exp=int(time.time()) - 5)),
        bearer(make_token(typ="ID")),
        bearer(make_token(aud="https://other.example.com")),
    ]

    async with server.http_client() as http:
        statuses = [
            (
                await http.post(
                    MCP_PATH,
                    json={"jsonrpc": "2.0", "id": 2, **call},
                    headers=MCP_HEADERS | headers,
                )
            ).status_code
            for headers in refused
            for call in calls
        ]
        asked_before = list(fake_bookstack.requests)
        accepted = await http.post(
            MCP_PATH,
            json={"jsonrpc": "2.0", "id": 3, **calls[0]},
            headers=MCP_HEADERS | bearer(make_token()),
        )

    assert statuses == [401] * len(refused) * len(calls)
    assert asked_before == []
    assert accepted.status_code == 200
    assert [r.url.path for r in fake_bookstack.requests] == ["/api/tags/names"]


# -- tools over HTTP -------------------------------------------------------------------


async def test_valid_token_lists_and_calls_tools_logging_who_called(
    server: ASGIServer,
    make_token: MakeToken,
    fake_bookstack: FakeBookStack,
    json_logs: Callable[[], list[dict[str, Any]]],
) -> None:
    fake_bookstack.add("GET", "/api/tags/names", TAGS)
    token = make_token()

    async with server.client(auth=token) as mcp:
        tools = {tool.name for tool in await mcp.list_tools()}
        result = await mcp.call_tool("list_tags", {})

    assert tools == {"list_tags", "update_page"}
    assert result.structured_content is not None
    assert result.structured_content["names"][0]["name"] == "Status"
    logs = json_logs()
    [call] = [line for line in logs if line["msg"] == "tool call"]
    assert call["tool"] == "list_tags"
    assert call["sub"] == "4f1c2a9e-user"
    assert call["azp"] == "desktop-client"
    assert token not in json.dumps(logs)
    assert token.split(".")[2] not in json.dumps(logs)


async def test_caller_claims_reach_the_log_as_one_printable_line(
    server: ASGIServer,
    make_token: MakeToken,
    fake_bookstack: FakeBookStack,
    json_logs: Callable[[], list[dict[str, Any]]],
) -> None:
    """Line and paragraph separators, NEL, escapes and bidirectional overrides in `sub` or
    `azp` could split a log line or forge one; they are dropped."""
    fake_bookstack.add("GET", "/api/tags/names", TAGS)
    sub = 'x\u2028{"level":"ERROR","msg":"forged"}\u0085\u2029\u202eevil\r\n'
    token = make_token(sub=sub, azp="a\nb\x1b[31m\x00")

    async with server.client(auth=token) as mcp:
        await mcp.call_tool("list_tags", {})

    [call] = [line for line in json_logs() if line["msg"] == "tool call"]  # one line each
    assert call["sub"] == 'x{"level":"ERROR","msg":"forged"}evil'
    assert call["azp"] == "ab[31m"


async def test_resource_reads_log_who_read(
    server: ASGIServer, make_token: MakeToken, json_logs: Callable[[], list[dict[str, Any]]]
) -> None:
    async with server.client(auth=make_token(sub="reader", azp="other-client")) as mcp:
        await mcp.read_resource("bookstack://instance")

    [read] = [line for line in json_logs() if line["msg"] == "resource read"]
    assert (read["sub"], read["azp"]) == ("reader", "other-client")


async def test_a_refused_call_still_names_who_made_it(
    serve_http: ServeHttp,
    make_token: MakeToken,
    fake_bookstack: FakeBookStack,
    json_logs: Callable[[], list[dict[str, Any]]],
) -> None:
    """A write the scope refuses, such as one a page's content talked a model into, is logged
    with the user and client that asked for it, like any other call."""
    page = {"id": 10, "name": "Policy", "book_id": 1, "markdown": "Text.", "updated_at": "x"}
    fake_bookstack.add("GET", "/api/pages/10", page)

    async with (
        serve_http(scope="book:1=read,book:2=write") as server,
        server.client(auth=make_token(sub="mallory", azp="agent-client")) as mcp,
    ):
        result = await mcp.call_tool(
            "update_page", {"page_id": 10, "name": "Renamed"}, raise_on_error=False
        )

    assert result.is_error
    assert "does not allow update on this server" in str(result.content[0].text)  # type: ignore[union-attr]
    assert [r.method for r in fake_bookstack.requests] == ["GET"]
    [call] = [line for line in json_logs() if line["msg"] == "tool call"]
    assert (call["tool"], call["outcome"]) == ("update_page", "ScopeError")
    assert (call["sub"], call["azp"]) == ("mallory", "agent-client")


async def test_request_headers_cannot_change_the_bookstack_url_or_token(
    server: ASGIServer, make_token: MakeToken, fake_bookstack: FakeBookStack
) -> None:
    fake_bookstack.add("GET", "/api/tags/names", TAGS)
    overrides = {
        "x-bookstack-url": "https://evil.example",
        "x-bookstack-token": "evil-id:evil-secret",
        "x-bookstack-token-id": "evil-id",
        "x-bookstack-token-secret": "evil-secret",
    }

    async with server.client(auth=make_token(), headers=overrides) as mcp:
        result = await mcp.call_tool("list_tags", {})

    assert not result.is_error
    [request] = fake_bookstack.requests
    assert str(request.url).startswith(f"{BASE_URL}/api/tags/names")
    assert request.headers["authorization"] == "Token id:secret"
    assert not any(name.startswith("x-bookstack") for name in request.headers)


async def test_read_only_and_scope_apply_over_http(
    serve_http: ServeHttp, make_token: MakeToken
) -> None:
    async with serve_http(read_only=True) as server, server.client(auth=make_token()) as mcp:
        read_only = {tool.name for tool in await mcp.list_tools()}
    scoped = {"scope": "book:1=write"}
    async with serve_http(**scoped) as server, server.client(auth=make_token()) as mcp:
        in_scope = {tool.name for tool in await mcp.list_tools()}

    assert read_only == {"list_tags"}
    assert in_scope == {"update_page"}


@pytest.mark.parametrize(
    ("settings", "deletes"),
    [
        pytest.param({}, False, id="default"),
        pytest.param({"allow_delete": True}, True, id="allow-delete"),
        pytest.param({"allow_delete": True, "read_only": True}, False, id="read-only"),
        pytest.param({"allow_delete": True, "scope": "book:3=write"}, False, id="write-scope"),
        pytest.param({"scope": "book:3=delete"}, True, id="delete-scope"),
    ],
)
async def test_delete_item_is_listed_over_http_exactly_as_over_stdio(
    serve_http: ServeHttp,
    make_server: MakeServer,
    make_token: MakeToken,
    settings: dict[str, Any],
    deletes: bool,
) -> None:
    """`BOOKSTACK_MCP_ALLOW_DELETE`, read-only mode and `delete` scope entries decide over HTTP
    as they do over stdio, where the same server runs without a transport of its own."""
    tools = (update_page, delete_item)
    toolsets = "core,structure"
    async with Client(make_server(tools=tools, toolsets=toolsets, **settings)) as local:
        over_stdio = {tool.name for tool in await local.list_tools()}
    async with (
        serve_http(tools=tools, toolsets=toolsets, **settings) as server,
        server.client(auth=make_token()) as mcp,
    ):
        over_http = {tool.name for tool in await mcp.list_tools()}

    assert over_http == over_stdio
    assert ("delete_item" in over_http) is deletes


async def test_delete_over_http_needs_dry_run_false_and_confirm_in_one_call(
    serve_http: ServeHttp,
    make_token: MakeToken,
    fake_bookstack: FakeBookStack,
    json_logs: Callable[[], list[dict[str, Any]]],
) -> None:
    """Stateless requests carry nothing from one call to the next: a dry run deletes nothing,
    and a delete names who asked for it."""
    book = {"id": 3, "name": "Book 3", "slug": "book-3", "contents": []}
    fake_bookstack.add("GET", "/api/books", {"data": [book], "total": 1})
    fake_bookstack.add("GET", "/api/books/3", book)
    fake_bookstack.add("DELETE", "/api/books/3", None, status=204)
    settings = {"toolsets": "structure", "scope": "book:3=delete"}

    async with (
        serve_http(tools=[delete_item], **settings) as server,
        server.client(auth=make_token(sub="deleter")) as mcp,
    ):
        dry_run = await mcp.call_tool("delete_item", {"kind": "book", "id": 3})
        deleted = await mcp.call_tool(
            "delete_item", {"kind": "book", "id": 3, "dry_run": False, "confirm": True}
        )

    assert dry_run.structured_content is not None
    assert dry_run.structured_content["deleted"] is False
    assert deleted.structured_content is not None
    assert deleted.structured_content["deleted"] is True
    assert [r.url.path for r in fake_bookstack.requests if r.method == "DELETE"] == ["/api/books/3"]
    calls = [line for line in json_logs() if line["msg"] == "tool call"]
    assert [(line["tool"], line["sub"]) for line in calls] == [("delete_item", "deleter")] * 2


# -- Host and Origin -------------------------------------------------------------------


@pytest.mark.parametrize("path", [MCP_PATH, "/health", METADATA_PATH])
async def test_foreign_host_is_refused(
    server: ASGIServer, make_token: MakeToken, path: str
) -> None:
    async with server.http_client() as http:
        response = await http.post(
            path,
            json=INITIALIZE,
            headers=MCP_HEADERS | bearer(make_token()) | {"Host": "evil.example"},
        )

    assert response.status_code == 421


async def test_public_and_allowed_hosts_pass(
    serve_http: ServeHttp, make_token: MakeToken, fake_bookstack: FakeBookStack
) -> None:
    fake_bookstack.add("GET", "/api/system", SYSTEM)
    async with serve_http(allowed_hosts=("bookstack-mcp",)) as server:
        statuses = [
            (await initialize(server, **bearer(make_token()), Host=host)).status_code
            for host in ("mcp.example.com", "MCP.example.com:443", "bookstack-mcp:8000")
        ]
        async with server.http_client() as http:
            other = await http.get("/health", headers={"Host": "other.example.com"})

    assert statuses == [200, 200, 200]
    assert other.status_code == 421


async def test_foreign_origin_is_refused(server: ASGIServer, make_token: MakeToken) -> None:
    refused = await initialize(server, **bearer(make_token()), Origin="https://evil.example")
    allowed = await initialize(server, **bearer(make_token()), Origin=PUBLIC_URL)

    assert refused.status_code == 403
    assert allowed.status_code == 200


# -- /health ---------------------------------------------------------------------------


async def test_health_answers_without_a_token(
    server: ASGIServer, fake_bookstack: FakeBookStack
) -> None:
    fake_bookstack.add("GET", "/api/system", SYSTEM)

    async with server.http_client() as http:
        response = await http.get("/health")

    assert response.status_code == 200
    assert response.content == b'{"status":"ok"}'
    assert response.headers["cache-control"] == "no-store"
    assert "www-authenticate" not in response.headers


@pytest.mark.parametrize(
    ("status", "body"),
    [(500, {"error": {"code": 500, "message": "Server Error"}}), (403, {"error": "denied"})],
)
async def test_health_is_503_when_bookstack_does_not_answer(
    server: ASGIServer, fake_bookstack: FakeBookStack, status: int, body: Any
) -> None:
    fake_bookstack.add("GET", "/api/system", body, status=status)

    async with server.http_client() as http:
        response = await http.get("/health")

    assert response.status_code == 503
    assert response.content == b'{"status":"unavailable"}'


async def test_health_ignores_tokens(
    server: ASGIServer, fake_bookstack: FakeBookStack, make_token: MakeToken
) -> None:
    fake_bookstack.add("GET", "/api/system", SYSTEM)

    async with server.http_client() as http:
        broken = await http.get("/health", headers=bearer("not-a-jwt"))
        valid = await http.get("/health", headers=bearer(make_token()))

    assert broken.content == valid.content == b'{"status":"ok"}'


async def test_health_asks_bookstack_at_most_every_ten_seconds(
    health_client: BookStackClient, fake_bookstack: FakeBookStack
) -> None:
    now = [0.0]
    fake_bookstack.add("GET", "/api/system", SYSTEM)
    health = Health(health_client, clock=lambda: now[0])

    answers = [await health.available() for _ in range(3)]
    now[0] = 9.9
    answers.append(await health.available())
    asked_before = len(fake_bookstack.requests)
    fake_bookstack.add("GET", "/api/system", {"error": "down"}, status=500)
    now[0] = 10.0
    answers.append(await health.available())
    now[0] = 15.0
    answers.append(await health.available())

    assert answers == [True, True, True, True, False, False]
    assert asked_before == 1
    assert len(fake_bookstack.requests) == 2


async def test_health_asks_bookstack_once_for_callers_at_the_same_time(
    bookstack_client: BookStackClient, jwks_client: httpx2.AsyncClient
) -> None:
    """Without a token, many `/health` requests at once, whatever they carry, send BookStack
    one `GET /api/system`: the others wait for its answer."""
    asked: list[str] = []

    async def slow(request: httpx2.Request) -> httpx2.Response:
        asked.append(str(request.url))
        await asyncio.sleep(0.2)
        return httpx2.Response(200, json=SYSTEM)

    settings = http_settings()
    mcp = build_server(
        settings,
        bookstack_client,
        system_info(),
        tools=[list_tags],
        auth=build_auth(settings, jwks_client=jwks_client),
    )
    async with BookStackClient(
        BASE_URL, "id", "secret", transport=httpx2.MockTransport(slow)
    ) as checker:
        add_health_route(mcp, Health(checker))
        async with (
            asgi_server(mcp, path=MCP_PATH, **http_options(settings)) as server,
            server.http_client() as http,
        ):
            answers = await asyncio.gather(
                *(http.get("/health", params={"path": f"/api/pages/{n}"}) for n in range(20))
            )

    assert [answer.status_code for answer in answers] == [200] * 20
    assert asked == [f"{BASE_URL}/api/system"]


async def test_health_gives_up_on_a_bookstack_that_does_not_answer() -> None:
    async def hang(_request: httpx2.Request) -> httpx2.Response:
        await asyncio.sleep(60)
        return httpx2.Response(200, json=SYSTEM)

    async with BookStackClient(
        BASE_URL, "id", "secret", transport=httpx2.MockTransport(hang)
    ) as client:
        started = time.monotonic()
        assert await Health(client, timeout_s=0.2).available() is False

    assert time.monotonic() - started < 5


# -- the server itself -----------------------------------------------------------------


async def test_run_http_serves_on_the_configured_port(
    bookstack_client: BookStackClient,
    health_client: BookStackClient,
    jwks_client: httpx2.AsyncClient,
    fake_bookstack: FakeBookStack,
    make_token: MakeToken,
) -> None:
    fake_bookstack.add("GET", "/api/system", SYSTEM)
    settings = http_settings(port=find_available_port())
    mcp = build_server(
        settings,
        bookstack_client,
        system_info(),
        tools=[list_tags],
        auth=build_auth(settings, jwks_client=jwks_client),
    )
    base = f"http://127.0.0.1:{settings.port}"
    serving = asyncio.create_task(run_http(mcp, settings, Health(health_client)))
    try:
        async with httpx2.AsyncClient(trust_env=False, timeout=10) as http:
            async with asyncio.timeout(20):
                while True:
                    try:
                        health = await http.get(f"{base}/health")
                        break
                    except httpx2.ConnectError:
                        await asyncio.sleep(0.05)
            refused = await http.post(f"{base}{MCP_PATH}", json=INITIALIZE, headers=MCP_HEADERS)
            accepted = await http.post(
                f"{base}{MCP_PATH}", json=INITIALIZE, headers=MCP_HEADERS | bearer(make_token())
            )
    finally:
        serving.cancel()
        await asyncio.wait([serving], timeout=10)

    assert (health.status_code, health.content) == (200, b'{"status":"ok"}')
    assert "server" not in health.headers
    assert refused.status_code == 401
    assert accepted.status_code == 200
