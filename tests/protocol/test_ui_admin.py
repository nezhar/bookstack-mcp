"""The admin pages: users, allowances, all grants and the audit log, on the real HTTP app."""

from __future__ import annotations

import re
from typing import Any

import httpx2
import pytest
from fastmcp.utilities.tests import asgi_server

from bookstack_mcp.accounts.passwords import verify_password
from bookstack_mcp.accounts.store import MAX_ENTRIES, Store, User
from bookstack_mcp.accounts.tokens import token_hash
from bookstack_mcp.client import BookStackClient
from bookstack_mcp.config import parse_grant
from bookstack_mcp.http_transport import MCP_PATH, build_auth, http_options
from bookstack_mcp.server import build_server
from bookstack_mcp.tools.update_page import update_page
from bookstack_mcp.ui import admin_views

from .conftest import FakeBookStack, IssueGrant, system_info
from .http_helpers import (  # noqa: F401 - fixtures by name
    http_settings,
    jwks_client,
    jwks_requests,
    realm_key,
)
from .test_ui_grants import rights_form
from .ui_helpers import ORIGIN, UiClient, make_user, ui  # noqa: F401 - fixtures by name

ADMIN_PASSWORD = "the admin password"  # noqa: S105 - a test value
PASSWORD = "a long password!"  # noqa: S105 - a test value
INITIAL = re.compile(r'id="initial-password">([^<]+)<')


async def admin(ui: UiClient, name: str = "root") -> User:
    user = await make_user(ui.store, name, ADMIN_PASSWORD, role="admin")
    await ui.login(name, ADMIN_PASSWORD)
    return user


async def act(ui: UiClient, user_id: int, verb: str, form: dict[str, str] | None = None) -> Any:
    return await ui.post(f"/admin/users/{user_id}/{verb}", form or {}, from_page="/admin/users")


def allowance_path(user_id: int) -> str:
    return f"/admin/users/{user_id}/allowance"


async def allowance_version(ui: UiClient, user_id: int) -> str:
    return str((await ui.store.allowance_record(user_id)).version)


async def add(ui: UiClient, user_id: int, kind: str, item_id: int | str) -> Any:
    page = allowance_path(user_id)
    form = {"kind": kind, "id": str(item_id), "version": await allowance_version(ui, user_id)}
    return await ui.post(f"{page}/add", form, from_page=page)


async def save(ui: UiClient, user_id: int, **entries: str) -> Any:
    page = allowance_path(user_id)
    form = {**rights_form(**entries), "version": await allowance_version(ui, user_id)}
    return await ui.post(f"{page}/entries", form, from_page=page)


async def allowance(ui: UiClient, user_id: int) -> list[str]:
    return [str(e) for e in (await ui.store.allowance_record(user_id)).entries]


def book(fake: FakeBookStack, book_id: int, name: str = "Handbook") -> None:
    fake.add("GET", f"/api/books/{book_id}", {"id": book_id, "name": name, "contents": []})


async def test_users_get_403_on_admin_pages(ui: UiClient) -> None:
    await make_user(ui.store, "bob", PASSWORD)
    await ui.login("bob", PASSWORD)
    for path in ("/admin/users", "/admin/all-grants", "/admin/audit", "/admin/users/1/allowance"):
        assert (await ui.http.get(path)).status_code == 403, path
    page = await ui.http.get("/admin/grants")
    csrf = ui.csrf(page)
    for path in (
        "/admin/users",
        "/admin/users/1/disable",
        "/admin/users/1/enable",
        "/admin/users/1/role",
        "/admin/users/1/reset-password",
        "/admin/users/1/allowance/add",
        "/admin/users/1/allowance/entries",
    ):
        response = await ui.http.post(
            path,
            data={"csrf": csrf, "username": "eve", "role": "admin"},
            headers={"Origin": ORIGIN},
        )
        assert response.status_code == 403, path
    assert await ui.store.user_by_name("eve") is None
    bob = await ui.store.user_by_name("bob")
    assert bob is not None and bob.role == "user"


async def test_signed_out_admin_pages_go_to_the_sign_in(ui: UiClient) -> None:
    response = await ui.http.get("/admin/users")
    assert response.status_code == 303 and response.headers["location"] == "/admin/login"


async def test_create_user_shows_a_one_time_password(ui: UiClient) -> None:
    root = await admin(ui)
    response = await ui.post(
        "/admin/users", {"username": "Bob", "role": "user"}, from_page="/admin/users"
    )
    found = INITIAL.search(response.text)
    assert response.status_code == 200 and found
    assert response.headers["cache-control"] == "no-store"
    bob = await ui.store.user_by_name("bob")
    assert bob is not None and bob.must_change_password and bob.role == "user"
    assert await verify_password(bob.password_hash, found.group(1))
    assert found.group(1) not in (await ui.http.get("/admin/users")).text
    rows = await ui.store.audit_rows(offset=0, count=1)
    assert (rows[0].actor_id, rows[0].action, rows[0].target, rows[0].detail) == (
        root.id,
        "user_created",
        f"user:{bob.id}",
        "user",
    )
    assert found.group(1) not in str(await ui.store.audit_rows(offset=0, count=50))


async def test_a_new_user_must_change_the_password_first(ui: UiClient) -> None:
    await admin(ui)
    response = await ui.post(
        "/admin/users", {"username": "bob", "role": "user"}, from_page="/admin/users"
    )
    found = INITIAL.search(response.text)
    assert found
    ui.http.cookies.clear()
    signed = await ui.login("bob", found.group(1))
    assert signed.headers["location"] == "/admin/password"


async def test_bad_or_taken_names_and_roles_are_refused(ui: UiClient) -> None:
    await admin(ui)
    for form in (
        {"username": "x", "role": "user"},
        {"username": "a b", "role": "user"},
        {"username": "root", "role": "user"},
        {"username": "bob", "role": "owner"},
    ):
        response = await ui.post("/admin/users", form, from_page="/admin/users")
        assert response.status_code == 200 and not INITIAL.search(response.text), form
    assert [u.username for u in await ui.store.users()] == ["root"]


async def test_an_admin_can_be_created(ui: UiClient) -> None:
    await admin(ui)
    response = await ui.post(
        "/admin/users", {"username": "carol", "role": "admin"}, from_page="/admin/users"
    )
    assert INITIAL.search(response.text)
    carol = await ui.store.user_by_name("carol")
    assert carol is not None and carol.role == "admin"


async def test_disable_revokes_grants_and_is_audited(ui: UiClient, issue_grant: IssueGrant) -> None:
    await admin(ui)
    token = await issue_grant("book:1=r", allowance="book:1=r")
    bob = await ui.store.user_by_name("bob")
    assert bob is not None
    response = await act(ui, bob.id, "disable")
    assert response.status_code == 303 and response.headers["location"] == "/admin/users"
    assert await ui.store.active_grant(token_hash(token)) is None
    rows = await ui.store.audit_rows(offset=0, count=5)
    assert rows[0].action == "user_disabled" and rows[0].target == f"user:{bob.id}"
    assert rows[0].detail == "1 grants revoked"
    disabled = await ui.store.user(bob.id)
    assert disabled is not None and disabled.disabled


async def test_enabling_does_not_bring_grants_back(ui: UiClient, issue_grant: IssueGrant) -> None:
    await admin(ui)
    token = await issue_grant("book:1=r", allowance="book:1=r")
    bob = await ui.store.user_by_name("bob")
    assert bob is not None
    await act(ui, bob.id, "disable")
    response = await act(ui, bob.id, "enable")
    assert response.status_code == 303
    enabled = await ui.store.user(bob.id)
    assert enabled is not None and not enabled.disabled
    assert await ui.store.active_grant(token_hash(token)) is None
    rows = await ui.store.audit_rows(offset=0, count=1)
    assert (rows[0].action, rows[0].target) == ("user_enabled", f"user:{bob.id}")


async def test_disabling_ends_the_users_sessions(ui: UiClient) -> None:
    bob = await make_user(ui.store, "bob", PASSWORD)
    await ui.login("bob", PASSWORD)
    bob_cookie = ui.http.cookies.get("bsmcp_session")
    ui.http.cookies.clear()
    await admin(ui)
    await act(ui, bob.id, "disable")
    ui.http.cookies.clear()
    ui.http.cookies.set("bsmcp_session", bob_cookie or "", path="/admin")
    assert (await ui.http.get("/admin/grants")).status_code == 303


async def test_the_last_admin_stays(ui: UiClient) -> None:
    root = await admin(ui)
    refused = await act(ui, root.id, "role", {"role": "user"})
    assert refused.status_code == 200 and "yourself" in refused.text
    await act(ui, root.id, "disable")
    still = await ui.store.user(root.id)
    assert still is not None and still.role == "admin" and not still.disabled
    assert all(
        r.action not in ("role_changed", "user_disabled")
        for r in await ui.store.audit_rows(offset=0, count=20)
    )


async def test_an_admin_cannot_lock_themselves_out_even_with_another_admin(
    ui: UiClient,
) -> None:
    root = await admin(ui)
    await make_user(ui.store, "carol", ADMIN_PASSWORD, role="admin")
    for verb, form in (("role", {"role": "user"}), ("disable", {}), ("reset-password", {})):
        refused = await act(ui, root.id, verb, form)
        assert refused.status_code == 200 and "yourself" in refused.text, verb
    still = await ui.store.user(root.id)
    assert still is not None and still.role == "admin" and not still.disabled
    assert not still.must_change_password


async def test_another_admin_can_be_demoted_and_disabled(ui: UiClient) -> None:
    await admin(ui)
    carol = await make_user(ui.store, "carol", ADMIN_PASSWORD, role="admin")
    assert (await act(ui, carol.id, "role", {"role": "user"})).status_code == 303
    demoted = await ui.store.user(carol.id)
    assert demoted is not None and demoted.role == "user"
    rows = await ui.store.audit_rows(offset=0, count=1)
    assert (rows[0].action, rows[0].target, rows[0].detail) == (
        "role_changed",
        f"user:{carol.id}",
        "user",
    )
    assert (await act(ui, carol.id, "role", {"role": "admin"})).status_code == 303
    assert (await act(ui, carol.id, "disable")).status_code == 303
    gone = await ui.store.user(carol.id)
    assert gone is not None and gone.disabled


async def test_a_bad_role_is_refused(ui: UiClient) -> None:
    await admin(ui)
    bob = await make_user(ui.store, "bob", PASSWORD)
    response = await act(ui, bob.id, "role", {"role": "root"})
    assert response.status_code == 400
    kept = await ui.store.user(bob.id)
    assert kept is not None and kept.role == "user"


async def test_unknown_users_are_404(ui: UiClient) -> None:
    await admin(ui)
    for verb, form in (
        ("disable", {}),
        ("enable", {}),
        ("role", {"role": "user"}),
        ("reset-password", {}),
    ):
        assert (await act(ui, 99, verb, form)).status_code == 404, verb
    assert (await ui.http.get(allowance_path(99))).status_code == 404
    assert (await ui.http.get("/admin/users/abc/allowance")).status_code == 400


async def test_reset_password_shows_a_new_one_once_and_ends_sessions(ui: UiClient) -> None:
    bob = await make_user(ui.store, "bob", PASSWORD)
    await ui.login("bob", PASSWORD)
    bob_cookie = ui.http.cookies.get("bsmcp_session")
    ui.http.cookies.clear()
    await admin(ui)
    response = await act(ui, bob.id, "reset-password")
    found = INITIAL.search(response.text)
    assert response.status_code == 200 and found
    assert response.headers["cache-control"] == "no-store"
    reset = await ui.store.user(bob.id)
    assert reset is not None and reset.must_change_password
    assert await verify_password(reset.password_hash, found.group(1))
    assert found.group(1) not in (await ui.http.get("/admin/users")).text
    rows = await ui.store.audit_rows(offset=0, count=1)
    assert (rows[0].action, rows[0].target) == ("password_reset", f"user:{bob.id}")
    ui.http.cookies.clear()
    ui.http.cookies.set("bsmcp_session", bob_cookie or "", path="/admin")
    assert (await ui.http.get("/admin/grants")).status_code == 303


async def test_user_names_are_escaped(ui: UiClient) -> None:
    await admin(ui)
    # Not a valid name today, but names are untrusted: the store may hold older ones.
    await ui.store.create_user("<b>eve</b>", "h", role="user", must_change_password=False)
    page = await ui.http.get("/admin/users")
    assert "<b>eve</b>" not in page.text and "&lt;b&gt;eve&lt;/b&gt;" in page.text


async def test_allowance_editor_sets_entries(ui: UiClient, fake_bookstack: FakeBookStack) -> None:
    root = await admin(ui)
    bob = await make_user(ui.store, "bob", PASSWORD)
    book(fake_bookstack, 1)
    assert (await add(ui, bob.id, "book", 1)).status_code == 303
    assert await allowance(ui, bob.id) == ["book:1=r"]
    labels = (await ui.store.allowance_record(bob.id)).labels
    assert dict(labels) == {"book:1": "Handbook"}
    assert (await save(ui, bob.id, book_1="rcu")).status_code == 303
    assert await allowance(ui, bob.id) == ["book:1=rcu"]
    rows = await ui.store.audit_rows(offset=0, count=2)
    assert [(r.actor_id, r.action, r.target, r.detail) for r in rows] == [
        (root.id, "allowance_set", f"user:{bob.id}", "book:1=rcu"),
        (root.id, "allowance_set", f"user:{bob.id}", "book:1=r"),
    ]
    page = await ui.http.get(allowance_path(bob.id))
    assert "Handbook" in page.text and 'name="right:book:1:c"' in page.text


async def test_allowance_entries_can_be_removed(
    ui: UiClient, fake_bookstack: FakeBookStack
) -> None:
    await admin(ui)
    bob = await make_user(ui.store, "bob", PASSWORD)
    book(fake_bookstack, 1)
    await add(ui, bob.id, "book", 1)
    await save(ui, bob.id, book_1="remove")
    assert await allowance(ui, bob.id) == []


async def test_allowance_editor_browses_with_the_admins_picker_scope(
    ui: UiClient, fake_bookstack: FakeBookStack
) -> None:
    await admin(ui)
    bob = await make_user(ui.store, "bob", PASSWORD)
    fake_bookstack.add(
        "GET",
        "/api/books/1",
        {
            "id": 1,
            "name": "Handbook",
            "contents": [{"type": "page", "id": 5, "name": "<i>Intro</i>", "book_id": 1}],
        },
    )
    page = await ui.http.get(f"{allowance_path(bob.id)}?book=1")
    assert page.status_code == 200
    assert "&lt;i&gt;Intro&lt;/i&gt;" in page.text and "<i>Intro</i>" not in page.text
    assert f'action="{allowance_path(bob.id)}/add"' in page.text
    assert "/admin/grants/" not in page.text.replace('href="/admin/grants"', "")


async def test_allowance_outside_the_env_grant_is_refused(
    ui: UiClient, fake_bookstack: FakeBookStack
) -> None:
    # The env grant of the test app: every item `rcu`, no deletes.
    await admin(ui)
    bob = await make_user(ui.store, "bob", PASSWORD)
    book(fake_bookstack, 1)
    await add(ui, bob.id, "book", 1)
    response = await save(ui, bob.id, book_1="rcud")
    assert "Nothing was saved" in response.text
    assert await allowance(ui, bob.id) == ["book:1=r"]


async def test_missing_items_cannot_be_added_to_an_allowance(ui: UiClient) -> None:
    await admin(ui)
    bob = await make_user(ui.store, "bob", PASSWORD)
    response = await add(ui, bob.id, "book", 7)
    assert response.status_code == 200 and "No such item" in response.text
    assert await allowance(ui, bob.id) == []


async def test_an_allowance_from_an_old_page_is_refused(
    ui: UiClient, fake_bookstack: FakeBookStack
) -> None:
    await admin(ui)
    bob = await make_user(ui.store, "bob", PASSWORD)
    book(fake_bookstack, 1)
    book(fake_bookstack, 2)
    stale = await allowance_version(ui, bob.id)
    await add(ui, bob.id, "book", 1)
    page = allowance_path(bob.id)
    response = await ui.post(
        f"{page}/add", {"kind": "book", "id": "2", "version": stale}, from_page=page
    )
    assert "changed meanwhile" in response.text
    assert await allowance(ui, bob.id) == ["book:1=r"]
    response = await ui.post(
        f"{page}/entries", {**rights_form(book_1="rcu"), "version": stale}, from_page=page
    )
    assert "changed meanwhile" in response.text
    assert await allowance(ui, bob.id) == ["book:1=r"]


async def test_the_allowance_entry_limit_holds(ui: UiClient, fake_bookstack: FakeBookStack) -> None:
    await admin(ui)
    bob = await make_user(ui.store, "bob", PASSWORD)
    many = parse_grant(",".join(f"book:{n}=r" for n in range(1, MAX_ENTRIES + 1)))
    await ui.store.set_allowance(bob.id, many, {}, by=None)
    book(fake_bookstack, 1000)
    response = await add(ui, bob.id, "book", 1000)
    assert "at most" in response.text
    assert len(await allowance(ui, bob.id)) == MAX_ENTRIES


async def test_admins_have_no_allowance(ui: UiClient, fake_bookstack: FakeBookStack) -> None:
    await admin(ui)
    carol = await make_user(ui.store, "carol", ADMIN_PASSWORD, role="admin")
    book(fake_bookstack, 1)
    page = await ui.http.get(allowance_path(carol.id))
    assert page.status_code == 200 and "Admins have no allowance" in page.text
    assert f"{allowance_path(carol.id)}/add" not in page.text
    response = await add(ui, carol.id, "book", 1)
    assert "Admins have no allowance" in response.text
    assert (await ui.store.allowance_record(carol.id)).version == 0


async def test_a_lower_allowance_applies_to_the_token_at_its_next_request(
    ui: UiClient,
    issue_grant: IssueGrant,
    bookstack_client: BookStackClient,
    jwks_client: httpx2.AsyncClient,
    store: Store,
) -> None:
    await admin(ui)
    token = await issue_grant("book:1=ru", allowance="book:1=ru")
    bob = await ui.store.user_by_name("bob")
    assert bob is not None
    settings = http_settings()
    mcp = build_server(
        settings,
        bookstack_client,
        system_info(),
        tools=[update_page],
        auth=build_auth(settings, jwks_client=jwks_client, store=store),
    )

    async def tool_names(server: Any) -> set[str]:
        async with server.client(auth=token) as client:
            return {tool.name for tool in await client.list_tools()}

    async with asgi_server(mcp, path=MCP_PATH, **http_options(settings)) as server:
        assert "update_page" in await tool_names(server)
        assert (await save(ui, bob.id, book_1="r")).status_code == 303
        assert "update_page" not in await tool_names(server)


async def test_all_grants_lists_everyone_and_admin_can_revoke(
    ui: UiClient, issue_grant: IssueGrant
) -> None:
    await admin(ui)
    token = await issue_grant("book:1=r", allowance="book:1=r")
    await issue_grant("book:1=r", allowance="book:1=r", username="<b>eve</b>")
    listing = await ui.http.get("/admin/all-grants")
    assert listing.status_code == 200
    assert "bob" in listing.text and "issued" in listing.text
    assert "&lt;b&gt;eve&lt;/b&gt;" in listing.text and "<b>eve</b>" not in listing.text
    bob = await ui.store.user_by_name("bob")
    assert bob is not None
    [grant] = await ui.store.grants_of(bob.id)
    grant_id = grant.id
    assert f"/admin/grants/{grant_id}/revoke" in listing.text
    response = await ui.post(f"/admin/grants/{grant_id}/revoke", {}, from_page="/admin/all-grants")
    assert response.status_code == 303 and response.headers["location"] == "/admin/all-grants"
    assert await ui.store.active_grant(token_hash(token)) is None
    assert f'href="/admin/grants/{grant_id}"' not in listing.text  # not theirs to edit


async def test_all_grants_links_the_admins_own_grants(ui: UiClient) -> None:
    root = await admin(ui)
    mine = await ui.store.create_grant(root.id, "mine")
    listing = await ui.http.get("/admin/all-grants")
    assert f'href="/admin/grants/{mine.id}"' in listing.text


async def test_audit_log_holds_no_secrets(ui: UiClient) -> None:
    await admin(ui)
    created = await ui.post(
        "/admin/users", {"username": "bob", "role": "user"}, from_page="/admin/users"
    )
    found = INITIAL.search(created.text)
    assert found
    page = await ui.http.get("/admin/audit")
    assert page.status_code == 200
    assert "user_created" in page.text and "login" in page.text and "root" in page.text
    assert "the admin password" not in page.text and "bsmcp_gt_" not in page.text
    assert found.group(1) not in page.text
    assert re.search(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", page.text)


async def test_the_audit_log_pages_newest_first(ui: UiClient) -> None:
    await admin(ui)
    for number in range(150):
        await ui.store.audit(None, "login_failed", detail=f"n{number}")
    first = await ui.http.get("/admin/audit")
    assert "n149" in first.text and "n50" in first.text and "n49" not in first.text
    assert first.text.index("n149") < first.text.index("n148")
    assert 'href="/admin/audit?offset=100"' in first.text
    second = await ui.http.get("/admin/audit?offset=100")
    assert "n49" in second.text and "n149" not in second.text
    assert 'href="/admin/audit?offset=200"' not in second.text
    for bad in ("-1", "x", "1&offset=2", "99999999"):
        assert (await ui.http.get(f"/admin/audit?offset={bad}")).status_code == 400, bad


async def test_an_admin_disabled_mid_reset_gets_no_password(
    ui: UiClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    # B resets A's password; while B's argon2 hash runs, A disables B. B must get no password.
    a = await make_user(ui.store, "alice", ADMIN_PASSWORD, role="admin")
    b = await admin(ui, "bert")
    real = admin_views.hash_password

    async def slow_hash(password: str) -> str:
        await ui.store.disable_user(b.id, by=a.id)
        return await real(password)

    monkeypatch.setattr(admin_views, "hash_password", slow_hash)
    page = await ui.http.get("/admin/users")
    response = await ui.http.post(
        f"/admin/users/{a.id}/reset-password",
        data={"csrf": ui.csrf(page)},
        headers={"Origin": ORIGIN},
    )
    assert response.status_code == 403 and not INITIAL.search(response.text)
    kept = await ui.store.user(a.id)
    assert kept is not None and kept.password_hash == a.password_hash
    assert not kept.must_change_password
    assert all(r.action != "password_reset" for r in await ui.store.audit_rows(offset=0, count=20))


async def test_an_admin_demoted_mid_change_changes_nothing(
    ui: UiClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    a = await make_user(ui.store, "alice", ADMIN_PASSWORD, role="admin")
    b = await admin(ui, "bert")
    real = admin_views.hash_password

    async def slow_hash(password: str) -> str:
        await ui.store.set_role(b.id, "user", by=a.id)
        return await real(password)

    monkeypatch.setattr(admin_views, "hash_password", slow_hash)
    page = await ui.http.get("/admin/users")
    response = await ui.http.post(
        "/admin/users",
        data={"csrf": ui.csrf(page), "username": "mallory", "role": "admin"},
        headers={"Origin": ORIGIN},
    )
    assert response.status_code == 403 and not INITIAL.search(response.text)
    assert await ui.store.user_by_name("mallory") is None


async def test_one_time_password_pages_warn_against_reloading(ui: UiClient) -> None:
    await admin(ui)
    created = await ui.post(
        "/admin/users", {"username": "bob", "role": "user"}, from_page="/admin/users"
    )
    assert "do not reload this page" in created.text.lower()
    again = await ui.http.post(
        "/admin/users",
        data={"csrf": ui.csrf(created), "username": "bob", "role": "user"},
        headers={"Origin": ORIGIN},
    )
    assert "taken" in again.text and not INITIAL.search(again.text)  # a reload shows nothing
    bob = await ui.store.user_by_name("bob")
    assert bob is not None
    reset = await act(ui, bob.id, "reset-password")
    assert "reloading creates a new password and signs bob out again" in reset.text.lower()


async def test_the_role_buttons_warn_about_the_allowance(ui: UiClient) -> None:
    await admin(ui)
    await make_user(ui.store, "bob", PASSWORD)
    page = await ui.http.get("/admin/users")
    assert "no allowance" in page.text and "full entries" in page.text
