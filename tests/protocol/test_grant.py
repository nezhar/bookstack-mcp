"""Chapter and page grant entries through MCP: single items. BookStack is faked here."""

from __future__ import annotations

import httpx2
import pytest
from fastmcp import Client

from bookstack_mcp.client import BookStackClient
from bookstack_mcp.config import GrantEntry
from bookstack_mcp.scope import Scope
from bookstack_mcp.tools.edit_page import edit_page
from bookstack_mcp.tools.read_page import read_page

from .conftest import FakeBookStack, MakeServer, library, page  # noqa: F401

EDIT = [{"old_string": "content", "new_string": "text"}]


def grant(kind: str, item_id: int, rights: str) -> GrantEntry:
    return GrantEntry.model_validate({"kind": kind, "id": item_id, "rights": set(rights)})


@pytest.fixture
def grant_library(library: FakeBookStack) -> FakeBookStack:  # noqa: F811
    """`library`, plus page 42 in book 12 and page 43 in book 12, chapter 7."""
    library.add("GET", "/api/pages/42", page(42, 12))
    library.add("GET", "/api/pages/43", page(43, 12, chapter_id=7))
    return library


def grant_scope(client: BookStackClient, entries: list[GrantEntry]) -> Scope:
    return Scope(entries, client)


def writes(fake: FakeBookStack) -> list[httpx2.Request]:
    return [r for r in fake.requests if r.method in {"PUT", "POST", "DELETE"}]


async def test_read_page_carved_out_looks_missing(
    make_server: MakeServer, grant_library: FakeBookStack, bookstack_client: BookStackClient
) -> None:
    scope = grant_scope(bookstack_client, [grant("book", 12, "rcu"), grant("page", 42, "")])
    async with Client(make_server(tools=[read_page], scope=scope)) as mcp:
        result = await mcp.call_tool("read_page", {"page_id": 42}, raise_on_error=False)
        other = await mcp.call_tool("read_page", {"page_id": 43}, raise_on_error=False)
    assert result.is_error
    assert "Page not found." in result.content[0].text  # type: ignore[union-attr]
    assert not other.is_error


async def test_edit_page_refused_on_a_read_only_page(
    make_server: MakeServer, grant_library: FakeBookStack, bookstack_client: BookStackClient
) -> None:
    scope = grant_scope(bookstack_client, [grant("book", 12, "rcu"), grant("page", 42, "r")])
    async with Client(make_server(tools=[edit_page], scope=scope)) as mcp:
        result = await mcp.call_tool(
            "edit_page", {"page_id": 42, "edits": EDIT}, raise_on_error=False
        )
    assert result.is_error
    assert "Page 42 does not allow update" in result.content[0].text  # type: ignore[union-attr]
    assert not writes(grant_library)


async def test_edit_page_allowed_by_a_chapter_entry(
    make_server: MakeServer, grant_library: FakeBookStack, bookstack_client: BookStackClient
) -> None:
    grant_library.add("PUT", "/api/pages/43", page(43, 12, chapter_id=7))
    scope = grant_scope(bookstack_client, [grant("book", 12, "r"), grant("chapter", 7, "ru")])
    async with Client(make_server(tools=[edit_page], scope=scope)) as mcp:
        result = await mcp.call_tool(
            "edit_page", {"page_id": 43, "edits": EDIT}, raise_on_error=False
        )
        refused = await mcp.call_tool(
            "edit_page", {"page_id": 42, "edits": EDIT}, raise_on_error=False
        )
    assert "does not allow" not in str(result.content[0].text)  # type: ignore[union-attr]
    assert [r.url.path for r in writes(grant_library)] == ["/api/pages/43"]
    assert refused.is_error
    assert "Book 12 does not allow update" in refused.content[0].text  # type: ignore[union-attr]
