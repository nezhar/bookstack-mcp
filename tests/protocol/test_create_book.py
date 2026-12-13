"""create_book through the MCP protocol: arguments, request body, notes, visibility, the scope
and error mapping. What BookStack does with it is proven in tests/integration/test_structure.py."""

from __future__ import annotations

import json
from typing import Any

from fastmcp import Client

from bookstack_mcp.tools.create_book import create_book

from .conftest import BASE_URL, FakeBookStack, MakeServer

STRUCTURE = "structure"


def _book(**overrides: Any) -> dict[str, Any]:
    book: dict[str, Any] = {
        "id": 4,
        "name": "Handbook",
        "slug": "handbook",
        "description": "",
        "default_template_id": None,
        "tags": [],
    }
    book.update(overrides)
    return book


def _posted(fake: FakeBookStack) -> dict[str, Any]:
    [request] = [r for r in fake.requests if r.method == "POST"]
    body: dict[str, Any] = json.loads(request.content)
    return body


async def _call(server: Any, tool: str, args: dict[str, Any]) -> Any:
    async with Client(server) as mcp:
        return await mcp.call_tool(tool, args, raise_on_error=False)


async def _names(server: Any) -> set[str]:
    async with Client(server) as mcp:
        return {t.name for t in await mcp.list_tools()}


# -- visibility ------------------------------------------------------------------------


async def test_annotations(make_server: MakeServer) -> None:
    async with Client(make_server(tools=[create_book], toolsets=STRUCTURE)) as mcp:
        [tool] = await mcp.list_tools()
    assert tool.annotations is not None
    assert tool.annotations.read_only_hint is False
    assert tool.annotations.destructive_hint is False
    assert tool.annotations.idempotent_hint is False


async def test_hidden_unless_structure_is_enabled(make_server: MakeServer) -> None:
    tools = [create_book]
    assert await _names(make_server(tools=tools)) == set()
    assert await _names(make_server(tools=tools, toolsets="core,structure")) == {"create_book"}
    assert await _names(make_server(tools=tools, toolsets=STRUCTURE, read_only=True)) == set()
    assert await _names(make_server(tools=tools, toolsets=STRUCTURE, scope="book:1=read")) == set()


# -- create_book -----------------------------------------------------------------------


async def test_create_book(make_server: MakeServer, fake_bookstack: FakeBookStack) -> None:
    fake_bookstack.add("POST", "/api/books", _book(default_template_id=12))
    result = await _call(
        make_server(tools=[create_book], toolsets=STRUCTURE),
        "create_book",
        {
            "name": "Handbook",
            "description": "How we work.",
            "tags": [{"name": "team", "value": "ops"}, {"name": "draft"}],
            "default_template_id": 12,
        },
    )
    assert not result.is_error, result.content
    assert _posted(fake_bookstack) == {
        "name": "Handbook",
        "description": "How we work.",
        "tags": [{"name": "team", "value": "ops"}, {"name": "draft", "value": ""}],
        "default_template_id": 12,
    }
    assert result.structured_content == {
        "book_id": 4,
        "name": "Handbook",
        "url": f"{BASE_URL}/books/handbook",
        "notes": [],
    }


async def test_create_book_sends_only_the_name(
    make_server: MakeServer, fake_bookstack: FakeBookStack
) -> None:
    fake_bookstack.add("POST", "/api/books", _book())
    await _call(make_server(tools=[create_book], toolsets=STRUCTURE), "create_book", {"name": "H"})
    assert _posted(fake_bookstack) == {"name": "H"}


async def test_name_is_limited_to_what_bookstack_keeps(
    make_server: MakeServer, fake_bookstack: FakeBookStack
) -> None:
    # BookStack keeps 191 characters of a trimmed name and cuts the rest without an error
    # (tests/integration/test_structure.py proves it).
    server = make_server(tools=[create_book], toolsets=STRUCTURE)
    for name in ("n" * 192, "\u200b" + "n" * 192 + " "):
        result = await _call(server, "create_book", {"name": name})
        assert result.is_error
        assert "191" in result.content[0].text
    assert fake_bookstack.requests == []

    fake_bookstack.add("POST", "/api/books", _book())
    result = await _call(server, "create_book", {"name": " " + "n" * 191 + "\u3000"})
    assert not result.is_error, result.content
    assert _posted(fake_bookstack)["name"] == " " + "n" * 191 + "\u3000"


async def test_template_not_kept_is_noted(
    make_server: MakeServer, fake_bookstack: FakeBookStack
) -> None:
    fake_bookstack.add("POST", "/api/books", _book())
    result = await _call(
        make_server(tools=[create_book], toolsets=STRUCTURE),
        "create_book",
        {"name": "Handbook", "default_template_id": 12},
    )
    [note] = result.structured_content["notes"]
    assert note.startswith("Page 12 is not a template page the API user can see")


async def test_create_book_hidden_while_a_scope_is_set(
    make_server: MakeServer, fake_bookstack: FakeBookStack
) -> None:
    for scope in ("book:1=write", "shelf:7=write"):
        server = make_server(tools=[create_book], toolsets=STRUCTURE, scope=scope)
        assert await _names(server) == set()
        assert (await _call(server, "create_book", {"name": "Handbook"})).is_error
    assert fake_bookstack.requests == []


async def test_create_book_refuses_a_scope_even_when_listed(
    make_server: MakeServer, fake_bookstack: FakeBookStack
) -> None:
    server = make_server(tools=[create_book], toolsets=STRUCTURE, scope="book:1=write")
    server.enable(names={"create_book"})  # as if the hiding failed
    result = await _call(server, "create_book", {"name": "Handbook"})
    assert result.is_error
    assert result.content[0].text.startswith(
        "create_book is not available while BOOKSTACK_MCP_SCOPE is set"
    )
    assert "Nothing was written" in result.content[0].text
    assert fake_bookstack.requests == []


async def test_create_book_permission_error(
    make_server: MakeServer, fake_bookstack: FakeBookStack
) -> None:
    denied = {"error": {"code": 403, "message": "You do not have permission."}}
    fake_bookstack.add("POST", "/api/books", denied, status=403)
    result = await _call(
        make_server(tools=[create_book], toolsets=STRUCTURE), "create_book", {"name": "H"}
    )
    assert result.is_error
    assert result.content[0].text.startswith(
        "BookStack error (HTTP 403): You do not have permission."
    )
