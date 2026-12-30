"""Grant tokens over HTTP: `Authorization: Bearer bsmcp_gt_...` runs a request under that
grant, checked against the store on every request."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable, Sequence
from typing import Any

import httpx2
import pytest
from fastmcp.utilities.tests import asgi_server
from pydantic import BaseModel

from bookstack_mcp.accounts.store import Store
from bookstack_mcp.accounts.tokens import token_hash
from bookstack_mcp.client import BookStackClient
from bookstack_mcp.config import Toolset, parse_grant
from bookstack_mcp.http_transport import MCP_PATH, build_auth, http_options
from bookstack_mcp.server import build_server
from bookstack_mcp.tools import CurrentDeps, Deps, tool
from bookstack_mcp.tools.create_page import create_page
from bookstack_mcp.tools.delete_item import delete_item
from bookstack_mcp.tools.list_tags import list_tags
from bookstack_mcp.tools.read_page import read_page
from bookstack_mcp.tools.update_page import update_page

from .conftest import SECRET, FakeBookStack, IssueGrant, StoreClock, page, system_info
from .http_helpers import (  # noqa: F401 - fixtures by name
    INITIALIZE,
    MCP_HEADERS,
    METADATA_PATH,
    PUBLIC_URL,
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
    fake_bookstack.add("GET", "/api/pages/4", page(4, 1))
    token = await issue_grant("book:1=r", role="admin")
    user = await store.user_by_name("bob")
    assert user is not None
    grant = (await store.grants_of(user.id))[0]

    async with serve_grants(tools=[read_page]) as server, server.client(auth=token) as mcp:
        await mcp.call_tool("read_page", {"page_id": 4})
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


# -- the request's scope and tool list ---------------------------------------------------


async def tool_names(server: Any, token: str) -> set[str]:
    async with server.client(auth=token) as mcp:
        return {tool.name for tool in await mcp.list_tools()}


async def test_tools_list_follows_the_grant(serve_grants: Any, issue_grant: IssueGrant) -> None:
    reader = await issue_grant("book:1=r", allowance="book:1=rcu")
    writer = await issue_grant("book:1=ru", allowance="book:1=rcu", username="eve")
    async with serve_grants() as server:
        assert await tool_names(server, reader) == set()  # list_tags: instance-wide; no c or u
        assert await tool_names(server, writer) == {"update_page"}


async def test_the_allowance_caps_the_grant(serve_grants: Any, issue_grant: IssueGrant) -> None:
    token = await issue_grant("book:1=ru", allowance="book:1=r")
    async with serve_grants() as server:
        assert "update_page" not in await tool_names(server, token)


async def test_a_hidden_tool_is_refused_like_an_unknown_one(
    serve_grants: Any, issue_grant: IssueGrant, fake_bookstack: FakeBookStack
) -> None:
    token = await issue_grant("book:1=r", allowance="book:1=r")
    async with serve_grants() as server, server.client(auth=token) as mcp:
        with pytest.raises(Exception) as hidden:
            await mcp.call_tool("update_page", {"page_id": 3, "markdown": "x"})
        with pytest.raises(Exception) as unknown:
            await mcp.call_tool("no_such_tool", {})
        with pytest.raises(Exception) as instance_wide:
            await mcp.call_tool("list_tags", {})
    assert type(hidden.value) is type(unknown.value) is type(instance_wide.value)
    assert str(hidden.value).replace("update_page", "X") == str(unknown.value).replace(
        "no_such_tool", "X"
    )
    assert str(instance_wide.value).replace("list_tags", "X") == str(unknown.value).replace(
        "no_such_tool", "X"
    )
    assert fake_bookstack.requests == []  # nothing reached BookStack


async def test_tool_checks_use_the_intersection(
    serve_grants: Any, issue_grant: IssueGrant, fake_bookstack: FakeBookStack
) -> None:
    # Page 4 is in chapter 8: the grant gives ru through book 1, the allowance only r through
    # its chapter entry, so the update is refused and the refusal names the allowance.
    fake_bookstack.add("GET", "/api/pages/4", page(4, 1, chapter_id=8))
    token = await issue_grant("book:1=ru", allowance="book:1=ru,chapter:8=r")
    async with serve_grants() as server, server.client(auth=token) as mcp:
        result = await mcp.call_tool(
            "update_page", {"page_id": 4, "markdown": "new"}, raise_on_error=False
        )
    assert result.is_error
    assert "allowance" in result.content[0].text  # type: ignore[union-attr]
    assert [r.method for r in fake_bookstack.requests] == ["GET"]


async def test_a_lower_allowance_applies_at_the_next_request(
    serve_grants: Any, issue_grant: IssueGrant, store: Store
) -> None:
    token = await issue_grant("book:1=ru", allowance="book:1=ru")
    async with serve_grants() as server:
        assert "update_page" in await tool_names(server, token)
        bob = await store.user_by_name("bob")
        assert bob is not None
        await store.set_allowance(bob.id, parse_grant("book:1=r"), {}, by=None)
        assert "update_page" not in await tool_names(server, token)


async def test_an_edited_grant_applies_at_the_next_call(
    serve_grants: Any, issue_grant: IssueGrant, store: Store, fake_bookstack: FakeBookStack
) -> None:
    # The same client session: the next call is a new HTTP request, checked on fresh entries.
    fake_bookstack.add("GET", "/api/pages/4", page(4, 2))
    token = await issue_grant("book:1=r,book:2=r", allowance="book:1=r,book:2=r")
    bob = await store.user_by_name("bob")
    assert bob is not None
    grant = (await store.grants_of(bob.id))[0]
    async with (
        serve_grants(tools=[read_page]) as server,
        server.client(auth=token) as mcp,
    ):
        assert not (await mcp.call_tool("read_page", {"page_id": 4})).is_error
        await store.set_grant_entries(grant.id, parse_grant("book:1=r"), {})
        result = await mcp.call_tool("read_page", {"page_id": 4}, raise_on_error=False)
    assert result.is_error
    assert "not found" in result.content[0].text.lower()  # type: ignore[union-attr]


async def test_a_grant_narrower_than_the_env_refuses_a_call_outside_it(
    serve_grants: Any, issue_grant: IssueGrant, fake_bookstack: FakeBookStack
) -> None:
    # The env grant reads books 1 and 2, the grant token only book 1: page 5 in book 2 must
    # look missing over the grant token, as it would without the env grant reading it.
    fake_bookstack.add("GET", "/api/pages/5", page(5, 2))
    token = await issue_grant("book:1=r", role="admin")
    async with (
        serve_grants(tools=[read_page], grant="book:1=r,book:2=r") as server,
        server.client(auth=token) as mcp,
    ):
        result = await mcp.call_tool("read_page", {"page_id": 5}, raise_on_error=False)
    assert result.is_error
    text = result.content[0].text  # type: ignore[union-attr]
    assert "Page not found" in text
    assert SECRET not in text


async def test_a_grant_request_whose_scope_cannot_be_built_is_refused(
    serve_grants: Any,
    issue_grant: IssueGrant,
    fake_bookstack: FakeBookStack,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Fail closed: an error building the request's scope never falls back to the env grant.
    import bookstack_mcp.tools._base as base

    def broken(active: Any) -> Any:
        raise RuntimeError("the layers could not be built")

    monkeypatch.setattr(base, "layers_for", broken)
    fake_bookstack.add("GET", "/api/pages/4", page(4, 1))
    token = await issue_grant("book:1=r", role="admin")
    async with (
        serve_grants(tools=[read_page]) as server,
        server.client(auth=token) as mcp,
    ):
        with pytest.raises(Exception) as listing:
            await mcp.list_tools()
        with pytest.raises(Exception) as calling:
            await mcp.call_tool("read_page", {"page_id": 4})
    assert "Internal server error" in str(listing.value)
    assert "Internal server error" in str(calling.value)
    assert fake_bookstack.requests == []


async def test_keycloak_requests_keep_the_env_grant(
    serve_grants: Any, make_token: MakeToken
) -> None:
    async with serve_grants(grant="book:1=ru") as server:
        assert await tool_names(server, make_token()) == {"update_page"}


async def test_the_env_grant_caps_a_grant_token(serve_grants: Any, issue_grant: IssueGrant) -> None:
    token = await issue_grant("book:1=ru", role="admin")  # admins have no allowance
    async with serve_grants(grant="book:1=r") as server:
        assert await tool_names(server, token) == set()
    async with serve_grants(grant="book:1=rcu") as server:
        assert await tool_names(server, token) == {"update_page"}


async def test_the_call_log_names_user_and_grant(
    serve_grants: Any,
    issue_grant: IssueGrant,
    fake_bookstack: FakeBookStack,
    json_logs: Callable[[], list[dict[str, Any]]],
) -> None:
    fake_bookstack.add("GET", "/api/pages/4", page(4, 1, chapter_id=8))
    token = await issue_grant("book:1=ru", allowance="book:1=ru,chapter:8=r")
    async with serve_grants() as server, server.client(auth=token) as mcp:
        await mcp.call_tool("update_page", {"page_id": 4, "markdown": "x"}, raise_on_error=False)
    logs = json_logs()
    [line] = [entry for entry in logs if entry["msg"] == "tool call"]
    assert line["sub"].startswith("user:") and line["azp"].startswith("grant:")
    assert token not in json.dumps(logs)


# -- resources and prompts ---------------------------------------------------------------


async def test_resources_honour_the_grant(
    serve_grants: Any, issue_grant: IssueGrant, fake_bookstack: FakeBookStack
) -> None:
    fake_bookstack.add("GET", "/api/pages/4", page(4, 1))
    fake_bookstack.add("GET", "/api/pages/5", page(5, 2))
    token = await issue_grant("book:1=r", allowance="book:1=r,book:2=r")
    async with (
        serve_grants(grant="book:1=rcu,book:2=rcu") as server,
        server.client(auth=token) as mcp,
    ):
        [inside] = await mcp.read_resource("bookstack://page/4")
        with pytest.raises(Exception) as outside:
            await mcp.read_resource("bookstack://page/5")
        [info] = await mcp.read_resource("bookstack://instance")
    assert "content of page 4" in inside.text  # type: ignore[union-attr]
    assert "Page not found" in str(outside.value)
    assert SECRET not in str(outside.value)
    assert json.loads(info.text)["scope"] == ["book:1=r"]  # type: ignore[union-attr]


async def test_keycloak_resources_keep_the_env_grant(
    serve_grants: Any, make_token: MakeToken, fake_bookstack: FakeBookStack
) -> None:
    fake_bookstack.add("GET", "/api/pages/5", page(5, 2))
    async with (
        serve_grants(grant="book:1=rcu,book:2=r") as server,
        server.client(auth=make_token()) as mcp,
    ):
        [content] = await mcp.read_resource("bookstack://page/5")
        [info] = await mcp.read_resource("bookstack://instance")
    assert "content of page 5" in content.text  # type: ignore[union-attr]
    assert json.loads(info.text)["scope"] == ["book:1=rcu", "book:2=r"]  # type: ignore[union-attr]


async def test_a_prompt_names_only_the_requests_tools(
    serve_grants: Any, issue_grant: IssueGrant, make_token: MakeToken
) -> None:
    tools = (list_tags, update_page, create_page)
    reader = await issue_grant("book:1=r", allowance="book:1=rcu")
    arguments = {"topic": "Backups", "book_id": "1"}
    async with serve_grants(tools=tools) as server:
        async with server.client(auth=reader) as mcp:
            under_grant = (await mcp.get_prompt("draft-page", arguments)).messages[0]
        async with server.client(auth=make_token()) as mcp:
            under_keycloak = (await mcp.get_prompt("draft-page", arguments)).messages[0]
    text = under_grant.content.text  # type: ignore[union-attr]
    assert "create_page" not in text and "list_tags" not in text
    assert "may not create pages" in text
    keycloak_text = under_keycloak.content.text  # type: ignore[union-attr]
    assert "create_page" in keycloak_text and "list_tags" in keycloak_text


# -- concurrency ---------------------------------------------------------------------------


class Entries(BaseModel):
    entries: list[str]


both_started = asyncio.Event()
started: list[str] = []


@tool(Toolset.CORE)
async def grant_entries(label: str, deps: Deps = CurrentDeps()) -> Entries:
    """Wait until two calls run, then return the scope's entries (a test double)."""
    started.append(label)
    if len(started) == 2:
        both_started.set()
    await asyncio.wait_for(both_started.wait(), timeout=5)
    return Entries(entries=deps.scope.describe())


async def test_interleaved_requests_keep_their_own_scope(
    serve_grants: Any, issue_grant: IssueGrant
) -> None:
    both_started.clear()
    started.clear()
    first = await issue_grant("book:1=r", allowance="book:1=r,book:2=r")
    second = await issue_grant("book:2=r", allowance="book:1=r,book:2=r", username="eve")

    async def entries(server: Any, token: str, label: str) -> list[str]:
        async with server.client(auth=token) as mcp:
            result = await mcp.call_tool("grant_entries", {"label": label})
        return list(result.structured_content["entries"])  # type: ignore[index]

    async with serve_grants(tools=[grant_entries]) as server:
        a, b = await asyncio.gather(entries(server, first, "a"), entries(server, second, "b"))
    assert started == ["a", "b"] or started == ["b", "a"]
    assert (a, b) == (["book:1=r"], ["book:2=r"])


# -- deletes, read-only mode and what the instance resource reports ----------------------


async def test_deletes_follow_the_grant_within_allow_delete(
    serve_grants: Any, issue_grant: IssueGrant
) -> None:
    without_d = await issue_grant("book:1=rcu", allowance="book:1=rcud")
    with_d = await issue_grant("book:1=rd", allowance="book:1=rcud", username="eve")
    tools = [read_page, delete_item]
    async with serve_grants(tools=tools, toolsets="core,structure", allow_delete=True) as server:
        assert await tool_names(server, without_d) == {"read_page"}
        assert await tool_names(server, with_d) == {"read_page", "delete_item"}
        async with server.client(auth=without_d) as mcp:
            result = await mcp.call_tool(
                "delete_item", {"kind": "page", "id": 4}, raise_on_error=False
            )
    assert result.is_error
    assert result.content[0].text == "Unknown tool: 'delete_item'"  # type: ignore[union-attr]


async def test_without_allow_delete_no_grant_lists_delete_item(
    serve_grants: Any, issue_grant: IssueGrant
) -> None:
    token = await issue_grant("book:1=rd", allowance="book:1=rcud")
    async with serve_grants(tools=[read_page, delete_item], toolsets="core,structure") as server:
        assert await tool_names(server, token) == {"read_page"}


async def test_read_only_mode_holds_for_grant_tokens(
    serve_grants: Any, issue_grant: IssueGrant, fake_bookstack: FakeBookStack
) -> None:
    token = await issue_grant("book:1=rcud", allowance="book:1=rcud")
    async with (
        serve_grants(
            tools=[read_page, update_page, delete_item],
            toolsets="core,structure",
            read_only=True,
            allow_delete=True,
        ) as server,
        server.client(auth=token) as mcp,
    ):
        assert {t.name for t in await mcp.list_tools()} == {"read_page"}
        result = await mcp.call_tool(
            "update_page", {"page_id": 4, "markdown": "x"}, raise_on_error=False
        )
        [info] = await mcp.read_resource("bookstack://instance")
    assert result.is_error
    assert result.content[0].text == "Unknown tool: 'update_page'"  # type: ignore[union-attr]
    assert fake_bookstack.requests == []
    reported = json.loads(info.text)  # type: ignore[union-attr]
    assert (reported["read_only"], reported["allow_delete"]) == (True, False)
    assert reported["scope"] == ["book:1=r"]


async def test_the_instance_resource_reports_what_applies_to_the_request(
    serve_grants: Any, issue_grant: IssueGrant, make_token: MakeToken
) -> None:
    reader = await issue_grant("book:1=r", allowance="book:1=rcud")
    deleter = await issue_grant("book:1=rd", allowance="book:1=rcud", username="eve")
    tools = (read_page, update_page, delete_item)
    settings = {"toolsets": "core,structure", "allow_delete": True}

    async def instance(server: Any, token: str) -> dict[str, Any]:
        async with server.client(auth=token) as mcp:
            [info] = await mcp.read_resource("bookstack://instance")
        return dict(json.loads(info.text))  # type: ignore[union-attr]

    async with serve_grants(tools=tools, **settings) as server:
        as_reader = await instance(server, reader)
        as_deleter = await instance(server, deleter)
        as_keycloak = await instance(server, make_token())
    # The reader is listed read_page alone; delete_item is the structure toolset's.
    assert as_reader["toolsets"] == ["core"]
    assert (as_reader["read_only"], as_reader["allow_delete"]) == (True, False)
    assert as_reader["scope"] == ["book:1=r"]
    assert as_deleter["toolsets"] == ["core", "structure"]
    assert (as_deleter["read_only"], as_deleter["allow_delete"]) == (True, True)
    assert as_deleter["scope"] == ["book:1=rd"]
    assert as_keycloak["toolsets"] == ["core", "structure"]
    assert (as_keycloak["read_only"], as_keycloak["allow_delete"]) == (False, True)
    assert as_keycloak["scope"] is None


async def test_a_refusal_by_the_server_names_none_of_its_settings(
    serve_grants: Any, issue_grant: IssueGrant, fake_bookstack: FakeBookStack
) -> None:
    fake_bookstack.add("GET", "/api/pages/4", page(4, 1))
    token = await issue_grant("book:1=ru", role="admin")
    async with (
        serve_grants(grant="book:1=r,book:2=ru") as server,
        server.client(auth=token) as mcp,
    ):
        # Book 1: the grant gives ru, the env grant only r; the server refuses the update.
        result = await mcp.call_tool(
            "update_page", {"page_id": 4, "markdown": "x"}, raise_on_error=False
        )
    text = result.content[0].text  # type: ignore[union-attr]
    assert result.is_error
    assert "the server does not allow this" in text
    for word in ("BOOKSTACK_MCP", "operator", "entry such as"):
        assert word not in text
