"""The web UI's routes on the FastMCP HTTP app.

Every route is a FastMCP custom route on the same Starlette app as `/mcp`, so FastMCP's Host
and Origin guard (`http_transport.http_options`) applies to it. Custom routes skip the bearer
token requirement: the UI authenticates by its session cookie alone (`ui.sessions`), and a
bearer token on an `/admin` request counts for nothing. The `/mcp` endpoint, in turn, takes
bearer tokens only, never the cookie.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from datetime import UTC, datetime
from importlib import resources
from typing import Any

import jinja2
from fastmcp import FastMCP

from bookstack_mcp.accounts.connections import Connections
from bookstack_mcp.accounts.store import Store
from bookstack_mcp.accounts.throttle import LoginThrottle, ReadLimit
from bookstack_mcp.client import BookStackClient
from bookstack_mcp.config import ConfigError, Settings
from bookstack_mcp.scope import Scope

__all__ = ["UI_PREFIX", "Ui", "add_ui_routes", "make_templates", "stylesheet_bytes"]

UI_PREFIX = "/admin"
_ANY_METHOD = ["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"]


@dataclass
class Ui:
    """What the UI's views need; one per server."""

    settings: Settings
    store: Store
    client: BookStackClient
    env_scope: Scope
    throttle: LoginThrottle
    templates: jinja2.Environment
    reads: ReadLimit = field(default_factory=ReadLimit)
    """The grant pages' BookStack reads per user."""

    @property
    def connections(self) -> Connections:
        return Connections(self.store)

    @property
    def oauth(self) -> bool:
        """Whether clients sign in here (the built-in OAuth server) rather than at Keycloak."""
        return self.settings.oauth_issuer is None


def stylesheet_bytes() -> bytes:
    """The compiled stylesheet (source in `styles/`, see AGENTS.md)."""
    return (resources.files("bookstack_mcp.ui") / "static" / "ui.css").read_bytes()


def make_templates() -> jinja2.Environment:
    """The templates: everything escaped (names from BookStack and users are untrusted), and
    an undefined name is an error rather than empty text."""
    env = jinja2.Environment(
        loader=jinja2.PackageLoader("bookstack_mcp.ui", "templates"),
        autoescape=True,
        undefined=jinja2.StrictUndefined,
    )
    # In the stylesheet's URL, so a browser never pairs new pages with a cached old one.
    env.globals["css_version"] = hashlib.sha256(stylesheet_bytes()).hexdigest()[:12]
    env.filters["utc"] = _utc
    env.filters["iso"] = _iso
    return env


def _utc(timestamp: int) -> str:
    """A store time (Unix seconds) as `2026-12-20 14:05 UTC`."""
    return datetime.fromtimestamp(timestamp, UTC).strftime("%Y-%m-%d %H:%M UTC")


def _iso(timestamp: int) -> str:
    """A store time (Unix seconds) as `2026-12-20T14:05:09Z`."""
    return datetime.fromtimestamp(timestamp, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def add_ui_routes(mcp: FastMCP[Any], ui: Ui) -> None:
    """Register every `/admin` route with `mcp.custom_route`; pages that need a sign-in run
    through `security.guarded`, the others through `security.run`. Only for the HTTP transport
    with the accounts store. The catch-all for unknown `/admin` paths comes last, so register
    new routes in here, before it."""
    from bookstack_mcp.ui import admin_views, auth_views, authorize_views, grant_views
    from bookstack_mcp.ui.security import not_found, public_origin

    if ui.settings.transport != "http" or ui.settings.db_path is None:
        raise ValueError("the web UI needs the HTTP transport and BOOKSTACK_MCP_DB_PATH")
    if public_origin(ui.settings) is None:
        # `config` refuses such a URL already; without an origin every form post would be 403.
        raise ConfigError(
            "BOOKSTACK_MCP_PUBLIC_URL must be the server's base URL (scheme, host and port) "
            "for the web UI"
        )
    for path, methods, endpoint in [
        *auth_views.routes(ui),
        *grant_views.routes(ui),
        *admin_views.routes(ui),
        *(authorize_views.routes(ui) if ui.oauth else ()),
    ]:
        mcp.custom_route(path, methods=methods, include_in_schema=False)(endpoint)
    mcp.custom_route(f"{UI_PREFIX}/{{rest:path}}", methods=_ANY_METHOD, include_in_schema=False)(
        not_found(ui)
    )
