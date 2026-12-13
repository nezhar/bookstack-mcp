"""The `search` tool through MCP: schema, request mapping, result shaping and errors."""

from __future__ import annotations

from typing import Any

import pytest
from fastmcp import Client

from bookstack_mcp.__main__ import fallback_system
from bookstack_mcp.client import BookStackClient
from bookstack_mcp.server import build_server
from bookstack_mcp.tools.search import preview_text, search

from .conftest import FakeBookStack, MakeServer, make_settings

PAGE_HIT: dict[str, Any] = {
    "id": 7,
    "name": "Release checklist",
    "slug": "release-checklist",
    "type": "page",
    "url": "https://docs.example.com/books/ops/page/release-checklist",
    "book": {"id": 2, "name": "Ops", "slug": "ops"},
    "chapter": {"id": 4, "name": "Releases", "slug": "releases"},
    "tags": [{"name": "status", "value": "draft", "order": 0}],
    "preview_html": {
        "name": "Release <strong>checklist</strong>",
        "content": "Run the <u>checklist</u> &amp; tag\n  the   release",
    },
}
BOOK_HIT: dict[str, Any] = {
    "id": 2,
    "name": "Ops",
    "type": "book",
    "url": "https://docs.example.com/books/ops",
    "tags": [],
    "preview_html": {"name": "Ops", "content": ""},
}


async def test_search_is_read_only_core(make_server: MakeServer) -> None:
    async with Client(make_server(tools=[search], read_only=True)) as mcp:
        [listed] = await mcp.list_tools()
    assert listed.name == "search"
    assert listed.annotations is not None
    assert listed.annotations.read_only_hint is True
    assert "{type:page|chapter}" in (listed.description or "")
    assert "deps" not in listed.input_schema["properties"]


async def test_description_names_bookstack_query_limits(make_server: MakeServer) -> None:
    async with Client(make_server(tools=[search])) as mcp:
        [listed] = await mcp.list_tools()
    description = " ".join((listed.description or "").split())
    # A word with one of BookStack's index delimiters in it becomes a required exact match
    # (SearchOptions::parseStandardTermString), and SearchOptions::limitOptions keeps the
    # first 10 words, 4 exact matches, 8 tags and 10 filters for a logged-in user.
    assert "don't" in description
    assert ", ! ? : ; ( ) < > ` ' « »" in description
    assert "at most 10 words, 4 phrases, 8 tags and 10 filters" in description


async def test_description_does_not_promise_spaced_tags_match_nothing(
    make_server: MakeServer,
) -> None:
    # MySQL compares names with trailing spaces as equal (PAD SPACE), so [status =draft]
    # still finds pages tagged status=draft (tests/integration proves it).
    async with Client(make_server(tools=[search])) as mcp:
        [listed] = await mcp.list_tools()
    description = " ".join((listed.description or "").split())
    assert "matches nothing" not in description
    assert "No spaces around the operator" in description


async def test_unscoped_search(make_server: MakeServer, fake_bookstack: FakeBookStack) -> None:
    fake_bookstack.add("GET", "/api/search", {"data": [PAGE_HIT, BOOK_HIT], "total": 5})
    async with Client(make_server(tools=[search])) as mcp:
        result = await mcp.call_tool("search", {"query": "checklist", "count": 2})

    [request] = fake_bookstack.requests
    assert dict(request.url.params) == {"query": "checklist", "page": "1", "count": "2"}
    data = result.structured_content
    assert data is not None
    assert (data["total"], data["page"], data["count"], data["has_more"]) == (5, 1, 2, True)
    page, book = data["results"]
    assert page == {
        "type": "page",
        "id": 7,
        "name": "Release checklist",
        "url": PAGE_HIT["url"],
        "book": {"id": 2, "name": "Ops"},
        "chapter": {"id": 4, "name": "Releases"},
        "tags": [{"name": "status", "value": "draft"}],
        "preview": "Run the checklist & tag the release",
    }
    assert book["type"] == "book"
    assert book["book"] is None and book["chapter"] is None


async def test_last_page_has_no_more(
    make_server: MakeServer, fake_bookstack: FakeBookStack
) -> None:
    fake_bookstack.add("GET", "/api/search", {"data": [BOOK_HIT], "total": 3})
    async with Client(make_server(tools=[search])) as mcp:
        result = await mcp.call_tool("search", {"query": "ops", "page": 2, "count": 2})
    assert result.structured_content is not None
    assert result.structured_content["has_more"] is False


async def test_book_scope(make_server: MakeServer, fake_bookstack: FakeBookStack) -> None:
    fake_bookstack.add("GET", "/api/search/book/2", {"data": [PAGE_HIT], "total": 1})
    async with Client(make_server(tools=[search])) as mcp:
        result = await mcp.call_tool("search", {"query": "checklist", "book_id": 2})
    assert fake_bookstack.requests[0].url.path == "/api/search/book/2"
    assert result.structured_content is not None
    assert result.structured_content["total"] == 1


async def test_chapter_scope(make_server: MakeServer, fake_bookstack: FakeBookStack) -> None:
    fake_bookstack.add("GET", "/api/search/chapter/4", {"data": [], "total": 0})
    fake_bookstack.add("GET", "/api/chapters/4", {"id": 4, "name": "Releases", "book_id": 2})
    async with Client(make_server(tools=[search])) as mcp:
        result = await mcp.call_tool("search", {"query": "x", "chapter_id": 4})
    assert fake_bookstack.requests[0].url.path == "/api/search/chapter/4"
    assert result.structured_content is not None
    assert result.structured_content["results"] == []


async def test_scope_on_old_version(make_server: MakeServer, fake_bookstack: FakeBookStack) -> None:
    async with Client(make_server(tools=[search], version="v26.05.5")) as mcp:
        result = await mcp.call_tool("search", {"query": "x", "book_id": 2}, raise_on_error=False)
    assert result.is_error
    text = result.content[0].text
    assert "26.09" in text
    assert "without book_id" in text
    assert fake_bookstack.requests == []


async def test_scope_refusal_says_when_the_version_was_assumed(
    bookstack_client: BookStackClient, fake_bookstack: FakeBookStack
) -> None:
    # What the server runs with when BookStack did not answer /api/system at startup.
    settings = make_settings()
    server = build_server(settings, bookstack_client, fallback_system(settings), tools=[search])
    async with Client(server) as mcp:
        result = await mcp.call_tool("search", {"query": "x", "book_id": 2}, raise_on_error=False)
    assert result.is_error
    text = result.content[0].text
    assert "runs v26.05.0" not in text
    assert "could not tell BookStack's version at startup" in text
    assert "assumes v26.05.0" in text
    assert fake_bookstack.requests == []


async def test_unscoped_works_on_old_version(
    make_server: MakeServer, fake_bookstack: FakeBookStack
) -> None:
    fake_bookstack.add("GET", "/api/search", {"data": [], "total": 0})
    async with Client(make_server(tools=[search], version="v26.05.5")) as mcp:
        result = await mcp.call_tool("search", {"query": "x"})
    assert not result.is_error


async def test_both_scopes_rejected(make_server: MakeServer, fake_bookstack: FakeBookStack) -> None:
    async with Client(make_server(tools=[search])) as mcp:
        result = await mcp.call_tool(
            "search", {"query": "x", "book_id": 1, "chapter_id": 2}, raise_on_error=False
        )
    assert result.is_error
    assert "at most one" in result.content[0].text
    assert fake_bookstack.requests == []


async def test_input_limits(make_server: MakeServer, fake_bookstack: FakeBookStack) -> None:
    async with Client(make_server(tools=[search])) as mcp:
        for args in ({"query": ""}, {"query": "x" * 1001}, {"query": "x", "count": 101}):
            result = await mcp.call_tool("search", args, raise_on_error=False)
            assert result.is_error, args
    assert fake_bookstack.requests == []


MISSING = {"error": {"code": 404, "message": "The requested resource could not be found."}}
NO_HITS = {"data": [], "total": 0}


@pytest.mark.parametrize("kind", ["book", "chapter"])
async def test_missing_or_hidden_book_or_chapter_fails(
    make_server: MakeServer, fake_bookstack: FakeBookStack, kind: str
) -> None:
    # BookStack answers a search in a book or chapter it cannot find with no results, so
    # the tool asks for the book or chapter itself, which BookStack answers with a 404.
    fake_bookstack.add("GET", f"/api/search/{kind}/99", NO_HITS)
    fake_bookstack.add("GET", f"/api/{kind}s/99", MISSING, status=404)
    async with Client(make_server(tools=[search])) as mcp:
        result = await mcp.call_tool(
            "search", {"query": "x", f"{kind}_id": 99}, raise_on_error=False
        )
    assert result.is_error
    text = result.content[0].text
    assert text.startswith("BookStack error (HTTP 404): The requested resource could not be found.")
    assert [r.url.path for r in fake_bookstack.requests] == [
        f"/api/search/{kind}/99",
        f"/api/{kind}s/99",
    ]


@pytest.mark.parametrize("kind", ["book", "chapter"])
async def test_no_hits_in_an_existing_book_or_chapter(
    make_server: MakeServer, fake_bookstack: FakeBookStack, kind: str
) -> None:
    fake_bookstack.add("GET", f"/api/search/{kind}/4", NO_HITS)
    fake_bookstack.add("GET", f"/api/{kind}s/4", {"id": 4, "name": "Releases", "book_id": 2})
    async with Client(make_server(tools=[search])) as mcp:
        result = await mcp.call_tool("search", {"query": "x", f"{kind}_id": 4})
    assert result.structured_content is not None
    assert (result.structured_content["results"], result.structured_content["total"]) == ([], 0)


async def test_hits_need_no_lookup(make_server: MakeServer, fake_bookstack: FakeBookStack) -> None:
    fake_bookstack.add("GET", "/api/search/book/2", {"data": [PAGE_HIT], "total": 1})
    async with Client(make_server(tools=[search])) as mcp:
        await mcp.call_tool("search", {"query": "x", "book_id": 2, "page": 3})
    assert [r.url.path for r in fake_bookstack.requests] == ["/api/search/book/2"]


def test_preview_keeps_highlighted_words_whole() -> None:
    content = "Call <strong>get</strong>_json() on https://x.test/<strong>api</strong>/pages"
    assert preview_text({"content": content}) == "Call get_json() on https://x.test/api/pages"


def test_preview_is_capped() -> None:
    text = preview_text({"content": "<p>" + "word " * 200 + "</p>"})
    assert len(text) <= 300
    assert text.endswith("…")
    assert preview_text(None) == ""
    assert preview_text({"content": None}) == ""
