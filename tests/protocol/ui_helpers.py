"""The web UI under test: the real HTTP app (`mcp.http_app`) with the `/admin` routes, on an
in-process transport. Test modules import the fixtures by name to use them."""

from __future__ import annotations

import re
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

import httpx2
import pytest

from bookstack_mcp.accounts.passwords import hash_password
from bookstack_mcp.accounts.store import Role, Store, User
from bookstack_mcp.accounts.throttle import LoginThrottle
from bookstack_mcp.client import BookStackClient
from bookstack_mcp.http_transport import MCP_PATH, build_auth, http_options
from bookstack_mcp.scope import Scope
from bookstack_mcp.server import build_server
from bookstack_mcp.ui.app import Ui, add_ui_routes, make_templates

from .conftest import system_info
from .http_helpers import PUBLIC_URL, http_settings

__all__ = ["ORIGIN", "PUBLIC_URL", "UiClient", "browser_origin", "make_user", "ui"]


def browser_origin(url: str) -> str:
    """The `Origin` a browser sends for a page under `url`: scheme, host, and the port only
    when it is not the scheme's default (RFC 6454 serialization)."""
    parts = urlsplit(url)
    default = {"https": 443, "http": 80}[parts.scheme]
    port = "" if parts.port in (None, default) else f":{parts.port}"
    return f"{parts.scheme}://{parts.hostname}{port}"


ORIGIN = browser_origin(PUBLIC_URL)


@dataclass
class UiClient:
    http: httpx2.AsyncClient
    store: Store
    db_path: Path
    app: Ui
    """The UI's own state, for tests that change its limits."""

    async def login(self, username: str, password: str) -> httpx2.Response:
        page = await self.http.get("/admin/login")
        login = page.cookies.get("bsmcp_login") or self.http.cookies.get("bsmcp_login")
        return await self.http.post(
            "/admin/login",
            data={"username": username, "password": password, "login": login or ""},
            headers={"Origin": ORIGIN},
        )

    def csrf(self, page: httpx2.Response) -> str:
        found = re.search(r'name="csrf" value="([^"]+)"', page.text)
        assert found, page.text
        return found.group(1)

    async def post(self, path: str, data: dict[str, str], *, from_page: str) -> httpx2.Response:
        page = await self.http.get(from_page)
        return await self.http.post(
            path, data={"csrf": self.csrf(page), **data}, headers={"Origin": ORIGIN}
        )


@pytest.fixture
async def ui(
    bookstack_client: BookStackClient,
    jwks_client: httpx2.AsyncClient,
    store: Store,
    tmp_path: Path,
) -> AsyncIterator[UiClient]:
    db_path = tmp_path / "store.sqlite3"
    settings = http_settings(db_path=str(db_path))
    mcp = build_server(
        settings,
        bookstack_client,
        system_info(),
        tools=[],
        auth=build_auth(settings, jwks_client=jwks_client, store=store),
    )
    scope = Scope.from_settings(settings, bookstack_client)
    state = Ui(settings, store, bookstack_client, scope, LoginThrottle(), make_templates())
    add_ui_routes(mcp, state)
    app = mcp.http_app(path=MCP_PATH, **http_options(settings))
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app), base_url=PUBLIC_URL, follow_redirects=False
    ) as http:
        yield UiClient(http, store, db_path, state)


async def make_user(
    store: Store, name: str, password: str, *, role: Role = "user", must_change: bool = False
) -> User:
    return await store.create_user(
        name, await hash_password(password), role=role, must_change_password=must_change
    )
