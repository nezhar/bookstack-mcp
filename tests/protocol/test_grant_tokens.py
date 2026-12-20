"""Grant tokens over HTTP: `Authorization: Bearer bsmcp_gt_...` runs a request under that
grant, checked against the store on every request."""

from __future__ import annotations

import json
from collections.abc import Callable, Sequence
from typing import Any

import httpx2
import pytest
from fastmcp.utilities.tests import asgi_server

from bookstack_mcp.accounts.store import Store
from bookstack_mcp.accounts.tokens import token_hash
from bookstack_mcp.client import BookStackClient
from bookstack_mcp.http_transport import MCP_PATH, build_auth, http_options
from bookstack_mcp.server import build_server
from bookstack_mcp.tools.list_tags import list_tags
from bookstack_mcp.tools.update_page import update_page

from .conftest import FakeBookStack, IssueGrant, StoreClock, system_info
from .http_helpers import (  # noqa: F401 - fixtures by name
    INITIALIZE,
    MCP_HEADERS,
    METADATA_PATH,
    PUBLIC_URL,
    TAGS,
    MakeToken,
    bearer,
    http_settings,
    jwks_client,
    jwks_requests,
    make_token,
    realm_key,
)


@pytest.fixture
def serve_grants(
    bookstack_client: BookStackClient, jwks_client: httpx2.AsyncClient, store: Store
) -> Any:
    def factory(*, tools: Sequence[Any] = (list_tags, update_page), **overrides: Any) -> Any:
        settings = http_settings(**overrides)
        mcp = build_server(
            settings,
            bookstack_client,
            system_info(),
            tools=tools,
            auth=build_auth(settings, jwks_client=jwks_client, store=store),
        )
        return asgi_server(mcp, path=MCP_PATH, **http_options(settings))

    return factory


async def post(server: Any, token: str) -> httpx2.Response:
    async with server.http_client() as http:
        response: httpx2.Response = await http.post(
            MCP_PATH, json=INITIALIZE, headers=MCP_HEADERS | bearer(token)
        )
    return response


async def status(server: Any, token: str) -> int:
    return (await post(server, token)).status_code


async def test_an_issued_grant_token_is_accepted(
    serve_grants: Any, issue_grant: IssueGrant
) -> None:
    token = await issue_grant("book:1=r", allowance="book:1=r")
    async with serve_grants() as server:
        assert await status(server, token) == 200


@pytest.mark.parametrize("token", ["bsmcp_gt_" + "A" * 43, "bsmcp_gt_", "bsmcp_gt_x"])
async def test_unknown_grant_tokens_get_401(serve_grants: Any, token: str) -> None:
    async with serve_grants() as server:
        response = await post(server, token)
    assert response.status_code == 401
    challenge = response.headers["www-authenticate"]
    assert 'error="invalid_token"' in challenge
    assert f'resource_metadata="{PUBLIC_URL}{METADATA_PATH}"' in challenge


async def test_revoking_ends_the_token_at_the_next_request(
    serve_grants: Any, issue_grant: IssueGrant, store: Store
) -> None:
    token = await issue_grant("book:1=r", allowance="book:1=r")
    async with serve_grants() as server:
        assert await status(server, token) == 200
        user = await store.user_by_name("bob")
        assert user is not None
        grant = (await store.grants_of(user.id))[0]
        await store.revoke_grant(grant.id, by=None)
        assert await status(server, token) == 401


async def test_rotating_ends_the_old_token(
    serve_grants: Any, issue_grant: IssueGrant, store: Store
) -> None:
    token = await issue_grant("book:1=r", allowance="book:1=r")
    user = await store.user_by_name("bob")
    assert user is not None
    grant = (await store.grants_of(user.id))[0]
    await store.issue_token(grant.id, b"\x09" * 32, expires_at=store.now() + 86400)
    async with serve_grants() as server:
        assert await status(server, token) == 401


async def test_a_disabled_owner_ends_the_token(
    serve_grants: Any, issue_grant: IssueGrant, store: Store
) -> None:
    token = await issue_grant("book:1=r", allowance="book:1=r")
    user = await store.user_by_name("bob")
    assert user is not None
    async with serve_grants() as server:
        assert await status(server, token) == 200
        await store.disable_user(user.id, by=None)
        assert await status(server, token) == 401


async def test_an_expired_grant_token_gets_401(serve_grants: Any, issue_grant: IssueGrant) -> None:
    token = await issue_grant("book:1=r", allowance="book:1=r", days=0)
    async with serve_grants() as server:
        assert await status(server, token) == 401


async def test_a_token_expires_while_the_server_runs(
    serve_grants: Any, issue_grant: IssueGrant, store_clock: StoreClock
) -> None:
    token = await issue_grant("book:1=r", allowance="book:1=r", days=1)
    async with serve_grants() as server:
        assert await status(server, token) == 200
        store_clock.now += 86400
        assert await status(server, token) == 401


async def test_keycloak_tokens_still_work(serve_grants: Any, make_token: MakeToken) -> None:
    async with serve_grants() as server:
        assert await status(server, make_token()) == 200


async def test_the_resource_metadata_is_unchanged(serve_grants: Any) -> None:
    async with serve_grants() as server, server.http_client() as http:
        metadata = (await http.get(METADATA_PATH)).json()
    assert metadata["scopes_supported"] == ["openid"]


async def test_a_grant_token_never_reaches_the_jwks(
    serve_grants: Any, issue_grant: IssueGrant, jwks_requests: list[httpx2.Request]
) -> None:
    token = await issue_grant("book:1=r", allowance="book:1=r")
    async with serve_grants() as server:
        await status(server, token)
        await status(server, "bsmcp_gt_" + "A" * 43)
    assert jwks_requests == []


async def test_without_a_store_grant_tokens_are_refused(
    bookstack_client: BookStackClient, jwks_client: httpx2.AsyncClient, issue_grant: IssueGrant
) -> None:
    token = await issue_grant("book:1=r", allowance="book:1=r")
    settings = http_settings()
    mcp = build_server(
        settings,
        bookstack_client,
        system_info(),
        tools=[list_tags],
        auth=build_auth(settings, jwks_client=jwks_client),
    )
    async with asgi_server(mcp, path=MCP_PATH, **http_options(settings)) as server:
        assert await status(server, token) == 401


async def test_the_token_hash_is_what_the_store_keeps(
    issue_grant: IssueGrant, store: Store
) -> None:
    token = await issue_grant("book:1=r", allowance="book:1=r")
    assert await store.active_grant(token_hash(token)) is not None


async def test_a_call_logs_the_grant_and_its_owner_never_the_token(
    serve_grants: Any,
    issue_grant: IssueGrant,
    store: Store,
    fake_bookstack: FakeBookStack,
    json_logs: Callable[[], list[dict[str, Any]]],
) -> None:
    fake_bookstack.add("GET", "/api/tags/names", TAGS)
    token = await issue_grant("book:1=r", role="admin")
    user = await store.user_by_name("bob")
    assert user is not None
    grant = (await store.grants_of(user.id))[0]

    async with serve_grants() as server, server.client(auth=token) as mcp:
        await mcp.call_tool("list_tags", {})
        async with server.http_client() as http:
            await http.post(
                MCP_PATH, json=INITIALIZE, headers=MCP_HEADERS | bearer("bsmcp_gt_" + "B" * 43)
            )

    logs = json.dumps(json_logs())
    [call] = [line for line in json_logs() if line["msg"] == "tool call"]
    assert (call["sub"], call["azp"]) == (f"user:{user.id}", f"grant:{grant.id}")
    for secret in (token, token_hash(token).hex(), "B" * 43):
        assert secret not in logs
    assert token.removeprefix("bsmcp_gt_") not in logs
