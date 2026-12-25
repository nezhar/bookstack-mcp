"""The web UI's cookie, Origin and id helpers."""

from __future__ import annotations

from typing import Any

import pytest
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import Response

from bookstack_mcp.config import Settings
from bookstack_mcp.ui.security import (
    check_origin,
    parse_id,
    same_token,
    secure_cookies,
    set_cookie,
)

ISSUER = "https://keycloak.example.com/realms/team"


def settings(public_url: str | None, **overrides: Any) -> Settings:
    values: dict[str, Any] = {"url": "https://docs.example.com", "token_id": "id"}
    values["token_secret"] = "secret"  # noqa: S105 - a test value
    if public_url is not None:
        values |= {"transport": "http", "public_url": public_url, "oauth_issuer": ISSUER}
    return Settings(**(values | overrides), _env_file=None)


def request(method: str, **headers: str) -> Request:
    scope: dict[str, Any] = {
        "type": "http",
        "method": method,
        "path": "/admin/login",
        "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()],
    }
    return Request(scope)


def test_cookies_are_secure_unless_the_public_url_is_loopback_http() -> None:
    assert secure_cookies(settings("https://mcp.example.com"))
    assert secure_cookies(settings("https://localhost:8443"))
    assert not secure_cookies(settings("http://127.0.0.1:8000"))


@pytest.mark.parametrize("public_url", ["https://mcp.example.com", "http://localhost:8000"])
def test_cookie_flags(public_url: str) -> None:
    response = Response()
    set_cookie(response, "bsmcp_session", "value", settings=settings(public_url), max_age=60)
    header = response.headers["set-cookie"]
    for flag in ("HttpOnly", "SameSite=strict", "Path=/admin", "Max-Age=60"):
        assert flag in header
    assert ("Secure" in header) == public_url.startswith("https://")


@pytest.mark.parametrize(
    ("origin", "ok"),
    [
        ("https://mcp.example.com", True),
        ("https://MCP.example.com", True),
        ("https://mcp.example.com:443", True),
        (None, False),
        ("null", False),
        ("", False),
        ("http://mcp.example.com", False),
        ("https://mcp.example.com:8443", False),
        ("https://evil.example.com", False),
        ("https://mcp.example.com.evil.example", False),
    ],
)
def test_posts_need_the_public_origin(origin: str | None, ok: bool) -> None:
    headers = {} if origin is None else {"Origin": origin}
    assert check_origin(request("POST", **headers), settings("https://mcp.example.com")) is ok


def test_origin_with_a_port() -> None:
    local = settings("http://localhost:8000")
    assert check_origin(request("POST", Origin="http://localhost:8000"), local)
    assert not check_origin(request("POST", Origin="http://localhost"), local)


@pytest.mark.parametrize("text", ["1", "42", str(10**18 - 1)])
def test_ids(text: str) -> None:
    assert parse_id(text) == int(text)


@pytest.mark.parametrize("text", ["", "0", "-1", "+1", " 1", "1.0", "1e3", "٣", str(10**18), "x"])
def test_bad_ids_are_400(text: str) -> None:
    with pytest.raises(HTTPException) as caught:
        parse_id(text)
    assert caught.value.status_code == 400


def test_same_token() -> None:
    assert same_token("abc", "abc")
    assert not same_token("abc", "abd")
    assert not same_token("", "")
    assert not same_token("ä", "a")


def test_the_ui_needs_the_http_transport_and_the_store() -> None:
    from typing import cast

    import jinja2
    from fastmcp import FastMCP

    from bookstack_mcp.accounts.store import Store
    from bookstack_mcp.accounts.throttle import LoginThrottle
    from bookstack_mcp.client import BookStackClient
    from bookstack_mcp.scope import Scope
    from bookstack_mcp.ui.app import Ui, add_ui_routes

    for config in (
        settings("https://mcp.example.com"),  # no store
        settings(None, db_path="/data/store.sqlite3"),  # stdio
    ):
        ui = Ui(
            config,
            cast(Store, None),
            cast(BookStackClient, None),
            cast(Scope, None),
            LoginThrottle(),
            jinja2.Environment(autoescape=True),
        )
        mcp: FastMCP[Any] = FastMCP("test")
        with pytest.raises(ValueError, match="BOOKSTACK_MCP_DB_PATH"):
            add_ui_routes(mcp, ui)
        assert mcp._get_additional_http_routes() == []
