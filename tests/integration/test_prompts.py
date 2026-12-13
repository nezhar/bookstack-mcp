"""The prompts against a real BookStack: they render with their arguments, and the search that
find-stale-pages gives finds pages last updated before its cut-off."""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from typing import Any

import httpx2
import pytest
from fastmcp import Client

from bookstack_mcp.client import BookStackClient
from bookstack_mcp.client.version import parse_version
from bookstack_mcp.config import Settings
from bookstack_mcp.server import build_server
from bookstack_mcp.tools import discover_tools

from .conftest import BookStackInstance, _expect, api

pytestmark = pytest.mark.integration

LONG_AGO = "2020-01-01 00:00:00"


@asynccontextmanager
async def _mcp(bookstack: BookStackInstance, **settings: Any) -> AsyncIterator[Client[Any]]:
    creds = bookstack.admin
    async with BookStackClient(bookstack.base_url, creds.token_id, creds.token_secret) as client:
        config = Settings(
            url=bookstack.base_url,
            token_id=creds.token_id,
            token_secret=creds.token_secret,
            _env_file=None,
            **settings,
        )
        server = build_server(config, client, await client.system(), tools=discover_tools())
        async with Client(server) as mcp_client:
            yield mcp_client


async def render(mcp: Client[Any], name: str, **args: str) -> str:
    result = await mcp.get_prompt(name, args)
    [message] = result.messages
    return str(message.content.text)  # type: ignore[union-attr]


def scoped_search(admin: httpx2.Client) -> bool:
    return parse_version(_expect(api(admin, "GET", "/system"), 200)["version"]) >= (26, 9, 0)


def create_page(admin: httpx2.Client, book_id: int, name: str) -> int:
    body = {"book_id": book_id, "name": name, "markdown": f"About {name}."}
    return int(_expect(api(admin, "POST", "/pages", json=body), 200)["id"])


async def test_prompts_render_with_their_arguments(
    bookstack: BookStackInstance, admin_client: httpx2.Client, sandbox_book: int
) -> None:
    book = str(sandbox_book)
    page = str(create_page(admin_client, sandbox_book, "Reviewed"))
    async with _mcp(bookstack) as mcp:
        prompts = {p.name for p in await mcp.list_prompts()}
        draft = await render(mcp, "draft-page", topic="Backups", book_id=book)
        review = await render(mcp, "review-page", page_id=page)
        summary = await render(mcp, "summarize-book", book_id=book)
        stale = await render(mcp, "find-stale-pages", months="6", book_id=book)
    async with _mcp(bookstack, read_only=True, scope=f"book:{book}=write") as limited:
        limited_draft = await render(limited, "draft-page", topic="Backups", book_id=book)

    assert prompts == {"draft-page", "review-page", "summarize-book", "find-stale-pages"}
    assert "Backups" in draft
    assert f"create_page: book_id={book}" in draft
    assert "list_tags" in draft
    assert f"Review BookStack page {page}." in review
    assert "needs the collab toolset" in review
    assert f"browse with book_id={book}" in summary
    assert f"pages in book {book} " in stale
    if scoped_search(admin_client):
        assert f"count=100, book_id={book} and this query" in stale
    else:
        assert f"Keep only the results whose book id is {book}" in stale
    assert "create_page" not in limited_draft
    assert "list_tags" not in limited_draft


async def test_stale_pages_search_finds_pages_updated_before_the_cutoff(
    bookstack: BookStackInstance,
    admin_client: httpx2.Client,
    sandbox_book: int,
    tinker: Callable[[str], str],
) -> None:
    old = create_page(admin_client, sandbox_book, "Old page")
    fresh = create_page(admin_client, sandbox_book, "Fresh page")
    output = tinker(
        'echo "rows=" . \\Illuminate\\Support\\Facades\\DB::table("entities")'
        f'->where("id", {old})->where("type", "page")'
        f'->update(["updated_at" => "{LONG_AGO}"]) . PHP_EOL;'
    )
    assert "rows=1" in output, output
    updated = _expect(api(admin_client, "GET", f"/pages/{old}"), 200)["updated_at"]
    assert updated.startswith("2020-01-01")

    in_book = scoped_search(admin_client)
    async with _mcp(bookstack) as mcp:
        text = await render(mcp, "find-stale-pages", book_id=str(sandbox_book))
        # The query as the prompt renders it: the text between the backticks, sent as is.
        query = text.split("`")[1]
        args: dict[str, Any] = {"query": query, "count": 100}
        if in_book:
            args["book_id"] = sandbox_book
        found: list[dict[str, Any]] = []
        for page in range(1, 50):
            result = await mcp.call_tool("search", {**args, "page": page})
            assert result.structured_content is not None
            found += result.structured_content["results"]
            if not result.structured_content["has_more"]:
                break
        outline = await mcp.call_tool("read_page", {"page_id": old, "format": "outline"})
        # The same query in quotes is one exact phrase, which no page contains.
        quoted = await mcp.call_tool("search", {**args, "query": f'"{query}"'})

    assert query.startswith("{type:page} {updated_before:")
    pages = {r["id"] for r in found if r["type"] == "page"}
    assert old in pages
    assert fresh not in pages
    assert {r["type"] for r in found} == {"page"}
    if in_book:
        assert {r["book"]["id"] for r in found} == {sandbox_book}
    assert outline.structured_content is not None
    assert outline.structured_content["updated_at"] == updated
    assert outline.structured_content["content"] == ""
    assert quoted.structured_content is not None
    assert old not in {r["id"] for r in quoted.structured_content["results"]}
