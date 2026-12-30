"""The web UI's shell: headers, sign-in, sessions, CSRF, sign-out and the forced password
change, on the real HTTP app."""

from __future__ import annotations

import asyncio
import hashlib
import sqlite3
from typing import Any

import httpx2
import pytest

from bookstack_mcp.accounts.passwords import hash_password, verify_password
from bookstack_mcp.http_transport import MCP_PATH
from bookstack_mcp.ui import auth_views

from .conftest import StoreClock
from .http_helpers import (  # noqa: F401 - fixtures by name
    INITIALIZE,
    MCP_HEADERS,
    MakeToken,
    bearer,
    jwks_client,
    jwks_requests,
    make_token,
    realm_key,
)
from .ui_helpers import ORIGIN, UiClient, make_user, ui  # noqa: F401 - fixtures by name

PASSWORD = "a long password!"  # noqa: S105 - a test value
STRICT_HEADERS = {
    "x-frame-options": "DENY",
    "x-content-type-options": "nosniff",
    # Not `no-referrer`: under it Chromium and Firefox send `Origin: null` on same-origin form
    # posts, which the Origin check refuses, so no one could sign in.
    "referrer-policy": "same-origin",
}


def assert_strict_headers(response: httpx2.Response, *, cache: str = "no-store") -> None:
    csp = response.headers["content-security-policy"]
    for part in (
        "default-src 'none'",
        "style-src 'self'",
        "form-action 'self'",
        "frame-ancestors 'none'",
        "base-uri 'none'",
    ):
        assert part in csp, (response.request.url, csp)
    assert "script-src" not in csp and "unsafe" not in csp
    for name, value in STRICT_HEADERS.items():
        assert response.headers[name] == value, (response.request.url, name)
    assert response.headers["cache-control"] == cache, response.request.url


def session_cookie(response: httpx2.Response) -> str:
    return next(
        c for c in response.headers.get_list("set-cookie") if c.startswith("bsmcp_session=")
    )


async def test_login_page_has_strict_headers(ui: UiClient) -> None:
    page = await ui.http.get("/admin/login")
    assert page.status_code == 200
    assert page.headers["content-type"].startswith("text/html")
    assert_strict_headers(page)
    assert "<script" not in page.text


async def test_every_ui_response_has_the_strict_headers(ui: UiClient) -> None:
    await make_user(ui.store, "bob", PASSWORD)
    responses = [
        await ui.http.get("/admin"),
        await ui.http.get("/admin/"),
        await ui.http.get("/admin/grants"),  # redirect to sign-in
        await ui.http.get("/admin/no-such-page"),
        await ui.http.put("/admin/login"),
        await ui.http.post("/admin/login", data={}),  # no Origin
        await ui.login("bob", "not the password"),
        await ui.login("bob", PASSWORD),
        await ui.http.get("/admin/grants"),
        await ui.http.post(
            "/admin/logout", data={"csrf": "x" * 70_000}, headers={"Origin": ORIGIN}
        ),
    ]
    assert [r.status_code for r in responses] == [303, 303, 303, 404, 404, 403, 200, 303, 200, 400]
    for response in responses:
        assert_strict_headers(response)


async def test_the_stylesheet_is_cached_for_an_hour(ui: UiClient) -> None:
    css = await ui.http.get("/admin/static/ui.css")
    assert css.status_code == 200
    assert css.headers["content-type"].startswith("text/css")
    assert_strict_headers(css, cache="max-age=3600")


async def test_sign_in_sets_a_strict_session_cookie(ui: UiClient) -> None:
    await make_user(ui.store, "bob", PASSWORD)
    response = await ui.login("bob", PASSWORD)
    assert response.status_code == 303 and response.headers["location"] == "/admin/grants"
    cookie = session_cookie(response)
    for flag in ("HttpOnly", "SameSite=strict", "Path=/admin", "Secure"):
        assert flag.lower() in cookie.lower()
    assert "bsmcp_login=" in response.headers.get("set-cookie", "")  # cleared
    assert (await ui.http.get("/admin/grants")).status_code == 200


async def test_the_store_keeps_only_the_session_ids_hash(ui: UiClient) -> None:
    await make_user(ui.store, "bob", PASSWORD)
    response = await ui.login("bob", PASSWORD)
    cookie = response.cookies["bsmcp_session"]
    assert len(cookie) >= 43  # 32 random bytes, base64url
    conn = sqlite3.connect(ui.db_path)
    try:
        [(id_hash,)] = conn.execute("SELECT id_hash FROM sessions").fetchall()
    finally:
        conn.close()
    assert id_hash == hashlib.sha256(cookie.encode()).digest()


async def test_wrong_password_and_unknown_user_look_the_same(ui: UiClient) -> None:
    await make_user(ui.store, "bob", PASSWORD)
    wrong = await ui.login("bob", "not the password")
    unknown = await ui.login("nobody", "not the password")
    invalid = await ui.login("<not a name>", "not the password")
    assert wrong.status_code == unknown.status_code == invalid.status_code == 200
    for response in (wrong, unknown, invalid):
        assert "Sign-in failed." in response.text
        assert "bsmcp_session" not in response.headers.get("set-cookie", "")


async def test_disabled_users_cannot_sign_in_and_their_sessions_end(ui: UiClient) -> None:
    bob = await make_user(ui.store, "bob", PASSWORD)
    await ui.login("bob", PASSWORD)
    assert (await ui.http.get("/admin/grants")).status_code == 200
    await ui.store.disable_user(bob.id, by=None)
    assert (await ui.http.get("/admin/grants")).status_code == 303
    again = await ui.login("bob", PASSWORD)
    assert again.status_code == 200 and "Sign-in failed." in again.text


async def test_a_session_ends_when_its_user_is_disabled_without_deleting_it(
    ui: UiClient,
) -> None:
    bob = await make_user(ui.store, "bob", PASSWORD)
    await ui.login("bob", PASSWORD)
    conn = sqlite3.connect(ui.db_path)
    try:
        conn.execute("UPDATE users SET disabled = 1 WHERE id = ?", (bob.id,))
        conn.commit()
    finally:
        conn.close()
    assert (await ui.http.get("/admin/grants")).status_code == 303


async def test_sign_in_is_throttled(ui: UiClient) -> None:
    await make_user(ui.store, "bob", PASSWORD)
    for _ in range(5):
        await ui.login("bob", "not the password")
    blocked = await ui.login("bob", PASSWORD)
    assert "Sign-in failed." in blocked.text
    assert "bsmcp_session" not in blocked.headers.get("set-cookie", "")


async def test_sign_in_is_throttled_per_address(ui: UiClient) -> None:
    await make_user(ui.store, "bob", PASSWORD)
    for n in range(20):
        await ui.login(f"user{n}", "not the password")
    blocked = await ui.login("bob", PASSWORD)
    assert "Sign-in failed." in blocked.text


async def test_login_needs_the_login_cookie_and_an_origin(ui: UiClient) -> None:
    await make_user(ui.store, "bob", PASSWORD)
    no_pair = await ui.http.post(
        "/admin/login",
        data={"username": "bob", "password": PASSWORD, "login": "x"},
        headers={"Origin": ORIGIN},
    )
    assert no_pair.status_code == 403
    await ui.http.get("/admin/login")
    login = ui.http.cookies["bsmcp_login"]
    no_origin = await ui.http.post(
        "/admin/login", data={"username": "bob", "password": PASSWORD, "login": login}
    )
    assert no_origin.status_code == 403
    wrong_field = await ui.http.post(
        "/admin/login",
        data={"username": "bob", "password": PASSWORD, "login": login[:-1] + "A"},
        headers={"Origin": ORIGIN},
    )
    assert wrong_field.status_code == 403


async def test_a_foreign_origin_is_refused(ui: UiClient) -> None:
    await make_user(ui.store, "bob", PASSWORD)
    await ui.http.get("/admin/login")
    response = await ui.http.post(
        "/admin/login",
        data={"username": "bob", "password": PASSWORD, "login": ui.http.cookies["bsmcp_login"]},
        headers={"Origin": "https://evil.example.com"},
    )
    assert response.status_code == 403
    assert "bsmcp_session" not in response.headers.get("set-cookie", "")


async def test_posts_without_the_csrf_token_are_refused(ui: UiClient) -> None:
    await make_user(ui.store, "bob", PASSWORD)
    await ui.login("bob", PASSWORD)
    response = await ui.http.post("/admin/logout", data={}, headers={"Origin": ORIGIN})
    assert response.status_code == 403
    wrong = await ui.http.post(
        "/admin/logout", data={"csrf": "not the token"}, headers={"Origin": ORIGIN}
    )
    assert wrong.status_code == 403
    assert (await ui.http.get("/admin/grants")).status_code == 200  # still signed in


async def test_posts_with_the_csrf_token_but_no_origin_are_refused(ui: UiClient) -> None:
    await make_user(ui.store, "bob", PASSWORD)
    await ui.login("bob", PASSWORD)
    page = await ui.http.get("/admin/grants")
    response = await ui.http.post("/admin/logout", data={"csrf": ui.csrf(page)})
    assert response.status_code == 403
    assert (await ui.http.get("/admin/grants")).status_code == 200


async def test_pages_need_a_session(ui: UiClient) -> None:
    response = await ui.http.get("/admin/grants")
    assert response.status_code == 303 and response.headers["location"] == "/admin/login"


async def test_a_bearer_token_is_no_session(ui: UiClient, make_token: MakeToken) -> None:
    response = await ui.http.get("/admin/grants", headers=bearer(make_token()))
    assert response.status_code == 303 and response.headers["location"] == "/admin/login"


async def test_the_mcp_endpoint_ignores_the_session_cookie(ui: UiClient) -> None:
    await make_user(ui.store, "bob", PASSWORD)
    await ui.login("bob", PASSWORD)
    assert "bsmcp_session" in ui.http.cookies
    response = await ui.http.post(
        MCP_PATH,
        json=INITIALIZE,
        headers=MCP_HEADERS,
        cookies={"bsmcp_session": ui.http.cookies["bsmcp_session"]},
    )
    assert response.status_code == 401


async def test_sessions_expire(ui: UiClient, store_clock: StoreClock) -> None:
    await make_user(ui.store, "bob", PASSWORD)
    await ui.login("bob", PASSWORD)
    store_clock.now += 480 * 60 - 1
    assert (await ui.http.get("/admin/grants")).status_code == 200
    store_clock.now += 1
    assert (await ui.http.get("/admin/grants")).status_code == 303


async def test_signing_in_again_replaces_the_session(ui: UiClient) -> None:
    await make_user(ui.store, "bob", PASSWORD)
    first = (await ui.login("bob", PASSWORD)).cookies["bsmcp_session"]
    second = (await ui.login("bob", PASSWORD)).cookies["bsmcp_session"]
    assert first != second
    ui.http.cookies.clear()
    old = await ui.http.get("/admin/grants", cookies={"bsmcp_session": first})
    assert old.status_code == 303
    new = await ui.http.get("/admin/grants", cookies={"bsmcp_session": second})
    assert new.status_code == 200


async def test_a_new_password_is_forced_first(ui: UiClient) -> None:
    await make_user(ui.store, "bob", "initial password!", must_change=True)
    response = await ui.login("bob", "initial password!")
    assert response.headers["location"] == "/admin/password"
    assert (await ui.http.get("/admin/grants")).headers["location"] == "/admin/password"
    changed = await ui.post(
        "/admin/password",
        {"current": "initial password!", "new": "my own password!", "again": "my own password!"},
        from_page="/admin/password",
    )
    assert changed.status_code == 303
    assert (await ui.http.get("/admin/grants")).status_code == 200
    user = await ui.store.user_by_name("bob")
    assert user is not None and not user.must_change_password


async def test_a_password_change_checks_and_ends_other_sessions(ui: UiClient) -> None:
    await make_user(ui.store, "bob", PASSWORD)
    other = (await ui.login("bob", PASSWORD)).cookies["bsmcp_session"]
    ui.http.cookies.clear()
    await ui.login("bob", PASSWORD)
    for data, message in (
        ({"current": "wrong password!", "new": "x" * 12, "again": "x" * 12}, "is wrong"),
        ({"current": PASSWORD, "new": "short", "again": "short"}, "at least 12"),
        ({"current": PASSWORD, "new": "y" * 12, "again": "z" * 12}, "do not match"),
    ):
        refused = await ui.post("/admin/password", data, from_page="/admin/password")
        assert refused.status_code == 200 and message in refused.text
    changed = await ui.post(
        "/admin/password",
        {"current": PASSWORD, "new": "my own password!", "again": "my own password!"},
        from_page="/admin/password",
    )
    assert changed.status_code == 303
    assert (await ui.http.get("/admin/grants")).status_code == 200
    old = await ui.http.get("/admin/grants", cookies={"bsmcp_session": other})
    assert old.status_code == 303


async def test_sign_out_ends_the_session(ui: UiClient) -> None:
    await make_user(ui.store, "bob", PASSWORD)
    cookie = (await ui.login("bob", PASSWORD)).cookies["bsmcp_session"]
    out = await ui.post("/admin/logout", {}, from_page="/admin/grants")
    assert out.status_code == 303 and out.headers["location"] == "/admin/login"
    assert (await ui.http.get("/admin/grants")).status_code == 303
    replayed = await ui.http.get("/admin/grants", cookies={"bsmcp_session": cookie})
    assert replayed.status_code == 303  # deleted on the server, not just in the browser


async def test_sign_in_and_out_are_audited(ui: UiClient) -> None:
    bob = await make_user(ui.store, "bob", PASSWORD)
    await ui.login("bob", "not the password")
    await ui.login("nobody", "not the password")
    await ui.login("bob", PASSWORD)
    await ui.post("/admin/logout", {}, from_page="/admin/grants")
    rows = await ui.store.audit_rows(offset=0, count=10)
    assert [(r.action, r.actor_id, r.target) for r in reversed(rows)] == [
        ("login_failed", None, f"user:{bob.id}"),
        ("login_failed", None, ""),
        ("login", bob.id, f"user:{bob.id}"),
        ("logout", bob.id, f"user:{bob.id}"),
    ]


async def test_the_session_cookie_is_not_logged(ui: UiClient, json_logs: Any) -> None:
    await make_user(ui.store, "bob", PASSWORD)
    await ui.login("bob", "not the password")
    response = await ui.login("bob", PASSWORD)
    cookie = response.cookies["bsmcp_session"]
    page = await ui.http.get("/admin/grants")
    csrf = ui.csrf(page)
    text = str(json_logs())
    for secret in (cookie, csrf, PASSWORD, "not the password", "bob"):
        assert secret not in text
    lines = [r for r in json_logs() if r.get("action") == "login"]
    assert [(r["outcome"], r.get("user_id")) for r in lines] == [("failed", 1), ("ok", 1)]


async def test_no_admin_yet_says_how_to_create_one(ui: UiClient) -> None:
    page = await ui.http.get("/admin/login")
    assert "bookstack-mcp admin create" in page.text
    await make_user(ui.store, "alice", PASSWORD, role="admin")
    assert "bookstack-mcp admin create" not in (await ui.http.get("/admin/login")).text


async def test_the_navigation_shows_admin_links_to_admins_only(ui: UiClient) -> None:
    await make_user(ui.store, "bob", PASSWORD)
    await make_user(ui.store, "alice", PASSWORD, role="admin")
    await ui.login("bob", PASSWORD)
    assert "/admin/users" not in (await ui.http.get("/admin/grants")).text
    ui.http.cookies.clear()
    await ui.login("alice", PASSWORD)
    assert "/admin/users" in (await ui.http.get("/admin/grants")).text


async def test_the_referrer_policy_keeps_the_browsers_origin(ui: UiClient) -> None:
    page = await ui.http.get("/admin/login")
    assert page.headers["referrer-policy"] == "same-origin"
    assert 'name="referrer"' not in page.text  # no meta tag overriding the header


async def test_a_browsers_sign_in_post_is_accepted(ui: UiClient) -> None:
    """The headers a browser sends for the sign-in form under `Referrer-Policy: same-origin`."""
    await make_user(ui.store, "bob", PASSWORD)
    page = await ui.http.get("/admin/login")
    login = page.cookies["bsmcp_login"]
    ui.http.cookies.clear()
    response = await ui.http.post(
        "/admin/login",
        content=f"login={login}&username=bob&password=a+long+password%21".encode(),
        headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "Origin": ORIGIN,
            "Referer": f"{ORIGIN}/admin/login",
            "Sec-Fetch-Site": "same-origin",
            "Sec-Fetch-Mode": "navigate",
            "Sec-Fetch-Dest": "document",
            "Sec-Fetch-User": "?1",
            "Cookie": f"bsmcp_login={login}",
        },
    )
    assert response.status_code == 303 and response.headers["location"] == "/admin/grants"


async def test_origin_null_is_refused(ui: UiClient) -> None:
    """What browsers send under `Referrer-Policy: no-referrer`: the UI refuses it."""
    await make_user(ui.store, "bob", PASSWORD)
    await ui.http.get("/admin/login")
    response = await ui.http.post(
        "/admin/login",
        data={"username": "bob", "password": PASSWORD, "login": ui.http.cookies["bsmcp_login"]},
        headers={"Origin": "null"},
    )
    assert response.status_code == 403


class CountingVerify:
    def __init__(self) -> None:
        self.calls = 0
        self.real = auth_views.verify_password

    async def __call__(self, hashed: str | None, password: str) -> bool:
        self.calls += 1
        await asyncio.sleep(0.01)  # every attempt is in flight before any finishes
        return await self.real(hashed, password)


async def test_concurrent_sign_ins_cannot_pass_the_throttle(
    ui: UiClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    await make_user(ui.store, "bob", PASSWORD)
    counting = CountingVerify()
    monkeypatch.setattr(auth_views, "verify_password", counting)
    await ui.http.get("/admin/login")
    login = ui.http.cookies["bsmcp_login"]

    async def attempt() -> httpx2.Response:
        return await ui.http.post(
            "/admin/login",
            data={"username": "bob", "password": "not the password", "login": login},
            headers={"Origin": ORIGIN},
            cookies={"bsmcp_login": login},
        )

    responses = await asyncio.gather(*(attempt() for _ in range(12)))
    assert all("Sign-in failed." in r.text for r in responses)
    assert counting.calls == 5


async def test_concurrent_password_guesses_cannot_pass_the_throttle(
    ui: UiClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    await make_user(ui.store, "bob", PASSWORD)
    await ui.login("bob", PASSWORD)
    csrf = ui.csrf(await ui.http.get("/admin/password"))
    counting = CountingVerify()
    monkeypatch.setattr(auth_views, "verify_password", counting)

    async def attempt() -> httpx2.Response:
        return await ui.http.post(
            "/admin/password",
            data={"csrf": csrf, "current": "wrong password!", "new": "x" * 12, "again": "x" * 12},
            headers={"Origin": ORIGIN},
        )

    responses = await asyncio.gather(*(attempt() for _ in range(12)))
    assert all(r.status_code == 200 for r in responses)
    assert counting.calls == 5


async def _reset(ui: UiClient) -> None:
    """What an admin's reset of bob's password does, here while a request of bob's runs."""
    bob = await ui.store.user_by_name("bob")
    assert bob is not None
    new = await hash_password("reset by an admin")
    await ui.store.reset_password(bob.id, new, by=None, must_change_password=True)


async def _reset_stands(ui: UiClient) -> None:
    bob = await ui.store.user_by_name("bob")
    assert bob is not None and bob.must_change_password
    assert await verify_password(bob.password_hash, "reset by an admin")
    assert (await ui.http.get("/admin/grants")).headers["location"] == "/admin/login"


async def test_a_password_change_does_not_undo_a_reset_made_meanwhile(
    ui: UiClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    await make_user(ui.store, "bob", PASSWORD)
    await ui.login("bob", PASSWORD)

    async def slow(password: str) -> str:
        await _reset(ui)
        return await hash_password(password)

    monkeypatch.setattr(auth_views, "hash_password", slow)
    new = "my own password!"
    response = await ui.post(
        "/admin/password",
        {"current": PASSWORD, "new": new, "again": new},
        from_page="/admin/password",
    )
    assert response.headers["location"] == "/admin/login"
    await _reset_stands(ui)
    assert "password_changed" not in [
        row.action for row in await ui.store.audit_rows(offset=0, count=100)
    ]


@pytest.mark.parametrize("rehash", [False, True])
async def test_a_sign_in_with_a_password_reset_meanwhile_fails(
    ui: UiClient, monkeypatch: pytest.MonkeyPatch, rehash: bool
) -> None:
    await make_user(ui.store, "bob", PASSWORD)

    async def slow(hashed: str | None, password: str) -> bool:
        ok = await verify_password(hashed, password)
        await _reset(ui)
        return ok

    monkeypatch.setattr(auth_views, "verify_password", slow)
    monkeypatch.setattr(auth_views, "needs_rehash", lambda _hashed: rehash)
    response = await ui.login("bob", PASSWORD)
    assert response.status_code == 200 and "Sign-in failed." in response.text
    assert "bsmcp_session" not in response.cookies
    await _reset_stands(ui)
    actions = [row.action for row in await ui.store.audit_rows(offset=0, count=100)]
    assert "login_failed" in actions and "login" not in actions


async def test_a_sign_in_renews_an_old_hash(ui: UiClient, monkeypatch: pytest.MonkeyPatch) -> None:
    before = await make_user(ui.store, "bob", PASSWORD, must_change=True)
    monkeypatch.setattr(auth_views, "needs_rehash", lambda _hashed: True)
    assert (await ui.login("bob", PASSWORD)).headers["location"] == "/admin/password"
    after = await ui.store.user(before.id)
    assert after is not None and after.password_hash != before.password_hash
    assert after.must_change_password and await verify_password(after.password_hash, PASSWORD)


async def test_a_successful_sign_in_gives_back_its_attempt(ui: UiClient) -> None:
    await make_user(ui.store, "bob", PASSWORD)
    for _ in range(25):  # more than the address limit, all successful
        response = await ui.login("bob", PASSWORD)
        assert response.status_code == 303


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("POST", "/admin"),
        ("DELETE", "/admin"),
        ("POST", "/admin/"),
        ("HEAD", "/admin/no-such-page"),
        ("PROPFIND", "/admin/login"),
        ("PUT", "/admin/static/ui.css"),
        ("GET", "/admin/logout"),
    ],
)
async def test_odd_methods_get_the_strict_headers(ui: UiClient, method: str, path: str) -> None:
    response = await ui.http.request(method, path)
    assert response.status_code in (404, 405)
    assert_strict_headers(response)
