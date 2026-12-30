"""The built-in OAuth server over the real HTTP app: registration, consent, tokens, and what
ends a connection."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import html
import json
import re
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, parse_qsl, urlencode, urlsplit

import httpx2
import pytest

from bookstack_mcp.accounts.connections import (
    ACCESS_S,
    CODE_S,
    ENDED_KEEP_S,
    REFRESH_S,
    REUSE_GRACE_S,
    UNUSED_CLIENT_S,
    Connections,
)
from bookstack_mcp.accounts.store import Store
from bookstack_mcp.accounts.throttle import LoginThrottle
from bookstack_mcp.client import BookStackClient
from bookstack_mcp.config import parse_grant
from bookstack_mcp.http_transport import MCP_PATH, build_auth, http_options
from bookstack_mcp.oauth import REGISTRATIONS_PER_HOUR, add_oauth_routes, redirect_origin
from bookstack_mcp.scope import Scope
from bookstack_mcp.server import build_server
from bookstack_mcp.tools.read_page import read_page
from bookstack_mcp.ui.app import Ui, add_ui_routes, make_templates

from .conftest import FakeBookStack, StoreClock, make_settings, system_info
from .ui_helpers import UiClient, make_user

PUBLIC = "http://bookstack-mcp.localhost:8000"
CALLBACK = "http://localhost:50830/callback"
PASSWORD = "correct horse battery"  # noqa: S105
VERIFIER = "v" * 43
CHALLENGE = (
    base64.urlsafe_b64encode(hashlib.sha256(VERIFIER.encode()).digest()).rstrip(b"=").decode()
)


@pytest.fixture
async def ui(
    bookstack_client: BookStackClient, store: Store, tmp_path: Path
) -> AsyncIterator[UiClient]:
    db_path = tmp_path / "store.sqlite3"
    settings = make_settings(transport="http", public_url=PUBLIC, db_path=str(db_path))
    scope = Scope.from_settings(settings, bookstack_client)
    mcp = build_server(
        settings,
        bookstack_client,
        system_info(),
        tools=[read_page],
        scope=scope,
        auth=build_auth(settings, store=store),
    )
    state = Ui(settings, store, bookstack_client, scope, LoginThrottle(), make_templates())
    add_ui_routes(mcp, state)
    add_oauth_routes(mcp, settings, Connections(store))
    app = mcp.http_app(path=MCP_PATH, **http_options(settings))
    started, done = asyncio.Event(), asyncio.Event()

    async def lifespan() -> None:  # entered and left in one task, as its task group needs
        async with app.router.lifespan_context(app):
            started.set()
            await done.wait()

    running = asyncio.create_task(lifespan())
    await started.wait()
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app), base_url=PUBLIC, follow_redirects=False
    ) as http:
        yield UiClient(http, store, db_path, state)
    done.set()
    await running


async def sign_in(ui: UiClient, back: str = "") -> httpx2.Response:
    page = await ui.http.get("/admin/login", params={"next": back} if back else None)
    fields = dict(re.findall(r'name="(login|next)" value="([^"]*)"', page.text))
    fields = {name: value.replace("&amp;", "&") for name, value in fields.items()}
    return await ui.http.post(
        "/admin/login",
        data={"username": "bob", "password": PASSWORD, **fields},
        headers={"Origin": PUBLIC},
    )


async def with_grant(ui: UiClient, entries: str = "book:1=r", owner: str = "bob") -> int:
    user = await ui.store.user_by_name(owner) or await make_user(ui.store, owner, PASSWORD)
    await ui.store.set_allowance(user.id, parse_grant("book:1=rcu"), {}, by=None)
    grant = await ui.store.create_grant(user.id, f"{owner}'s laptop")
    await ui.store.set_grant_entries(grant.id, parse_grant(entries), {})
    return grant.id


async def register(ui: UiClient, *uris: str, name: str = "Claude Code") -> httpx2.Response:
    body = {"client_name": name, "redirect_uris": list(uris) or [CALLBACK]}
    return await ui.http.post("/oauth/register", json=body)


def asking(client_id: str, **change: str | None) -> dict[str, str]:
    params: dict[str, str | None] = {
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": CALLBACK,
        "code_challenge": CHALLENGE,
        "code_challenge_method": "S256",
        "state": "s&t=1",
        "scope": "bookstack",
        "resource": f"{PUBLIC}/mcp",
        **change,
    }
    return {name: value for name, value in params.items() if value is not None}


async def decide(ui: UiClient, params: dict[str, str], **form: str) -> httpx2.Response:
    page = await ui.http.get("/admin/authorize", params=params)
    assert page.status_code == 200, page.text
    return await ui.http.post(
        "/admin/authorize",
        data={**params, "csrf": ui.csrf(page), **form},
        headers={"Origin": PUBLIC},
    )


def answer(response: httpx2.Response) -> dict[str, str]:
    assert response.status_code == 303, response.text
    parts = urlsplit(response.headers["location"])
    assert f"{parts.scheme}://{parts.netloc}{parts.path}" == CALLBACK
    return {name: values[0] for name, values in parse_qs(parts.query).items()}


async def get_code(ui: UiClient, grant_id: int) -> tuple[str, str]:
    client_id = (await register(ui)).json()["client_id"]
    await sign_in(ui)
    approved = await decide(ui, asking(client_id), decision="approve", grant=str(grant_id))
    return client_id, answer(approved)["code"]


async def exchange(ui: UiClient, client_id: str, code: str, **change: str) -> httpx2.Response:
    form = {
        "grant_type": "authorization_code",
        "client_id": client_id,
        "code": code,
        "redirect_uri": CALLBACK,
        "code_verifier": VERIFIER,
        **change,
    }
    return await ui.http.post("/oauth/token", data=form)


async def renew(ui: UiClient, client_id: str, token: str) -> httpx2.Response:
    form = {"grant_type": "refresh_token", "client_id": client_id, "refresh_token": token}
    return await ui.http.post("/oauth/token", data=form)


async def connect(ui: UiClient, grant_id: int) -> tuple[str, dict[str, Any]]:
    client_id, code = await get_code(ui, grant_id)
    response = await exchange(ui, client_id, code)
    assert response.status_code == 200, response.text
    return client_id, response.json()


async def mcp_status(ui: UiClient, token: str | None) -> int:
    headers = {"Accept": "application/json, text/event-stream"}
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    call = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    return (await ui.http.post("/mcp", json=call, headers=headers)).status_code


async def audited(store: Store) -> list[str]:
    return [row.action for row in await store.audit_rows(offset=0, count=50)]


# -- discovery and registration ----------------------------------------------------------


async def test_discovery_leads_from_the_401_to_every_endpoint(ui: UiClient) -> None:
    refused = await ui.http.post("/mcp", json={})
    assert refused.status_code == 401
    found = re.search(r'resource_metadata="([^"]+)"', refused.headers["www-authenticate"])
    assert found and found.group(1).startswith(PUBLIC)
    resource = (await ui.http.get(urlsplit(found.group(1)).path)).json()
    assert resource["resource"] == f"{PUBLIC}/mcp"
    assert resource["scopes_supported"] == ["bookstack"]
    server = (await ui.http.get("/.well-known/oauth-authorization-server")).json()
    assert [server["issuer"]] == resource["authorization_servers"]
    assert server["code_challenge_methods_supported"] == ["S256"]
    assert server["token_endpoint_auth_methods_supported"] == ["none"]
    for name in ("authorization", "token", "registration", "revocation"):
        assert server[f"{name}_endpoint"].startswith(f"{PUBLIC}/")


async def test_registering_gives_a_public_client(ui: UiClient) -> None:
    response = await register(ui, name="Evil\u202e\nname" + "x" * 200)
    assert response.status_code == 201 and response.headers["cache-control"] == "no-store"
    body = response.json()
    assert body["token_endpoint_auth_method"] == "none"  # noqa: S105
    assert "client_secret" not in body
    assert body["client_name"].startswith("Evilname") and len(body["client_name"]) == 100


@pytest.mark.parametrize(
    "uri",
    [
        "http://example.com/cb",
        "http://localhost.example.com/cb",
        "http://bookstack-mcp.localhost:8000/admin",
        "javascript:alert(1)",
        "cursor://callback",
        "https://user@example.com/cb",
        "https://example.com/cb#x",
        "https://example.com;script-src/cb",
        "https://exa mple.com/cb",
        "https://example.com\\@evil.com/",
        "https://",
        "https://example.com:99999/",
        "//example.com/",
        "http://[::1]:80/",
    ],
)
async def test_other_redirect_uris_are_refused(ui: UiClient, uri: str) -> None:
    response = await register(ui, CALLBACK, uri)
    assert response.status_code == 400 and response.json()["error"] == "invalid_redirect_uri"


@pytest.mark.parametrize("body", [b"", b"[]", b"{", b'{"redirect_uris": []}', b"[" * 30000])
async def test_broken_registrations_are_refused(ui: UiClient, body: bytes) -> None:
    headers = {"Content-Type": "application/json"}
    response = await ui.http.post("/oauth/register", content=body, headers=headers)
    assert response.status_code == 400


async def test_registrations_are_limited(ui: UiClient, monkeypatch: pytest.MonkeyPatch) -> None:
    for _ in range(REGISTRATIONS_PER_HOUR):
        assert (await register(ui)).status_code == 201
    assert (await register(ui)).status_code == 429


async def test_unapproved_clients_are_bounded(
    store: Store, store_clock: StoreClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("bookstack_mcp.accounts.connections.MAX_UNUSED_CLIENTS", 1)
    connections = Connections(store)
    first = await connections.register_client("one", [CALLBACK])
    with pytest.raises(Exception, match="at most 1"):
        await connections.register_client("two", [CALLBACK])
    store_clock.now += UNUSED_CLIENT_S + 1
    await connections.register_client("three", [CALLBACK])
    assert await connections.client(first.id) is None


def test_redirect_origin() -> None:
    assert redirect_origin("http://127.0.0.1:1234/x?y=1") == "http://127.0.0.1:1234"
    assert redirect_origin("https://claude.ai/api/cb") == "https://claude.ai"


# -- consent -----------------------------------------------------------------------------


async def test_the_whole_flow_gives_the_grants_rights(
    ui: UiClient, fake_bookstack: FakeBookStack
) -> None:
    grant_id = await with_grant(ui)
    client_id = (await register(ui)).json()["client_id"]
    params = asking(client_id, redirect_uri="http://localhost:50830/callback")
    first = await ui.http.get("/admin/authorize", params=params)
    assert first.status_code == 303  # not signed in: the sign-in page keeps the request
    login = urlsplit(first.headers["location"])
    assert login.path == "/admin/login"
    back = await sign_in(ui, parse_qs(login.query)["next"][0])
    target = urlsplit(back.headers["location"])
    assert target.path == "/admin/authorize"
    assert {k: v[0] for k, v in parse_qs(target.query).items()} == params
    page = await ui.http.get(back.headers["location"])
    assert "Claude Code" in page.text and "http://localhost:50830" in page.text
    assert "bob&#39;s laptop" in page.text
    given = answer(await decide(ui, params, decision="approve", grant=str(grant_id)))
    assert given["state"] == "s&t=1" and given["iss"] == f"{PUBLIC}/"
    response = await exchange(ui, client_id, given["code"], resource=f"{PUBLIC}/mcp")
    assert response.headers["cache-control"] == "no-store"
    tokens = response.json()
    assert tokens["expires_in"] == ACCESS_S
    assert tokens["token_type"] == "Bearer"  # noqa: S105
    assert await mcp_status(ui, tokens["access_token"]) == 200
    assert await mcp_status(ui, tokens["refresh_token"]) == 401
    fake_bookstack.add("GET", "/api/pages/9", {"id": 9, "book_id": 2, "name": "Other"})
    call = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": "read_page", "arguments": {"page_id": 9}},
    }
    outside = await ui.http.post(
        "/mcp",
        json=call,
        headers={
            "Accept": "application/json, text/event-stream",
            "Authorization": f"Bearer {tokens['access_token']}",
        },
    )
    assert '"isError":true' in outside.text and "Page not found" in outside.text
    listed = await ui.http.get(f"/admin/grants/{grant_id}")
    assert "Claude Code" in listed.text and "Disconnect client" in listed.text
    assert "client_connected" in await audited(ui.store)


async def test_the_consent_page_may_post_on_to_the_client_only(ui: UiClient) -> None:
    await with_grant(ui)
    client_id = (await register(ui)).json()["client_id"]
    await sign_in(ui)
    page = await ui.http.get("/admin/authorize", params=asking(client_id))
    policy = page.headers["content-security-policy"]
    assert "form-action 'self' http://localhost:50830;" in policy
    assert "default-src 'none'" in policy and "frame-ancestors 'none'" in policy
    other = await ui.http.get("/admin/grants")
    assert "form-action 'self';" in other.headers["content-security-policy"]


async def test_denying_gives_no_code(ui: UiClient) -> None:
    grant_id = await with_grant(ui)
    client_id = (await register(ui)).json()["client_id"]
    await sign_in(ui)
    given = answer(await decide(ui, asking(client_id), decision="deny", grant=str(grant_id)))
    assert given["error"] == "access_denied" and "code" not in given


@pytest.mark.parametrize(
    "change",
    [
        {"client_id": "unknown"},
        {"redirect_uri": "https://evil.example/cb"},
        {"redirect_uri": "http://localhost:50830/other"},
        {"redirect_uri": "http://127.0.0.1:50830/callback"},
        {"response_type": "token"},
        {"code_challenge": None},
        {"code_challenge_method": "plain"},
        {"code_challenge_method": None},
        {"resource": "https://other.example/mcp"},
    ],
)
async def test_bad_requests_stay_here(ui: UiClient, change: dict[str, str | None]) -> None:
    """Shown to the user, never sent to an address nobody approved."""
    grant_id = await with_grant(ui)
    params = {**asking((await register(ui)).json()["client_id"]), **change}
    sent = {name: value for name, value in params.items() if value is not None}
    await sign_in(ui)
    page = await ui.http.get("/admin/authorize", params=sent)
    assert page.status_code == 400 and "location" not in page.headers
    csrf = ui.csrf(await ui.http.get("/admin/grants"))
    posted = await ui.http.post(
        "/admin/authorize",
        data={**sent, "csrf": csrf, "decision": "approve", "grant": str(grant_id)},
        headers={"Origin": PUBLIC},
    )
    assert posted.status_code == 400 and "location" not in posted.headers


async def test_approving_needs_the_csrf_token_and_origin(ui: UiClient) -> None:
    grant_id = await with_grant(ui)
    client_id = (await register(ui)).json()["client_id"]
    await sign_in(ui)
    form = {**asking(client_id), "decision": "approve", "grant": str(grant_id)}
    forged = await ui.http.post("/admin/authorize", data=form, headers={"Origin": PUBLIC})
    assert forged.status_code == 403
    page = await ui.http.get("/admin/authorize", params=asking(client_id))
    no_origin = await ui.http.post("/admin/authorize", data={**form, "csrf": ui.csrf(page)})
    assert no_origin.status_code == 403


async def test_only_own_usable_grants_can_be_picked(ui: UiClient) -> None:
    await with_grant(ui)
    others = await with_grant(ui, owner="eve")
    empty = await with_grant(ui, "book:1=")
    revoked = await with_grant(ui)
    await ui.store.revoke_grant(revoked, by=None)
    client_id = (await register(ui)).json()["client_id"]
    await sign_in(ui)
    page = await ui.http.get("/admin/authorize", params=asking(client_id))
    assert "eve" not in page.text
    for grant_id in (others, empty, revoked, 999, "x"):
        response = await decide(ui, asking(client_id), decision="approve", grant=str(grant_id))
        assert response.status_code == 200 and "Pick one of your grants" in response.text


async def test_the_port_of_a_loopback_uri_may_change(ui: UiClient) -> None:
    grant_id = await with_grant(ui)
    client_id = (await register(ui, "http://localhost:1/callback")).json()["client_id"]
    await sign_in(ui)
    assert "code" in answer(
        await decide(ui, asking(client_id), decision="approve", grant=str(grant_id))
    )


async def test_the_sign_in_page_only_leads_to_the_consent_page(ui: UiClient) -> None:
    await with_grant(ui)
    response = await sign_in(ui, "https://evil.example/")
    assert response.headers["location"].startswith("/admin/authorize?https%3A%2F%2Fevil")


@pytest.mark.parametrize("signed_in", [False, True])
async def test_a_forced_password_change_leads_on_to_the_consent_page(
    ui: UiClient, signed_in: bool
) -> None:
    grant_id = await with_grant(ui)
    user = await ui.store.user_by_name("bob")
    assert user is not None
    await ui.store.reset_password(user.id, user.password_hash, by=None, must_change_password=True)
    client_id = (await register(ui)).json()["client_id"]
    if signed_in:
        await sign_in(ui)
        forced = await ui.http.get("/admin/authorize", params=asking(client_id))
    else:
        asked = await ui.http.get("/admin/authorize", params=asking(client_id))
        back = parse_qs(urlsplit(asked.headers["location"]).query)["next"][0]
        forced = await sign_in(ui, back)
    page = forced.headers["location"]
    assert page.startswith("/admin/password?next=")

    async def change(current: str) -> httpx2.Response:
        shown = await ui.http.get(page)
        found = re.search(r'name="next" value="([^"]*)"', shown.text)
        assert found, shown.text
        new = "my own password!"
        fields = {"current": current, "new": new, "again": new, "next": html.unescape(found[1])}
        return await ui.http.post(
            "/admin/password",
            data={**fields, "csrf": ui.csrf(shown)},
            headers={"Origin": PUBLIC},
        )

    # A mistake keeps the request too.
    assert 'name="next" value="response_type=code&amp;' in (await change("not it at all")).text
    changed = await change(PASSWORD)
    onward = urlsplit(changed.headers["location"])
    assert onward.path == "/admin/authorize"
    assert dict(parse_qsl(onward.query)) == asking(client_id)
    assert (await ui.http.get(changed.headers["location"])).status_code == 200
    approved = await decide(ui, asking(client_id), decision="approve", grant=str(grant_id))
    assert "code" in answer(approved)


async def test_a_wrong_host_name_is_explained(ui: UiClient) -> None:
    page = await ui.http.post(
        "http://localhost:8000/admin/login",
        data={"username": "bob"},
        headers={"Origin": "http://localhost:8000"},
    )
    assert page.status_code == 403 and f"Open this page at {PUBLIC}/admin" in page.text


# -- codes and tokens --------------------------------------------------------------------


async def test_a_code_works_once_and_reuse_ends_the_connection(ui: UiClient) -> None:
    client_id, code = await get_code(ui, await with_grant(ui))
    tokens = (await exchange(ui, client_id, code)).json()
    again = await exchange(ui, client_id, code)
    assert again.status_code == 400 and again.json()["error"] == "invalid_grant"
    assert await mcp_status(ui, tokens["access_token"]) == 401
    assert "client_token_reused" in await audited(ui.store)


@pytest.mark.parametrize(
    "change", [{"code_verifier": "w" * 43}, {"redirect_uri": "http://localhost:1/callback"}]
)
async def test_a_failed_exchange_uses_the_code_up(ui: UiClient, change: dict[str, str]) -> None:
    client_id, code = await get_code(ui, await with_grant(ui))
    assert (await exchange(ui, client_id, code, **change)).json()["error"] == "invalid_grant"
    assert (await exchange(ui, client_id, code)).json()["error"] == "invalid_grant"


async def test_another_client_cannot_use_the_code_or_refresh_token(ui: UiClient) -> None:
    grant_id = await with_grant(ui)
    client_id, tokens = await connect(ui, grant_id)
    other = (await register(ui)).json()["client_id"]
    assert (await renew(ui, other, tokens["refresh_token"])).json()["error"] == "invalid_grant"
    assert (await renew(ui, client_id, tokens["refresh_token"])).status_code == 200
    _, code = await get_code(ui, grant_id)
    assert (await exchange(ui, other, code)).json()["error"] == "invalid_grant"


async def test_codes_expire(ui: UiClient, store_clock: StoreClock) -> None:
    client_id, code = await get_code(ui, await with_grant(ui))
    store_clock.now += CODE_S
    assert (await exchange(ui, client_id, code)).json()["error"] == "invalid_grant"


async def test_access_tokens_expire_and_refresh_replaces_them(
    ui: UiClient, store_clock: StoreClock
) -> None:
    client_id, tokens = await connect(ui, await with_grant(ui))
    store_clock.now += ACCESS_S
    assert await mcp_status(ui, tokens["access_token"]) == 401
    fresh = (await renew(ui, client_id, tokens["refresh_token"])).json()
    assert fresh["refresh_token"] != tokens["refresh_token"]
    assert await mcp_status(ui, fresh["access_token"]) == 200


async def test_a_replaced_refresh_token_ends_the_connection_after_the_grace(
    ui: UiClient, store_clock: StoreClock
) -> None:
    client_id, tokens = await connect(ui, await with_grant(ui))
    fresh = (await renew(ui, client_id, tokens["refresh_token"])).json()
    store_clock.now += REUSE_GRACE_S  # two processes refreshing at once, or a lost answer
    assert (await renew(ui, client_id, tokens["refresh_token"])).status_code == 200
    assert await mcp_status(ui, fresh["access_token"]) == 200
    store_clock.now += 1
    assert (await renew(ui, client_id, tokens["refresh_token"])).status_code == 400
    assert await mcp_status(ui, fresh["access_token"]) == 401
    assert (await renew(ui, client_id, fresh["refresh_token"])).status_code == 400
    assert "client_token_reused" in await audited(ui.store)


async def test_use_keeps_a_connection_and_disuse_ends_it(
    ui: UiClient, store_clock: StoreClock
) -> None:
    client_id, tokens = await connect(ui, await with_grant(ui))
    for _ in range(3):
        store_clock.now += REFRESH_S - 1
        tokens = (await renew(ui, client_id, tokens["refresh_token"])).json()
    store_clock.now += REFRESH_S
    assert (await renew(ui, client_id, tokens["refresh_token"])).status_code == 400


async def test_editing_the_grant_applies_at_once(ui: UiClient) -> None:
    grant_id = await with_grant(ui)
    _, tokens = await connect(ui, grant_id)
    await ui.store.set_grant_entries(grant_id, parse_grant("book:7=r"), {})
    active = await Connections(ui.store).active(
        hashlib.sha256(tokens["access_token"].encode()).digest()
    )
    assert active is not None and [str(e) for e in active.entries] == ["book:7=r"]
    assert [str(e) for e in active.allowance or ()] == ["book:1=rcu"]


@pytest.mark.parametrize("how", ["disconnect", "revoke grant", "disable user", "client"])
async def test_what_ends_a_connection(ui: UiClient, how: str) -> None:
    grant_id = await with_grant(ui)
    client_id, tokens = await connect(ui, grant_id)
    [connection] = await Connections(ui.store).of_grant(grant_id)
    page = f"/admin/grants/{grant_id}"
    if how == "disconnect":
        form = {"connection": str(connection.id)}
        assert (await ui.post(f"{page}/disconnect", form, from_page=page)).status_code == 403
        csrf = ui.csrf(await ui.http.get(page))
        done = await ui.http.post(
            f"{page}/disconnect", data={**form, "csrf": csrf}, headers={"Origin": PUBLIC}
        )
        assert done.status_code == 303
    elif how == "revoke grant":
        await ui.store.revoke_grant(grant_id, by=None)
    elif how == "disable user":
        user = await ui.store.user_by_name("bob")
        assert user is not None
        await ui.store.disable_user(user.id, by=None)
    else:
        gone = {"token": tokens["refresh_token"], "client_id": client_id}
        assert (await ui.http.post("/oauth/revoke", data=gone)).status_code == 200
    assert await mcp_status(ui, tokens["access_token"]) == 401
    assert (await renew(ui, client_id, tokens["refresh_token"])).status_code == 400
    assert await Connections(ui.store).of_grant(grant_id) == []


async def test_a_connection_outlives_the_manual_token_and_shows_its_use(
    ui: UiClient, store_clock: StoreClock
) -> None:
    grant_id = await with_grant(ui)
    await ui.store.issue_token(grant_id, b"x" * 32, expires_at=store_clock.now + 60)
    _, tokens = await connect(ui, grant_id)
    store_clock.now += 120
    assert await mcp_status(ui, tokens["access_token"]) == 200
    page = await ui.http.get("/admin/grants")
    assert ">connected<" in page.text and ">expired<" not in page.text
    [connection] = await Connections(ui.store).of_grant(grant_id)
    await ui.store.touch_grant(grant_id, connection.id)
    [used] = await Connections(ui.store).of_grant(grant_id)
    assert used.last_used_at == store_clock.now


async def test_an_admin_sees_every_grants_clients(ui: UiClient) -> None:
    await connect(ui, await with_grant(ui))
    user = await ui.store.user_by_name("bob")
    assert user is not None
    await ui.store.set_role(user.id, "admin", by=None)
    await sign_in(ui)
    page = await ui.http.get("/admin/all-grants")
    assert "<td>1</td>" in page.text and ">connected<" in page.text


async def test_nobody_disconnects_another_grants_client(ui: UiClient) -> None:
    grant_id, own = await with_grant(ui), await with_grant(ui)
    _, tokens = await connect(ui, grant_id)
    [connection] = await Connections(ui.store).of_grant(grant_id)
    csrf = ui.csrf(await ui.http.get(f"/admin/grants/{own}"))
    await ui.http.post(
        f"/admin/grants/{own}/disconnect",
        data={"connection": str(connection.id), "csrf": csrf},
        headers={"Origin": PUBLIC},
    )
    assert await mcp_status(ui, tokens["access_token"]) == 200


async def test_a_grant_token_works_beside_connections(ui: UiClient, issue_grant: Any) -> None:
    token = await issue_grant("book:1=r", allowance="book:1=r")
    assert await mcp_status(ui, token) == 200
    assert await mcp_status(ui, None) == 401
    assert await mcp_status(ui, "bsmcp_at_" + "x" * 43) == 401
    assert await mcp_status(ui, "eyJhbGciOiJSUzI1NiJ9.e30.x") == 401


async def test_a_keycloak_server_takes_no_connection_tokens(ui: UiClient, tmp_path: Path) -> None:
    _, tokens = await connect(ui, await with_grant(ui))
    settings = make_settings(
        transport="http",
        public_url="https://mcp.example.com",
        oauth_issuer="https://keycloak.example.com/realms/team",
        db_path=str(tmp_path / "store.sqlite3"),
    )
    verifier = build_auth(settings, store=ui.store).token_verifier
    assert await verifier.verify_token(tokens["access_token"]) is None


@pytest.mark.parametrize(
    ("form", "error"),
    [
        ({"grant_type": "password"}, "unsupported_grant_type"),
        ({"grant_type": "authorization_code"}, "invalid_request"),
        ({"grant_type": "refresh_token", "resource": "https://x.example"}, "invalid_target"),
        ({"grant_type": "refresh_token", "client_id": "x"}, "invalid_client"),
    ],
)
async def test_token_errors(ui: UiClient, form: dict[str, str], error: str) -> None:
    client_id = (await register(ui)).json()["client_id"]
    response = await ui.http.post("/oauth/token", data={"client_id": client_id, **form})
    assert response.status_code in (400, 401) and response.json()["error"] == error


async def test_a_parameter_given_twice_is_refused(ui: UiClient) -> None:
    body = urlencode([("client_id", "a"), ("client_id", "b")])
    headers = {"Content-Type": "application/x-www-form-urlencoded"}
    response = await ui.http.post("/oauth/token", content=body, headers=headers)
    assert response.json()["error"] == "invalid_request"


async def test_the_store_and_the_log_hold_no_secrets(ui: UiClient, json_logs: Any) -> None:
    grant_id = await with_grant(ui)
    client_id, code = await get_code(ui, grant_id)
    tokens = (await exchange(ui, client_id, code)).json()
    await renew(ui, client_id, tokens["refresh_token"])
    log = json.dumps(json_logs())
    stored = await ui.store.run(lambda conn: "\n".join(conn.iterdump()))
    for secret in (code, tokens["access_token"], tokens["refresh_token"], VERIFIER):
        assert secret not in log and secret not in stored
    assert "s&t=1" not in log and "oauth_token" in log


async def test_prune_keeps_working_connections(ui: UiClient, store_clock: StoreClock) -> None:
    grant_id = await with_grant(ui)
    client_id, tokens = await connect(ui, grant_id)
    connections = Connections(ui.store)
    store_clock.now += UNUSED_CLIENT_S * 2
    await connections.prune()
    assert (await renew(ui, client_id, tokens["refresh_token"])).status_code == 200
    store_clock.now += REFRESH_S
    await connections.prune()
    assert await connections.counts() == {}
    assert await connections.client(client_id) is not None
    store_clock.now += ENDED_KEEP_S + 1
    await connections.prune()
    assert await connections.client(client_id) is None
