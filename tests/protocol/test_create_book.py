"""create_book through the MCP protocol: arguments, request body, notes, visibility, the scope
and error mapping. What BookStack does with it is proven in tests/integration/test_structure.py."""

from __future__ import annotations

import json
from typing import Any

import httpx2
import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError

from bookstack_mcp.client import BookStackClient
from bookstack_mcp.config import GrantEntry
from bookstack_mcp.scope import Scope
from bookstack_mcp.tools import Deps
from bookstack_mcp.tools.create_book import create_book

from .conftest import BASE_URL, FakeBookStack, MakeServer, make_settings, system_info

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
        "shelf_id": None,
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


def _grant(kind: str, item_id: int, rights: str) -> GrantEntry:
    return GrantEntry.model_validate({"kind": kind, "id": item_id, "rights": set(rights)})


def _shelf_with(books: list[int]) -> dict[str, Any]:
    return {
        "id": 3,
        "name": "Teams",
        "slug": "teams",
        "books": [{"id": b, "name": f"Book {b}", "slug": f"b{b}"} for b in books],
    }


def _live_shelf(fake: FakeBookStack, books: list[int]) -> None:
    """Shelf 3 whose book list a `PUT /api/shelves/3` replaces, as BookStack does."""
    state = {"books": books}

    def put(request: Any) -> dict[str, Any]:
        state["books"] = json.loads(request.content)["books"]
        return _shelf_with(state["books"])

    fake.add("GET", "/api/shelves/3", lambda _r: _shelf_with(state["books"]))
    fake.add("PUT", "/api/shelves/3", put)


def _puts(fake: FakeBookStack) -> list[Any]:
    return [r for r in fake.requests if r.method == "PUT"]


async def test_create_book_listed_under_a_grant(
    make_server: MakeServer, bookstack_client: BookStackClient
) -> None:
    scope = Scope([_grant("shelf", 3, "rc")], bookstack_client)
    assert await _names(make_server(tools=[create_book], toolsets=STRUCTURE, scope=scope)) == {
        "create_book"
    }
    only_read = Scope([_grant("shelf", 3, "r")], bookstack_client)
    assert (
        await _names(make_server(tools=[create_book], toolsets=STRUCTURE, scope=only_read)) == set()
    )


async def test_create_book_listed_under_a_grant_entry_with_c(make_server: MakeServer) -> None:
    server = make_server(tools=[create_book], toolsets=STRUCTURE, grant="shelf:3=rc")
    assert await _names(server) == {"create_book"}


async def test_create_book_hidden_under_the_scope_shorthand(make_server: MakeServer) -> None:
    # BOOKSTACK_MCP_SCOPE never allowed creating books; its write and delete modes hold c on
    # a shelf only so that books on the shelf can have pages created.
    for mode in ("write", "delete"):
        server = make_server(tools=[create_book], toolsets=STRUCTURE, scope=f"shelf:3={mode}")
        assert await _names(server) == set(), mode


async def test_create_book_refuses_under_the_scope_shorthand(
    fake_bookstack: FakeBookStack, bookstack_client: BookStackClient
) -> None:
    # Defence in depth: the tool is hidden under the shorthand, and refuses if called anyway.
    settings = make_settings(scope="shelf:3=write")
    deps = Deps(
        settings=settings,
        client=bookstack_client,
        system=system_info(),
        scope=Scope.from_settings(settings, bookstack_client),
    )
    with pytest.raises(ToolError) as refused:
        await create_book.fn(name="Handbook", shelf_id=3, deps=deps)
    assert "BOOKSTACK_MCP_GRANT" in str(refused.value)
    assert "Nothing was written" in str(refused.value)
    assert fake_bookstack.requests == []


async def test_create_book_needs_a_shelf_under_a_grant(
    make_server: MakeServer, fake_bookstack: FakeBookStack, bookstack_client: BookStackClient
) -> None:
    scope = Scope([_grant("shelf", 3, "rc")], bookstack_client)
    server = make_server(tools=[create_book], toolsets=STRUCTURE, scope=scope)
    result = await _call(server, "create_book", {"name": "Handbook"})
    assert result.is_error
    assert "shelf_id" in result.content[0].text
    assert fake_bookstack.requests == []


async def test_create_book_on_a_granted_shelf(
    make_server: MakeServer, fake_bookstack: FakeBookStack, bookstack_client: BookStackClient
) -> None:
    fake_bookstack.add("POST", "/api/books", _book())
    _live_shelf(fake_bookstack, [1, 2])
    scope = Scope([_grant("shelf", 3, "rc")], bookstack_client)
    server = make_server(tools=[create_book], toolsets=STRUCTURE, scope=scope)
    result = await _call(server, "create_book", {"name": "Handbook", "shelf_id": 3})
    assert not result.is_error
    assert result.structured_content["shelf_id"] == 3
    assert result.structured_content["notes"] == []
    [put] = _puts(fake_bookstack)
    assert json.loads(put.content)["books"] == [1, 2, 4]


async def test_create_book_refused_on_a_read_only_shelf(
    make_server: MakeServer, fake_bookstack: FakeBookStack, bookstack_client: BookStackClient
) -> None:
    scope = Scope([_grant("shelf", 3, "r"), _grant("shelf", 5, "rc")], bookstack_client)
    server = make_server(tools=[create_book], toolsets=STRUCTURE, scope=scope)
    result = await _call(server, "create_book", {"name": "H", "shelf_id": 3})
    assert result.is_error
    assert "shelf:3" in result.content[0].text
    assert not [r for r in fake_bookstack.requests if r.method in {"POST", "PUT"}]


async def test_create_book_on_a_shelf_outside_the_grant_looks_missing(
    make_server: MakeServer, fake_bookstack: FakeBookStack, bookstack_client: BookStackClient
) -> None:
    scope = Scope([_grant("shelf", 3, "rc")], bookstack_client)
    server = make_server(tools=[create_book], toolsets=STRUCTURE, scope=scope)
    result = await _call(server, "create_book", {"name": "H", "shelf_id": 8})
    assert result.is_error
    assert "Shelf not found." in result.content[0].text
    assert fake_bookstack.requests == []


async def test_create_book_keeps_the_book_when_the_shelf_update_fails(
    make_server: MakeServer, fake_bookstack: FakeBookStack, bookstack_client: BookStackClient
) -> None:
    denied = {"error": {"code": 403, "message": "You do not have permission."}}
    fake_bookstack.add("POST", "/api/books", _book())
    fake_bookstack.add("GET", "/api/shelves/3", _shelf_with([1]))
    fake_bookstack.add("PUT", "/api/shelves/3", denied, status=403)
    scope = Scope([_grant("shelf", 3, "rc")], bookstack_client)
    server = make_server(tools=[create_book], toolsets=STRUCTURE, scope=scope)
    result = await _call(server, "create_book", {"name": "Handbook", "shelf_id": 3})
    assert not result.is_error
    assert result.structured_content["book_id"] == 4
    assert result.structured_content["shelf_id"] is None
    [note] = result.structured_content["notes"]
    assert "may not be on shelf 3" in note and "You do not have permission." in note
    assert "Book 4" in note
    assert "update_item" not in note and "duplicate" in note
    assert not [r for r in fake_bookstack.requests if r.method == "DELETE"]


async def test_create_book_on_a_shelf_without_a_grant(
    make_server: MakeServer, fake_bookstack: FakeBookStack
) -> None:
    fake_bookstack.add("POST", "/api/books", _book())
    _live_shelf(fake_bookstack, [1])
    result = await _call(
        make_server(tools=[create_book], toolsets=STRUCTURE),
        "create_book",
        {"name": "Handbook", "shelf_id": 3},
    )
    assert result.structured_content["shelf_id"] == 3
    [put] = _puts(fake_bookstack)
    assert json.loads(put.content)["books"] == [1, 4]


async def test_create_book_without_a_shelf_is_unchanged(
    make_server: MakeServer, fake_bookstack: FakeBookStack
) -> None:
    fake_bookstack.add("POST", "/api/books", _book())
    result = await _call(
        make_server(tools=[create_book], toolsets=STRUCTURE), "create_book", {"name": "H"}
    )
    assert result.structured_content["shelf_id"] is None
    assert _puts(fake_bookstack) == []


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


async def test_create_book_scope_covers_the_new_book(
    make_server: MakeServer, fake_bookstack: FakeBookStack, bookstack_client: BookStackClient
) -> None:
    fake_bookstack.add("POST", "/api/books", _book())
    _live_shelf(fake_bookstack, [1])
    scope = Scope([_grant("shelf", 3, "rcud")], bookstack_client)
    server = make_server(tools=[create_book], toolsets=STRUCTURE, scope=scope)
    result = await _call(server, "create_book", {"name": "Handbook", "shelf_id": 3})
    assert result.structured_content["shelf_id"] == 3
    await scope.require(4, need="r")
    await scope.require(4, need="c")


async def test_create_book_note_when_the_read_back_fails(
    make_server: MakeServer, fake_bookstack: FakeBookStack, bookstack_client: BookStackClient
) -> None:
    reads = 0

    def shelf(_request: Any) -> Any:
        nonlocal reads
        reads += 1
        if reads > 1:
            raise httpx2.ConnectError("down")
        return _shelf_with([1])

    fake_bookstack.add("POST", "/api/books", _book())
    fake_bookstack.add("GET", "/api/shelves/3", shelf)
    fake_bookstack.add("PUT", "/api/shelves/3", _shelf_with([1, 4]))
    scope = Scope([_grant("shelf", 3, "rc")], bookstack_client)
    server = make_server(tools=[create_book], toolsets=STRUCTURE, scope=scope)
    result = await _call(server, "create_book", {"name": "Handbook", "shelf_id": 3})
    assert not result.is_error
    assert result.structured_content["shelf_id"] is None
    [note] = result.structured_content["notes"]
    assert "state is unknown" in note and "Book 4" in note


async def test_create_book_note_when_the_read_back_lacks_the_book(
    make_server: MakeServer, fake_bookstack: FakeBookStack
) -> None:
    fake_bookstack.add("POST", "/api/books", _book())
    fake_bookstack.add("GET", "/api/shelves/3", _shelf_with([1]))
    fake_bookstack.add("PUT", "/api/shelves/3", _shelf_with([1]))
    result = await _call(
        make_server(tools=[create_book], toolsets=STRUCTURE),
        "create_book",
        {"name": "Handbook", "shelf_id": 3},
    )
    assert result.structured_content["shelf_id"] is None
    [note] = result.structured_content["notes"]
    assert "may not be on shelf 3" in note and "update_item" in note


async def test_create_book_template_the_grant_hides_looks_missing(
    make_server: MakeServer, fake_bookstack: FakeBookStack
) -> None:
    fake_bookstack.add("GET", "/api/pages/90", {"id": 90, "name": "Secret", "book_id": 9})
    fake_bookstack.add("GET", "/api/pages/42", {"id": 42, "name": "Secret", "book_id": 1})
    fake_bookstack.add(
        "GET", "/api/pages/99", {"error": {"code": 404, "message": "Page not found."}}, status=404
    )
    _live_shelf(fake_bookstack, [1])
    server = make_server(
        tools=[create_book], toolsets=STRUCTURE, grant="shelf:3=rc,book:1=r,page:42="
    )
    args = {"name": "Handbook", "shelf_id": 3}
    missing = await _call(server, "create_book", {**args, "default_template_id": 99})
    assert missing.content[0].text.startswith("BookStack error (HTTP 404): Page not found.")
    for template in (90, 42):
        hidden = await _call(server, "create_book", {**args, "default_template_id": template})
        assert hidden.is_error
        assert hidden.content[0].text == missing.content[0].text
    assert not [r for r in fake_bookstack.requests if r.method in {"POST", "PUT"}]
