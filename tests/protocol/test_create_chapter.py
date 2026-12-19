"""create_chapter through the MCP protocol: arguments, request body, notes, visibility, the
scope and error mapping. What BookStack does with it is proven in
tests/integration/test_structure.py."""

from __future__ import annotations

import json
from typing import Any

from fastmcp import Client

from bookstack_mcp.tools.create_chapter import create_chapter

from .conftest import BASE_URL, FakeBookStack, MakeServer

STRUCTURE = "structure"
MISSING_PAGE = {"error": {"code": 404, "message": "Page not found."}}


def _chapter(**overrides: Any) -> dict[str, Any]:
    chapter: dict[str, Any] = {
        "id": 8,
        "book_id": 2,
        "book_slug": "ops",
        "name": "Setup",
        "slug": "setup",
        "default_template_id": None,
        "tags": [],
    }
    chapter.update(overrides)
    return chapter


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
    async with Client(make_server(tools=[create_chapter], toolsets=STRUCTURE)) as mcp:
        [tool] = await mcp.list_tools()
    assert tool.annotations is not None
    assert tool.annotations.read_only_hint is False
    assert tool.annotations.destructive_hint is False
    assert tool.annotations.idempotent_hint is False


async def test_hidden_unless_structure_is_enabled(make_server: MakeServer) -> None:
    tools = [create_chapter]
    assert await _names(make_server(tools=tools)) == set()
    assert await _names(make_server(tools=tools, toolsets=STRUCTURE)) == {"create_chapter"}
    assert await _names(make_server(tools=tools, toolsets=STRUCTURE, read_only=True)) == set()
    assert await _names(make_server(tools=tools, toolsets=STRUCTURE, scope="book:1=read")) == set()


# -- create_chapter --------------------------------------------------------------------


async def test_create_chapter(make_server: MakeServer, fake_bookstack: FakeBookStack) -> None:
    fake_bookstack.add("POST", "/api/chapters", _chapter(default_template_id=12))
    result = await _call(
        make_server(tools=[create_chapter], toolsets=STRUCTURE),
        "create_chapter",
        {
            "book_id": 2,
            "name": "Setup",
            "description": "First steps.",
            "tags": [{"name": "level", "value": "1"}],
            "priority": 0,
            "default_template_id": 12,
        },
    )
    assert not result.is_error, result.content
    assert _posted(fake_bookstack) == {
        "book_id": 2,
        "name": "Setup",
        "description": "First steps.",
        "tags": [{"name": "level", "value": "1"}],
        "priority": 0,
        "default_template_id": 12,
    }
    assert result.structured_content == {
        "chapter_id": 8,
        "name": "Setup",
        "url": f"{BASE_URL}/books/ops/chapter/setup",
        "book_id": 2,
        "notes": [],
    }


async def test_name_is_limited_to_what_bookstack_keeps(
    make_server: MakeServer, fake_bookstack: FakeBookStack
) -> None:
    # BookStack keeps 191 characters of a trimmed name and cuts the rest without an error
    # (tests/integration/test_structure.py proves it).
    server = make_server(tools=[create_chapter], toolsets=STRUCTURE)
    for name in ("n" * 192, "\u200b" + "n" * 192 + " "):
        result = await _call(server, "create_chapter", {"book_id": 2, "name": name})
        assert result.is_error
        assert "191" in result.content[0].text
    assert fake_bookstack.requests == []

    fake_bookstack.add("POST", "/api/chapters", _chapter())
    result = await _call(server, "create_chapter", {"book_id": 2, "name": "n" * 191})
    assert not result.is_error, result.content
    assert _posted(fake_bookstack)["name"] == "n" * 191


async def test_chapter_template_not_kept_is_noted(
    make_server: MakeServer, fake_bookstack: FakeBookStack
) -> None:
    fake_bookstack.add("POST", "/api/chapters", _chapter())
    result = await _call(
        make_server(tools=[create_chapter], toolsets=STRUCTURE),
        "create_chapter",
        {"book_id": 2, "name": "Setup", "default_template_id": 12},
    )
    [note] = result.structured_content["notes"]
    assert "so the chapter has no default template" in note


async def test_create_chapter_needs_write_on_the_book(
    make_server: MakeServer, fake_bookstack: FakeBookStack
) -> None:
    server = make_server(
        tools=[create_chapter], toolsets=STRUCTURE, scope="book:1=read,book:2=write"
    )
    read_only = await _call(server, "create_chapter", {"book_id": 1, "name": "x"})
    outside = await _call(server, "create_chapter", {"book_id": 9, "name": "x"})
    assert read_only.content[0].text.startswith("Book 1 does not allow create on this server")
    assert outside.content[0].text.startswith("Book 9 is not in this server's grant")
    assert fake_bookstack.requests == []


async def test_create_chapter_template_outside_the_scope_looks_missing(
    make_server: MakeServer, fake_bookstack: FakeBookStack
) -> None:
    fake_bookstack.add("GET", "/api/pages/90", {"id": 90, "name": "Secret", "book_id": 9})
    fake_bookstack.add("GET", "/api/pages/99", MISSING_PAGE, status=404)
    server = make_server(tools=[create_chapter], toolsets=STRUCTURE, scope="book:2=write")
    args = {"book_id": 2, "name": "x"}
    outside = await _call(server, "create_chapter", {**args, "default_template_id": 90})
    missing = await _call(server, "create_chapter", {**args, "default_template_id": 99})
    assert outside.is_error
    assert outside.content[0].text == missing.content[0].text
    assert outside.content[0].text.startswith("BookStack error (HTTP 404): Page not found.")
    assert "Secret" not in outside.content[0].text
    assert [r.method for r in fake_bookstack.requests] == ["GET", "GET"]


async def test_create_chapter_in_a_write_book(
    make_server: MakeServer, fake_bookstack: FakeBookStack
) -> None:
    fake_bookstack.add("GET", "/api/pages/12", {"id": 12, "name": "Template", "book_id": 1})
    fake_bookstack.add("POST", "/api/chapters", _chapter(default_template_id=12))
    server = make_server(
        tools=[create_chapter], toolsets=STRUCTURE, scope="book:1=read,book:2=write"
    )
    result = await _call(
        server, "create_chapter", {"book_id": 2, "name": "Setup", "default_template_id": 12}
    )
    assert not result.is_error, result.content
    assert result.structured_content["chapter_id"] == 8
