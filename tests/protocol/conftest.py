"""Shared pieces for protocol tests: settings, a fake BookStack and server factories.

Protocol tests drive the server through FastMCP's in-memory `Client`. The BookStack client is
the real `BookStackClient` on an `httpx2.MockTransport`, so tools run their real request path
against canned responses. Use these only to test MCP behaviour and error mapping; claims about
BookStack's API belong in integration tests.

Example:

    async def test_get_page(make_server, fake_bookstack):
        fake_bookstack.add("GET", "/api/pages/1", {"id": 1, "name": "Intro"})
        async with Client(make_server(tools=[get_page])) as mcp:
            result = await mcp.call_tool("get_page", {"page_id": 1})
        assert result.structured_content["name"] == "Intro"
"""

from __future__ import annotations

import io
import json
import logging
import re
import time
import urllib.parse
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx2
import pytest
from fastmcp import FastMCP

from bookstack_mcp.accounts.store import Store
from bookstack_mcp.accounts.tokens import new_grant_token, token_hash
from bookstack_mcp.client import BookStackClient, SystemInfo, endpoints
from bookstack_mcp.client.version import Features
from bookstack_mcp.config import Settings, parse_grant
from bookstack_mcp.logs import setup_logging
from bookstack_mcp.scope import Scope
from bookstack_mcp.server import build_server
from bookstack_mcp.tools import ToolSpec

BASE_URL = "https://docs.example.com"
VERSION = "v26.09.2"
"""The BookStack version protocol tests run against unless they name another."""


def system_info(version: str = VERSION) -> SystemInfo:
    return SystemInfo(version=version, instance_id="test", app_name="BookStack", base_url=BASE_URL)


def make_settings(**overrides: Any) -> Settings:
    values: dict[str, Any] = {"url": BASE_URL, "token_id": "id", "token_secret": "secret"}
    values.update(overrides)
    return Settings(**values, _env_file=None)


LIST_PARAMS = frozenset({"count", "offset", "sort"})
"""Query parameters of every list endpoint, which BookStack's API docs do not list as fields."""


def form_fields(request: httpx2.Request) -> dict[str, str] | None:
    """The fields of a form body (multipart or URL-encoded), with the values of text fields;
    `None` for any other body."""
    content_type = request.headers.get("content-type", "")
    body = request.read()
    if content_type.startswith("application/x-www-form-urlencoded"):
        pairs = urllib.parse.parse_qsl(body.decode(), keep_blank_values=True)
        return dict(pairs)
    if content_type.startswith("multipart/form-data"):
        text = body.decode("utf-8", "replace")
        names = re.findall(r'form-data; name="([^"]+)"', text)
        values = dict(re.findall(r'form-data; name="([^"]+)"\r\n\r\n([^\r]*)\r\n', text))
        return {name: values.get(name, "") for name in names}
    return None


def unregistered(request: httpx2.Request, features: Features | None = None) -> list[str]:
    """What a request sends that `bookstack_mcp.client.endpoints` does not list for a BookStack
    version with `features` (by default that of `VERSION`): its endpoint, or fields of its
    query or its JSON or form body.

    Like Laravel, a form `POST` with `_method` goes to the endpoint of that method; list
    parameters count as fields except on list endpoints.
    """
    features = features or Features.from_version(VERSION)
    form = form_fields(request)
    method = request.method
    if form is not None and method == "POST" and "_method" in form:
        method = form.pop("_method").upper()
    endpoint = endpoints.find(method, request.url.path)
    if endpoint is None:
        return [f"{method} {request.url.path}"]
    if not endpoint.available(features):
        return [f"{endpoint}: not on this BookStack version (needs {endpoint.needs})"]
    sent = {
        name
        for name in request.url.params
        if not (endpoint.listing and (name in LIST_PARAMS or name.startswith("filter[")))
    }
    if form is not None:
        sent |= set(form)
    elif request.headers.get("content-type", "").startswith("application/json"):
        body = request.read()
        payload = json.loads(body) if body else None
        sent |= set(payload) if isinstance(payload, dict) else set()
    return [f"{endpoint}: field {name!r}" for name in sorted(sent - endpoint.fields_on(features))]


class RegistryCheck:
    """A fake BookStack's handler for `httpx2.MockTransport` that first notes what each request
    sends outside `bookstack_mcp.client.endpoints`; `verify()` fails the test if anything.

    Every request a tool sends must be in the registry the contract test checks against
    BookStack's API docs. `bookstack_client` checks every protocol test this way; wrap the
    handler of a transport built in a test the same way.
    """

    def __init__(self, handler: Callable[[httpx2.Request], Any], version: str = VERSION) -> None:
        self.handler = handler
        self.features = Features.from_version(version)
        """What the BookStack version under test has; `make_server` sets it from `version`."""
        self.outside: list[str] = []

    def __call__(self, request: httpx2.Request) -> Any:
        self.outside += unregistered(request, self.features)
        return self.handler(request)

    def verify(self) -> None:
        assert not self.outside, (
            "requests outside bookstack_mcp.client.endpoints; register them there: "
            f"{sorted(set(self.outside))}"
        )


@dataclass
class FakeBookStack:
    """Canned responses by `(method, path)`; unknown routes answer 404 like BookStack.

    A callable body is called with the request, for answers that depend on its query.
    """

    routes: dict[tuple[str, str], tuple[int, Any]] = field(default_factory=dict)
    requests: list[httpx2.Request] = field(default_factory=list)

    def add(self, method: str, path: str, body: Any, status: int = 200) -> None:
        self.routes[(method.upper(), path)] = (status, body)

    def handler(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(request)
        status, body = self.routes.get(
            (request.method, request.url.path),
            (404, {"error": {"code": 404, "message": "Not found"}}),
        )
        if callable(body):
            body = body(request)
        return httpx2.Response(status, json=body)


@pytest.fixture
def fake_bookstack() -> FakeBookStack:
    return FakeBookStack()


@pytest.fixture
def registry_check(fake_bookstack: FakeBookStack) -> RegistryCheck:
    return RegistryCheck(fake_bookstack.handler)


@pytest.fixture
async def bookstack_client(registry_check: RegistryCheck) -> AsyncIterator[BookStackClient]:
    """The client on `fake_bookstack` (or a module's own fake), through `registry_check`."""
    client = BookStackClient(
        BASE_URL, "id", "secret", transport=httpx2.MockTransport(registry_check)
    )
    yield client
    await client.aclose()
    registry_check.verify()


MakeServer = Callable[..., FastMCP[Any]]


@pytest.fixture
def make_server(bookstack_client: BookStackClient, registry_check: RegistryCheck) -> MakeServer:
    """`make_server(tools=[...], version="v26.05.5", read_only=True, ...)`.

    Keyword arguments other than `tools` and `version` are settings fields; `scope` may
    also be a built `Scope`, used as it is. `version` also sets what `registry_check` allows.
    """

    def factory(
        *,
        tools: Sequence[ToolSpec],
        version: str = VERSION,
        scope: Scope | str | None = None,
        **settings: Any,
    ) -> FastMCP[Any]:
        registry_check.features = Features.from_version(version)
        if scope is not None and not isinstance(scope, Scope):
            settings["scope"] = scope  # the BOOKSTACK_MCP_SCOPE text
            scope = None
        return build_server(
            make_settings(**settings),
            bookstack_client,
            system_info(version),
            tools=tools,
            scope=scope,
        )

    return factory


MISSING_PAGE = {"error": {"code": 404, "message": "Page not found."}}
MISSING_CHAPTER = {"error": {"code": 404, "message": "The requested resource could not be found."}}
MISSING_BOOK = {"error": {"code": 404, "message": "The requested resource could not be found."}}
MISSING_SHELF = {"error": {"code": 404, "message": "Shelf not found."}}
SECRET = "Quarterly salaries"  # noqa: S105 - page text that must not leak


def page(page_id: int, book_id: int, **fields: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "id": page_id,
        "name": f"{SECRET} {page_id}",
        "book_id": book_id,
        "chapter_id": 0,
        "editor": "markdown",
        "markdown": f"{SECRET}: the content of page {page_id}.",
        "raw_html": "",
        "html": "",
        "updated_at": "2026-10-01T10:00:00.000000Z",
        "revision_count": 1,
        "tags": [],
    }
    body.update(fields)
    return body


@pytest.fixture
def library(fake_bookstack: FakeBookStack) -> FakeBookStack:
    """Shelf 7 holds book 3; pages 10, 20, 30 and 90 live in books 1, 2, 3 and 9."""
    fake_bookstack.add("GET", "/api/shelves/7", {"id": 7, "books": [{"id": 3, "name": "C"}]})
    for page_id, book_id in ((10, 1), (20, 2), (30, 3), (90, 9)):
        fake_bookstack.add("GET", f"/api/pages/{page_id}", page(page_id, book_id))
    fake_bookstack.add("GET", "/api/pages/99", MISSING_PAGE, status=404)
    fake_bookstack.add("GET", "/api/chapters/11", {"id": 11, "book_id": 1, "name": "Ch"})
    fake_bookstack.add("GET", "/api/chapters/91", {"id": 91, "book_id": 9, "name": SECRET})
    fake_bookstack.add("GET", "/api/chapters/99", MISSING_CHAPTER, status=404)
    fake_bookstack.add("GET", "/api/books/99", MISSING_BOOK, status=404)
    fake_bookstack.add("GET", "/api/shelves/99", MISSING_SHELF, status=404)
    return fake_bookstack


@pytest.fixture
def json_logs() -> Iterator[Callable[[], list[dict[str, Any]]]]:
    """Set up the JSON logging at DEBUG; call the result to get the records written so far."""
    root = logging.getLogger()
    handlers, level = root.handlers[:], root.level
    setup_logging("DEBUG")
    stream = io.StringIO()
    [handler] = [h for h in root.handlers if type(h) is logging.StreamHandler]
    handler.setStream(stream)

    def read() -> list[dict[str, Any]]:
        return [json.loads(line) for line in stream.getvalue().splitlines()]

    yield read
    root.handlers[:] = handlers
    root.setLevel(level)


class StoreClock:
    """The store's clock in protocol tests: real time at the start (the SDK checks a token's
    `expires_at` against `time.time()`), moved on by tests that need time to pass."""

    def __init__(self) -> None:
        self.now = int(time.time())

    def __call__(self) -> int:
        return self.now


@pytest.fixture
def store_clock() -> StoreClock:
    return StoreClock()


@pytest.fixture
async def store(tmp_path: Path, store_clock: StoreClock) -> AsyncIterator[Store]:
    opened = await Store.open(tmp_path / "store.sqlite3", clock=store_clock)
    yield opened
    await opened.close()


IssueGrant = Callable[..., Awaitable[str]]


@pytest.fixture
def issue_grant(store: Store) -> IssueGrant:
    """`await issue_grant("book:1=r", allowance="book:1=rcu", role="user")`: a user (created
    once per name) with that allowance, a grant with those entries, issued; returns the token."""

    async def factory(
        entries: str,
        *,
        allowance: str | None = None,
        role: str = "user",
        username: str = "bob",
        days: int = 30,
    ) -> str:
        user = await store.user_by_name(username) or await store.create_user(
            username,
            "unused-hash",
            role=role,  # type: ignore[arg-type]
            must_change_password=False,
        )
        if allowance is not None:
            await store.set_allowance(user.id, parse_grant(allowance), {}, by=None)
        grant = await store.create_grant(user.id, "test")
        await store.set_grant_entries(grant.id, parse_grant(entries), {})
        token = new_grant_token()
        await store.issue_token(grant.id, token_hash(token), expires_at=store.now() + days * 86400)
        return token

    return factory
