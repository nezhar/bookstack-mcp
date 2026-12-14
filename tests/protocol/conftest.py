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
from collections.abc import AsyncIterator, Callable, Iterator, Sequence
from dataclasses import dataclass, field
from typing import Any

import httpx2
import pytest
from fastmcp import FastMCP

from bookstack_mcp.client import BookStackClient, SystemInfo, endpoints
from bookstack_mcp.client.version import Features
from bookstack_mcp.config import Settings
from bookstack_mcp.logs import setup_logging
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


def unregistered(request: httpx2.Request, features: Features | None = None) -> list[str]:
    """What a request sends that `bookstack_mcp.client.endpoints` does not list for a BookStack
    version with `features` (by default that of `VERSION`): its endpoint, or fields of its
    query or its JSON or form body."""
    features = features or Features.from_version(VERSION)
    endpoint = endpoints.find(request.method, request.url.path)
    if endpoint is None:
        return [f"{request.method} {request.url.path}"]
    if not endpoint.available(features):
        return [f"{endpoint}: not on this BookStack version (needs {endpoint.needs})"]
    sent = {
        name
        for name in request.url.params
        if name not in LIST_PARAMS and not name.startswith("filter[")
    }
    body = request.read()
    content_type = request.headers.get("content-type", "")
    if content_type.startswith("application/json") and body:
        payload = json.loads(body)
        sent |= set(payload) if isinstance(payload, dict) else set()
    elif content_type.startswith("multipart/form-data"):
        sent |= set(re.findall(r'form-data; name="([^"]+)"', body.decode("utf-8", "replace")))
        sent.discard("_method")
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

    Keyword arguments other than `tools` and `version` are settings fields. `version` also
    sets what `registry_check` allows.
    """

    def factory(
        *, tools: Sequence[ToolSpec], version: str = VERSION, **settings: Any
    ) -> FastMCP[Any]:
        registry_check.features = Features.from_version(version)
        return build_server(
            make_settings(**settings), bookstack_client, system_info(version), tools=tools
        )

    return factory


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
