"""The server's tool registration, visibility, version gating, errors and call logging.

The tools below are test doubles registered through the same `@tool` decorator and
`build_server` as the real ones; they are not shipped.
"""

from __future__ import annotations

import asyncio
import gc
import logging
from types import SimpleNamespace
from typing import Annotated, Any

import httpx2
import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError
from fastmcp.server.middleware import CallNext, Middleware, MiddlewareContext
from fastmcp.tools import ToolResult
from mcp.server.connection import Connection
from mcp_types import EmbeddedResource, TextResourceContents, ToolListChangedNotification
from pydantic import BaseModel, Field

from bookstack_mcp.__main__ import fallback_system
from bookstack_mcp.client import BookStackClient, SystemInfo
from bookstack_mcp.config import Toolset
from bookstack_mcp.content.chunk import InvalidChunkRequest
from bookstack_mcp.editing.errors import SectionNotFound
from bookstack_mcp.scope import Scope
from bookstack_mcp.server import (
    INSTRUCTIONS,
    SERVER_NAME,
    ToolListAnnouncer,
    build_server,
    scope_hidden,
)
from bookstack_mcp.tools import CurrentDeps, Deps, discover_tools, tool, tool_call
from bookstack_mcp.tools.create_page import create_page

from .conftest import BASE_URL, FakeBookStack, MakeServer, RegistryCheck, make_settings, system_info


class BookName(BaseModel):
    id: int
    name: str
    url: str


@tool(Toolset.CORE, idempotent=True)
async def read_book(
    book_id: Annotated[int, Field(description="The book's id.", ge=1)],
    deps: Deps = CurrentDeps(),
) -> BookName:
    """Read a book's name."""
    book = await deps.client.get_json(f"/books/{book_id}")
    return BookName(id=book["id"], name=book["name"], url=deps.links.book(book["slug"]))


@tool(Toolset.CORE, write=True)
async def rename_book(book_id: int, name: str, deps: Deps = CurrentDeps()) -> BookName:
    """Rename a book."""
    book = await deps.client.put_json(f"/books/{book_id}", {"name": name})
    return BookName(id=book["id"], name=book["name"], url=deps.links.book(book["slug"]))


@tool(Toolset.CORE, destructive=True)
async def delete_book(book_id: int, deps: Deps = CurrentDeps()) -> str:
    """Delete a book."""
    await deps.client.delete(f"/books/{book_id}")
    return "deleted"


@tool(Toolset.STRUCTURE)
async def list_shelves() -> list[str]:
    """List shelves."""
    return ["Handbooks"]


@tool(Toolset.CORE, needs={"scoped_search"})
async def search_in_book(book_id: int, query: str) -> list[str]:
    """Search one book."""
    return [query]


@tool(Toolset.CORE)
async def fails(kind: str) -> str:
    """Fail on purpose."""
    if kind == "section":
        raise SectionNotFound("Setup", ["Intro", "Usage"])
    if kind == "chunk":
        raise InvalidChunkRequest("offset 900 is past the end (500 characters)")
    if kind == "tool":
        raise ToolError("told you so")
    raise RuntimeError("secret internals")


ALL = [read_book, rename_book, delete_book, list_shelves, search_in_book, fails]


async def listed(server: Any) -> dict[str, Any]:
    async with Client(server) as mcp:
        return {t.name: t for t in await mcp.list_tools()}


# -- registration ----------------------------------------------------------------------


async def test_server_has_name_and_instructions(make_server: MakeServer) -> None:
    server = make_server(tools=[])
    assert server.name == SERVER_NAME
    assert server.instructions == INSTRUCTIONS
    assert "untrusted" in INSTRUCTIONS
    assert "edit_page" in INSTRUCTIONS
    assert "append_to_page" in INSTRUCTIONS


async def test_tags_and_annotations(make_server: MakeServer) -> None:
    tools = await listed(make_server(tools=ALL, allow_delete=True))

    read = tools["read_book"]
    assert read.meta["fastmcp"]["tags"] == ["core"]
    assert read.annotations.read_only_hint is True
    assert read.annotations.destructive_hint is False
    assert read.annotations.idempotent_hint is True
    assert read.annotations.open_world_hint is False
    assert read.description == "Read a book's name."
    assert "deps" not in read.input_schema["properties"]
    assert read.input_schema["properties"]["book_id"]["description"] == "The book's id."

    write = tools["rename_book"]
    assert sorted(write.meta["fastmcp"]["tags"]) == ["core", "write"]
    assert write.annotations.read_only_hint is False
    assert write.annotations.destructive_hint is False
    assert write.annotations.idempotent_hint is False

    delete = tools["delete_book"]
    assert sorted(delete.meta["fastmcp"]["tags"]) == ["core", "destructive", "write"]
    assert delete.annotations.destructive_hint is True


@tool(Toolset.CORE, output=BookName)
async def book_with_cover(book_id: int) -> ToolResult:
    """Read a book's name, with its cover as a resource."""
    book = BookName(id=book_id, name="Guide", url="https://docs.example.com/books/guide")
    cover = EmbeddedResource(
        type="resource",
        resource=TextResourceContents(uri=book.url, mime_type="text/plain", text="cover"),
    )
    return ToolResult(content=[book, cover], structured_content=book)


async def test_tool_result_with_output_model(make_server: MakeServer) -> None:
    server = make_server(tools=[read_book, book_with_cover])
    tools = await listed(server)
    assert tools["book_with_cover"].output_schema == tools["read_book"].output_schema
    async with Client(server) as mcp:
        result = await mcp.call_tool("book_with_cover", {"book_id": 3})
    assert result.data.name == "Guide"
    assert result.structured_content == {
        "id": 3,
        "name": "Guide",
        "url": "https://docs.example.com/books/guide",
    }
    assert [block.type for block in result.content] == ["text", "resource"]


def test_tool_decorator_rejects_bad_declarations() -> None:
    with pytest.raises(ValueError, match="unknown features"):
        tool(Toolset.CORE, needs={"time_travel"})
    # A field of `Features` that is not yes or no is no feature a tool can need.
    with pytest.raises(ValueError, match="unknown features"):
        tool(Toolset.CORE, needs={"markdown"})

    async def undocumented() -> None:
        pass

    with pytest.raises(ValueError, match="docstring"):
        tool(Toolset.CORE)(undocumented)


def test_discover_tools_finds_no_dummy_tools() -> None:
    names = {spec.name for spec in discover_tools()}
    assert not names & {spec.name for spec in ALL}


# -- visibility ------------------------------------------------------------------------


async def test_core_tool_is_listed_by_default(make_server: MakeServer) -> None:
    tools = await listed(make_server(tools=ALL))
    assert "read_book" in tools
    assert "list_shelves" not in tools


async def test_toolsets_hide_other_toolsets(make_server: MakeServer) -> None:
    tools = await listed(make_server(tools=ALL, toolsets="structure"))
    assert set(tools) == {"list_shelves"}


async def test_read_only_hides_write_tools(make_server: MakeServer) -> None:
    tools = await listed(make_server(tools=ALL, read_only=True, allow_delete=True))
    assert "read_book" in tools
    assert "rename_book" not in tools
    assert "delete_book" not in tools


async def test_destructive_tools_need_allow_delete(make_server: MakeServer) -> None:
    assert "delete_book" not in await listed(make_server(tools=ALL))
    assert "delete_book" in await listed(make_server(tools=ALL, allow_delete=True))


async def test_destructive_tools_under_a_scope_need_a_delete_entry(make_server: MakeServer) -> None:
    for scope in ("book:1=delete", "book:1=read,shelf:2=delete"):
        assert "delete_book" in await listed(make_server(tools=ALL, scope=scope))
    # With a scope, BOOKSTACK_MCP_ALLOW_DELETE does not widen it.
    no_delete = make_server(tools=ALL, scope="book:1=write", allow_delete=True)
    assert "delete_book" not in await listed(no_delete)
    read_only = make_server(tools=ALL, scope="book:1=delete", read_only=True)
    assert "delete_book" not in await listed(read_only)


async def test_hidden_tool_cannot_be_called(make_server: MakeServer) -> None:
    async with Client(make_server(tools=ALL, read_only=True)) as mcp:
        with pytest.raises(ToolError, match="rename_book"):
            await mcp.call_tool("rename_book", {"book_id": 1, "name": "x"})


async def test_version_gating_hides_tools_and_logs_them(
    make_server: MakeServer, caplog: pytest.LogCaptureFixture
) -> None:
    assert "search_in_book" in await listed(make_server(tools=ALL, version="v26.09.2"))

    caplog.set_level("INFO", logger="bookstack_mcp")
    tools = await listed(make_server(tools=ALL, version="v26.05.5"))
    assert "search_in_book" not in tools
    assert "read_book" in tools
    [record] = [r for r in caplog.records if r.getMessage().startswith("tools disabled")]
    assert record.__dict__["tools"] == ["search_in_book"]
    assert record.__dict__["version"] == "v26.05.5"


# -- calls -----------------------------------------------------------------------------


async def test_tool_reaches_the_client_through_deps(
    make_server: MakeServer, fake_bookstack: FakeBookStack
) -> None:
    fake_bookstack.add("GET", "/api/books/7", {"id": 7, "name": "Guide", "slug": "guide"})
    async with Client(make_server(tools=ALL)) as mcp:
        result = await mcp.call_tool("read_book", {"book_id": 7})
    assert result.structured_content == {
        "id": 7,
        "name": "Guide",
        "url": "https://docs.example.com/books/guide",
    }


async def test_unknown_arguments_are_ignored_and_logged(
    make_server: MakeServer, fake_bookstack: FakeBookStack, json_logs: Any
) -> None:
    fake_bookstack.add("GET", "/api/books/7", {"id": 7, "name": "Guide", "slug": "guide"})
    server = make_server(tools=ALL)
    tools = await listed(server)
    assert tools["read_book"].input_schema.get("additionalProperties") is not False

    async with Client(server) as mcp:
        result = await mcp.call_tool(
            "read_book", {"book_id": 7, "verbose": "do-not-log-me", "trace": 1}
        )
    assert result.is_error is False
    assert result.structured_content["name"] == "Guide"

    records = json_logs()
    [ignored] = [r for r in records if r["msg"] == "ignored unknown tool arguments"]
    assert ignored["level"] == "DEBUG"
    assert ignored["tool"] == "read_book"
    assert ignored["ignored_arguments"] == ["trace", "verbose"]
    assert not any("do-not-log-me" in str(r) for r in records)


async def test_no_tool_argument_can_name_another_bookstack_or_token(
    make_server: MakeServer, fake_bookstack: FakeBookStack
) -> None:
    """The BookStack URL and token come from the server's settings only: no tool takes one,
    and arguments naming them are dropped like any other unknown argument."""
    every_tool = make_server(
        tools=discover_tools(),
        toolsets=",".join(toolset.value for toolset in Toolset),
        allow_delete=True,
        version="v26.12.0",
    )
    words = ("url", "host", "token", "secret", "password", "authorization")
    named = {
        (name, argument)
        for name, listed_tool in (await listed(every_tool)).items()
        for argument in listed_tool.input_schema.get("properties", {})
        if any(word in argument.lower() for word in words)
    }
    assert named == set()

    fake_bookstack.add("GET", "/api/books/7", {"id": 7, "name": "Guide", "slug": "guide"})
    async with Client(make_server(tools=ALL)) as mcp:
        result = await mcp.call_tool(
            "read_book",
            {
                "book_id": 7,
                "url": "https://evil.example",
                "base_url": "https://evil.example",
                "token_id": "evil-id",
                "token_secret": "evil-secret",
                "authorization": "Token evil-id:evil-secret",
            },
        )
    assert result.is_error is False
    [request] = fake_bookstack.requests
    assert str(request.url) == f"{BASE_URL}/api/books/7"
    assert request.headers["authorization"] == "Token id:secret"


async def test_invalid_arguments_are_still_rejected(make_server: MakeServer) -> None:
    async with Client(make_server(tools=ALL)) as mcp:
        with pytest.raises(ToolError):
            await mcp.call_tool("read_book", {"book_id": 0})


# -- errors ----------------------------------------------------------------------------


async def test_bookstack_validation_error_becomes_tool_error(
    make_server: MakeServer, fake_bookstack: FakeBookStack
) -> None:
    fake_bookstack.add(
        "PUT",
        "/api/books/7",
        {
            "error": {
                "code": 422,
                "message": "The given data was invalid.",
                "validation": {"name": ["The name may not be greater than 255 characters."]},
            }
        },
        status=422,
    )
    async with Client(make_server(tools=ALL)) as mcp:
        result = await mcp.call_tool(
            "rename_book", {"book_id": 7, "name": "x"}, raise_on_error=False
        )
    assert result.is_error
    text = result.content[0].text
    assert "HTTP 422" in text
    assert "The given data was invalid." in text
    assert "name: The name may not be greater than 255 characters." in text
    assert "Hint: Fix the fields listed" in text


async def test_bookstack_not_found_becomes_tool_error(make_server: MakeServer) -> None:
    async with Client(make_server(tools=ALL)) as mcp:
        result = await mcp.call_tool("read_book", {"book_id": 99}, raise_on_error=False)
    assert result.is_error
    text = result.content[0].text
    assert "HTTP 404" in text
    assert "Not found" in text
    assert "Hint: Check the id" in text


@pytest.mark.parametrize(
    ("kind", "expected"),
    [
        ("section", "No section matches 'Setup'. Available headings: 'Intro', 'Usage'"),
        ("chunk", "offset 900 is past the end"),
        ("tool", "told you so"),
    ],
)
async def test_expected_errors_reach_the_model(
    make_server: MakeServer, kind: str, expected: str
) -> None:
    async with Client(make_server(tools=ALL)) as mcp:
        result = await mcp.call_tool("fails", {"kind": kind}, raise_on_error=False)
    assert result.is_error
    assert expected in result.content[0].text


async def test_unexpected_errors_are_masked(make_server: MakeServer) -> None:
    async with Client(make_server(tools=ALL)) as mcp:
        result = await mcp.call_tool("fails", {"kind": "bug"}, raise_on_error=False)
    assert result.is_error
    assert "secret internals" not in result.content[0].text


# -- call logging ----------------------------------------------------------------------


async def test_one_log_line_per_call_with_request_id(
    make_server: MakeServer, fake_bookstack: FakeBookStack, json_logs: Any
) -> None:
    fake_bookstack.add("GET", "/api/books/7", {"id": 7, "name": "Guide", "slug": "guide"})
    async with Client(make_server(tools=ALL)) as mcp:
        await mcp.call_tool("read_book", {"book_id": 7})
        await mcp.call_tool("fails", {"kind": "section"}, raise_on_error=False)

    records = json_logs()
    calls = [r for r in records if r["msg"] == "tool call"]
    assert [(c["tool"], c["outcome"]) for c in calls] == [
        ("read_book", "ok"),
        ("fails", "SectionNotFound"),
    ]
    assert all(isinstance(c["duration_ms"], int) for c in calls)
    assert calls[0]["request_id"] != calls[1]["request_id"]
    assert set(calls[0]) == {
        "ts",
        "level",
        "logger",
        "msg",
        "tool",
        "request_id",
        "duration_ms",
        "outcome",
    }

    [request] = [r for r in records if r["msg"] == "bookstack request"]
    assert request["path"] == "/api/books/7"
    assert request["request_id"] == calls[0]["request_id"]


async def test_a_cancelled_call_is_logged_as_cancelled(json_logs: Any) -> None:
    started = asyncio.Event()

    async def hangs() -> str:
        started.set()
        await asyncio.Event().wait()
        return "never"

    call = asyncio.create_task(tool_call("hangs", hangs)())
    await started.wait()
    call.cancel()
    with pytest.raises(asyncio.CancelledError):
        await call
    [line] = [r for r in json_logs() if r["msg"] == "tool call"]
    assert line["tool"] == "hangs"
    assert line["outcome"] == "cancelled"


# -- a version read after startup ----------------------------------------------------------


@tool(Toolset.CORE, write=True, needs={"changelog"})
async def note_page(page_id: int, note: str) -> str:
    """Leave a revision note on a page."""
    return note


@tool(Toolset.CORE, needs={"changelog"}, instance_wide=True)
async def list_notes() -> list[str]:
    """List revision notes."""
    return []


@tool(Toolset.CORE)
async def bookstack_version(deps: Deps = CurrentDeps()) -> str:
    """The BookStack version the server works with."""
    return deps.system.version


class LateVersion:
    """Stands in for asking BookStack for its version after startup; answers once the test
    says so."""

    def __init__(self, version: str = "v26.09.2", base_url: str | None = None) -> None:
        self.version = version
        self.base_url = base_url
        self.answer = asyncio.Event()

    async def __call__(self) -> SystemInfo | None:
        await self.answer.wait()
        system = system_info(self.version)
        if self.base_url is not None:
            system = system.model_copy(update={"base_url": self.base_url})
        return system


class ToolListChanges:
    """Counts the `notifications/tools/list_changed` a client receives."""

    def __init__(self) -> None:
        self.count = 0
        self.seen = asyncio.Event()

    async def __call__(self, message: Any) -> None:
        if isinstance(message, ToolListChangedNotification):
            self.count += 1
            self.seen.set()


def started_without_version(
    client: BookStackClient, tools: list[Any], late: LateVersion, **overrides: Any
) -> Any:
    """The server as it runs when BookStack did not answer /api/system at startup."""
    settings = make_settings(**overrides)
    return build_server(settings, client, fallback_system(settings), tools=tools, late_system=late)


async def tool_names(mcp: Client[Any]) -> set[str]:
    return {t.name for t in await mcp.list_tools()}


async def until_version(mcp: Client[Any], version: str) -> None:
    while (await mcp.call_tool("bookstack_version", {})).data != version:
        await asyncio.sleep(0.01)


async def test_a_version_read_after_the_handshake_shows_the_tools_it_allows(
    bookstack_client: BookStackClient,
) -> None:
    late = LateVersion()
    changes = ToolListChanges()
    server = started_without_version(bookstack_client, ALL, late)
    # The handshake does not wait for the version: it comes only when the test says so.
    async with (
        asyncio.timeout(5),
        Client(server, mode="legacy", message_handler=changes) as mcp,
    ):
        assert "search_in_book" not in await tool_names(mcp)
        with pytest.raises(ToolError, match="search_in_book"):
            await mcp.call_tool("search_in_book", {"book_id": 1, "query": "x"})
        late.answer.set()
        await changes.seen.wait()
        assert "search_in_book" in await tool_names(mcp)
        result = await mcp.call_tool("search_in_book", {"book_id": 1, "query": "x"})
    assert result.structured_content == {"result": ["x"]}
    assert changes.count == 1


@pytest.mark.parametrize(
    ("settings", "shown", "hidden"),
    [
        ({"read_only": True}, {"search_in_book", "list_notes"}, {"note_page"}),
        ({"scope": "book:1=read"}, {"search_in_book"}, {"note_page", "list_notes"}),
    ],
    ids=["read-only", "scope"],
)
async def test_a_version_read_after_the_handshake_keeps_the_other_rules(
    bookstack_client: BookStackClient,
    settings: dict[str, Any],
    shown: set[str],
    hidden: set[str],
) -> None:
    late = LateVersion()
    changes = ToolListChanges()
    tools = [search_in_book, note_page, list_notes, bookstack_version]
    server = started_without_version(bookstack_client, tools, late, **settings)
    async with (
        asyncio.timeout(5),
        Client(server, mode="legacy", message_handler=changes) as mcp,
    ):
        assert not (shown | hidden) & await tool_names(mcp)
        late.answer.set()
        await changes.seen.wait()
        names = await tool_names(mcp)
    assert shown <= names
    assert not hidden & names


async def test_a_version_read_after_the_handshake_that_changes_no_tool_sends_nothing(
    bookstack_client: BookStackClient,
) -> None:
    late = LateVersion()
    changes = ToolListChanges()
    tools = [note_page, bookstack_version]
    server = started_without_version(bookstack_client, tools, late, read_only=True)
    async with (
        asyncio.timeout(5),
        Client(server, mode="legacy", message_handler=changes) as mcp,
    ):
        late.answer.set()
        await until_version(mcp, "v26.09.2")
        await asyncio.sleep(0.1)
    assert changes.count == 0


async def test_a_version_read_later_reaches_a_client_without_a_handshake(
    bookstack_client: BookStackClient,
) -> None:
    # A 2026-07-28 client makes no handshake and would get list_changed over
    # subscriptions/listen, which FastMCP does not serve: it sees the tools at its next listing.
    late = LateVersion()
    server = started_without_version(bookstack_client, [*ALL, bookstack_version], late)
    async with asyncio.timeout(5), Client(server) as mcp:
        assert "search_in_book" not in await tool_names(mcp)
        late.answer.set()
        await until_version(mcp, "v26.09.2")
        assert "search_in_book" in await tool_names(mcp)


async def test_a_version_that_cannot_be_read_later_changes_nothing(
    bookstack_client: BookStackClient,
) -> None:
    async def unread() -> SystemInfo | None:
        return None

    changes = ToolListChanges()
    settings = make_settings()
    server = build_server(
        settings,
        bookstack_client,
        fallback_system(settings),
        tools=[*ALL, bookstack_version],
        late_system=unread,
    )
    async with Client(server, mode="legacy", message_handler=changes) as mcp:
        await asyncio.sleep(0.1)
        assert (await mcp.call_tool("bookstack_version", {})).data == "v26.05.0"
        assert "search_in_book" not in await tool_names(mcp)
    assert changes.count == 0


class EndingVersion(LateVersion):
    """Answers, gives up (None) or fails once the test says so."""

    def __init__(self, ending: str) -> None:
        super().__init__()
        self.ending = ending

    async def __call__(self) -> SystemInfo | None:
        await self.answer.wait()
        if self.ending == "fails":
            raise RuntimeError("the probe broke")
        return None if self.ending == "gives up" else system_info(self.version)


def announcer_of(server: Any) -> ToolListAnnouncer | None:
    return next((m for m in server.middleware if isinstance(m, ToolListAnnouncer)), None)


async def until(condition: Any) -> None:
    while not condition():
        await asyncio.sleep(0.01)


async def test_a_server_not_waiting_for_its_version_keeps_no_clients(
    bookstack_client: BookStackClient,
) -> None:
    settings = make_settings()
    read_at_startup = build_server(
        settings, bookstack_client, system_info(), tools=ALL, late_system=LateVersion()
    )
    not_asking_again = build_server(
        settings, bookstack_client, fallback_system(settings), tools=ALL
    )
    assert announcer_of(read_at_startup) is None
    assert announcer_of(not_asking_again) is None


@pytest.mark.parametrize("ending", ["answers", "gives up", "fails"])
async def test_clients_are_kept_only_while_connected_and_the_version_is_awaited(
    bookstack_client: BookStackClient, ending: str
) -> None:
    late = EndingVersion(ending)
    server = started_without_version(bookstack_client, ALL, late)
    announcer = announcer_of(server)
    assert announcer is not None
    async with asyncio.timeout(5), Client(server, mode="legacy"):
        for _ in range(20):
            async with Client(server, mode="legacy") as passing:
                await passing.list_tools()
        await asyncio.sleep(0)
        gc.collect()
        assert announcer.listening
        assert announcer.clients == 1  # the one still connected
        late.answer.set()
        await until(lambda: not announcer.listening)
        assert announcer.clients == 0


class SwitchDuringHandshake(Middleware):
    """Lets the version arrive, and the switch finish, while the server is still taking the
    client's notifications/initialized: the SDK handles that notification alongside the
    client's first requests."""

    def __init__(self, late: LateVersion, announcer: ToolListAnnouncer) -> None:
        self.late = late
        self.announcer = announcer

    async def on_notification(
        self, context: MiddlewareContext[Any], call_next: CallNext[Any, Any]
    ) -> Any:
        if context.method == "notifications/initialized":
            self.late.answer.set()
            await until(lambda: not self.announcer.listening)
        return await call_next(context)


async def test_a_switch_during_the_handshake_still_reaches_the_client(
    bookstack_client: BookStackClient,
) -> None:
    late = LateVersion()
    changes = ToolListChanges()
    server = started_without_version(bookstack_client, ALL, late)
    announcer = announcer_of(server)
    assert announcer is not None
    server.middleware.insert(0, SwitchDuringHandshake(late, announcer))
    async with (
        asyncio.timeout(5),
        Client(server, mode="legacy", message_handler=changes) as mcp,
    ):
        await changes.seen.wait()
        assert "search_in_book" in await tool_names(mcp)


class RenamedConnection(Middleware):
    """Hands the middleware after it a session without `_connection`, as an SDK that renamed
    that attribute would."""

    async def on_initialize(
        self, context: MiddlewareContext[Any], call_next: CallNext[Any, Any]
    ) -> Any:
        stand_in = SimpleNamespace(session=SimpleNamespace())
        return await call_next(context.copy(fastmcp_context=stand_in))


async def test_a_session_without_its_connection_still_completes_the_handshake(
    bookstack_client: BookStackClient,
) -> None:
    late = LateVersion()
    server = started_without_version(bookstack_client, [*ALL, bookstack_version], late)
    announcer = announcer_of(server)
    assert announcer is not None
    server.middleware.insert(0, RenamedConnection())
    async with asyncio.timeout(5), Client(server, mode="legacy") as mcp:
        assert "search_in_book" not in await tool_names(mcp)
        assert announcer.clients == 0
        late.answer.set()
        await until_version(mcp, "v26.09.2")
        assert "search_in_book" in await tool_names(mcp)  # at its next listing


async def test_a_client_that_cannot_be_told_does_not_keep_the_others_from_it(
    bookstack_client: BookStackClient,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    send = Connection.send_tool_list_changed
    sends = 0

    async def first_fails(connection: Connection) -> None:
        nonlocal sends
        sends += 1
        if sends == 1:
            raise RuntimeError("the transport broke")
        await send(connection)

    monkeypatch.setattr(Connection, "send_tool_list_changed", first_fails)
    late = LateVersion()
    one, other = ToolListChanges(), ToolListChanges()
    server = started_without_version(bookstack_client, ALL, late)
    announcer = announcer_of(server)
    assert announcer is not None
    async with (
        asyncio.timeout(5),
        Client(server, mode="legacy", message_handler=one),
        Client(server, mode="legacy", message_handler=other),
    ):
        late.answer.set()
        await until(lambda: not announcer.listening)
        assert sends == 2
        await until(lambda: one.count + other.count == 1)
    assert not [r for r in caplog.records if r.levelname == "ERROR"]


async def test_the_version_probe_stops_with_the_server(bookstack_client: BookStackClient) -> None:
    stopped = asyncio.Event()

    async def never() -> SystemInfo | None:
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            stopped.set()
            raise
        return None

    settings = make_settings()
    server = build_server(
        settings, bookstack_client, fallback_system(settings), tools=ALL, late_system=never
    )
    announcer = announcer_of(server)
    assert announcer is not None
    async with asyncio.timeout(5):
        async with Client(server, mode="legacy") as mcp:
            await mcp.list_tools()
        await stopped.wait()
    assert not announcer.listening
    assert not [t for t in asyncio.all_tasks() if "_learn_version" in repr(t.get_coro())]


async def test_a_failing_version_probe_is_logged_with_its_traceback(
    bookstack_client: BookStackClient, caplog: pytest.LogCaptureFixture
) -> None:
    late = EndingVersion("fails")
    late.answer.set()
    server = started_without_version(bookstack_client, [*ALL, bookstack_version], late)
    async with asyncio.timeout(5), Client(server, mode="legacy") as mcp:
        await until(lambda: any(r.levelname == "ERROR" for r in caplog.records))
        version = (await mcp.call_tool("bookstack_version", {})).data
    [record] = [r for r in caplog.records if r.levelname == "ERROR"]
    assert record.getMessage() == "could not switch to the BookStack version read after startup"
    assert record.exc_info is not None
    assert isinstance(record.exc_info[1], RuntimeError)
    assert record.exc_info[2] is not None  # the traceback
    assert version == "v26.05.0"


# -- a call that spans the switch ----------------------------------------------------------

WIKI_URL = "https://wiki.example.com"
"""BookStack's own base URL (its APP_URL) in these tests, unlike BOOKSTACK_URL."""


@tool(Toolset.CORE)
async def version_around_a_request(deps: Deps = CurrentDeps()) -> list[str]:
    """The BookStack version before and after a request, and a link made after it."""
    before = deps.system.version
    await deps.client.get_json("/books/1")
    return [before, deps.system.version, deps.links.book("handbook")]


def switch_while_answering(
    server: Any, late: LateVersion, registry_check: RegistryCheck, answer: dict[str, Any]
) -> None:
    """Make the fake BookStack hold back its answer to every request until the server has
    switched to the version `late` reports, so a call that sends one spans the switch."""
    announcer = announcer_of(server)
    assert announcer is not None

    async def answer_after_the_switch(_request: httpx2.Request) -> httpx2.Response:
        late.answer.set()
        await until(lambda: not announcer.listening)
        return httpx2.Response(200, json=answer)

    registry_check.handler = answer_after_the_switch


async def test_a_call_that_spans_the_switch_keeps_the_version_it_started_with(
    bookstack_client: BookStackClient, registry_check: RegistryCheck
) -> None:
    late = LateVersion(base_url=WIKI_URL)
    server = started_without_version(bookstack_client, [version_around_a_request], late)
    switch_while_answering(server, late, registry_check, {"id": 1, "name": "Handbook"})
    async with asyncio.timeout(5), Client(server) as mcp:
        during = (await mcp.call_tool("version_around_a_request", {})).data
        after = (await mcp.call_tool("version_around_a_request", {})).data
    assert during == ["v26.05.0", "v26.05.0", "https://docs.example.com/books/handbook"]
    assert after == ["v26.09.2", "v26.09.2", f"{WIKI_URL}/books/handbook"]


async def test_create_page_across_the_switch_links_as_it_decided_the_changelog(
    bookstack_client: BookStackClient, registry_check: RegistryCheck
) -> None:
    # The changelog is left out on the assumed 26.05; the switch to 26.09 on BookStack's own
    # base URL lands while BookStack creates the page. The link stays on the assumed one too.
    late = LateVersion(base_url=WIKI_URL)
    server = started_without_version(bookstack_client, [create_page], late)
    page = {
        "id": 7,
        "name": "Runbook",
        "book_id": 2,
        "chapter_id": 0,
        "editor": "markdown",
        "markdown": "# Hi",
        "raw_html": "<h1>Hi</h1>",
        "updated_at": "2026-10-30T10:00:00.000000Z",
    }
    switch_while_answering(server, late, registry_check, page)
    args = {"name": "Runbook", "book_id": 2, "markdown": "# Hi", "changelog": "First draft"}
    async with asyncio.timeout(5), Client(server) as mcp:
        during = (await mcp.call_tool("create_page", args)).structured_content
        after = (await mcp.call_tool("create_page", args)).structured_content
    assert during is not None and after is not None
    assert during["url"] == "https://docs.example.com/link/7"
    assert any("changelog was not saved" in note for note in during["notes"])
    assert after["url"] == f"{WIKI_URL}/link/7"
    assert not any("changelog" in note for note in after["notes"])


async def test_an_answer_after_startup_without_a_version_moves_only_the_links(
    bookstack_client: BookStackClient,
    fake_bookstack: FakeBookStack,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # `late_system` gives the assumed version on BookStack's own base URL for an answer that is
    # not a version number, as startup does: links move, the tools stay as they were.
    caplog.set_level(logging.INFO)
    settings = make_settings()
    answered = fallback_system(settings).model_copy(update={"base_url": WIKI_URL})

    async def late() -> SystemInfo | None:
        return answered

    changes = ToolListChanges()
    server = build_server(
        settings,
        bookstack_client,
        fallback_system(settings),
        tools=[*ALL, version_around_a_request],
        late_system=late,
    )
    announcer = announcer_of(server)
    assert announcer is not None
    fake_bookstack.add("GET", "/api/books/1", {"id": 1, "name": "Handbook"})
    async with asyncio.timeout(5), Client(server, mode="legacy", message_handler=changes) as mcp:
        await until(lambda: not announcer.listening)
        result = (await mcp.call_tool("version_around_a_request", {})).data
        assert "search_in_book" not in await tool_names(mcp)
    assert result == ["v26.05.0", "v26.05.0", f"{WIKI_URL}/books/handbook"]
    assert changes.count == 0
    assert any("keeping the assumed version" in r.getMessage() for r in caplog.records)


async def test_a_grant_with_delete_but_no_create_or_update_lists_only_the_delete_tools(
    make_server: MakeServer,
) -> None:
    tools = await listed(make_server(tools=ALL, grant="book:5=rd"))
    assert "delete_book" in tools
    assert "rename_book" not in tools
    assert "read_book" in tools
    tools = await listed(make_server(tools=ALL, grant="book:5=r"))
    assert "delete_book" not in tools
    assert "rename_book" not in tools


@pytest.mark.parametrize(
    "settings",
    [
        {"grant": "book:1=r"},
        {"grant": "book:1=rcu,shelf:2=rd"},
        {"scope": "book:1=write"},
        {"grant": "book:1=rcud", "read_only": True},
        {},
        {"allow_delete": True},
    ],
)
async def test_scope_hidden_matches_build_server_for_the_env_grant(
    make_server: MakeServer, bookstack_client: BookStackClient, settings: dict[str, Any]
) -> None:
    # One rule set: the names build_server hides for its scope are scope_hidden's, apart from
    # those the toolsets, read-only mode and the version hide.
    specs = discover_tools()
    every = ",".join(t.value for t in Toolset)
    server = make_server(tools=specs, toolsets=every, version="v26.12.0", **settings)
    scope = Scope.from_settings(make_settings(toolsets=every, **settings), bookstack_client)
    others = {s.name for s in specs if settings.get("read_only") and s.write}
    expected = {s.name for s in specs} - scope_hidden(specs, scope) - others
    assert set(await listed(server)) == expected
