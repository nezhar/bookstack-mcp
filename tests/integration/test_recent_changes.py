"""recent_changes against a real BookStack."""

from __future__ import annotations

import asyncio
import re
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx2
import pytest
from fastmcp import Client, FastMCP

from bookstack_mcp.client import BookStackClient
from bookstack_mcp.config import Settings
from bookstack_mcp.server import build_server
from bookstack_mcp.tools.recent_changes import recent_changes

from .conftest import ADMIN_EMAIL, BookStackInstance, Credentials, _expect, api

pytestmark = pytest.mark.integration


@pytest.fixture
async def server(bookstack: BookStackInstance) -> AsyncIterator[FastMCP[Any]]:
    creds = bookstack.viewer
    async with BookStackClient(bookstack.base_url, creds.token_id, creds.token_secret) as client:
        settings = Settings(
            url=bookstack.base_url,
            token_id=creds.token_id,
            token_secret=creds.token_secret,
            _env_file=None,
        )
        yield build_server(settings, client, await client.system(), tools=[recent_changes])


def _create(admin: httpx2.Client, book_id: int, name: str) -> dict[str, Any]:
    response = api(
        admin, "POST", "/pages", json={"book_id": book_id, "name": name, "markdown": "v1"}
    )
    assert response.status_code == 200, response.text
    page: dict[str, Any] = response.json()
    return page


def _update(admin: httpx2.Client, page_id: int) -> None:
    response = api(admin, "PUT", f"/pages/{page_id}", json={"markdown": "v2"})
    assert response.status_code == 200, response.text


async def test_since_splits_updates(
    server: FastMCP[Any], admin_client: httpx2.Client, sandbox_book: int
) -> None:
    page_a = _create(admin_client, sandbox_book, "Page A")
    page_b = _create(admin_client, sandbox_book, "Page B")

    _update(admin_client, page_a["id"])
    await asyncio.sleep(2)
    noted = datetime.now(UTC).replace(microsecond=0)
    await asyncio.sleep(1)
    _update(admin_client, page_b["id"])

    async with Client(server) as mcp:
        after = await mcp.call_tool(
            "recent_changes", {"since": noted.isoformat(), "book_id": sandbox_book}
        )
        everything = await mcp.call_tool("recent_changes", {"book_id": sandbox_book})

    content = after.structured_content
    assert content is not None
    assert [p["page_id"] for p in content["pages"]] == [page_b["id"]]
    assert content["total"] == 1
    [row] = content["pages"]
    assert row["book_id"] == sandbox_book
    assert row["chapter_id"] is None
    assert row["url"].endswith(f"/link/{page_b['id']}")
    assert isinstance(row["updated_by"], int)

    full = everything.structured_content
    assert full is not None
    assert [p["page_id"] for p in full["pages"]] == [page_b["id"], page_a["id"]]  # newest first


@asynccontextmanager
async def _mcp(
    bookstack: BookStackInstance, creds: Credentials, scope: str | None
) -> AsyncIterator[Client[Any]]:
    async with BookStackClient(bookstack.base_url, creds.token_id, creds.token_secret) as client:
        settings = Settings(
            url=bookstack.base_url,
            token_id=creds.token_id,
            token_secret=creds.token_secret,
            scope=scope,
            _env_file=None,
        )
        server = build_server(settings, client, await client.system(), tools=[recent_changes])
        async with Client(server) as mcp:
            yield mcp


async def _changes(mcp: Client[Any], **args: Any) -> dict[str, Any]:
    result = await mcp.call_tool("recent_changes", args)
    assert result.structured_content is not None
    return dict(result.structured_content)


def _new_draft(tinker: Callable[[str], str], book_id: int) -> int:
    """A draft page in `book_id`, owned by the admin, as the editor's "New Page" makes it."""
    output = tinker(
        "$user = \\BookStack\\Users\\Models\\User::query()"
        f'->where("email", "=", "{ADMIN_EMAIL}")->first();'
        "auth()->setUser($user);"
        f"$book = \\BookStack\\Entities\\Models\\Book::query()->findOrFail({book_id});"
        "$draft = app(\\BookStack\\Entities\\Repos\\PageRepo::class)->getNewDraftPage($book);"
        'echo "DRAFT_ID=" . $draft->id . PHP_EOL;'
    )
    found = re.search(r"DRAFT_ID=(\d+)", output)
    assert found is not None, output
    return int(found.group(1))


async def test_pages_through_changes_with_and_without_a_scope(
    bookstack: BookStackInstance, admin_client: httpx2.Client, sandbox_book: int
) -> None:
    since = (datetime.now(UTC) - timedelta(minutes=10)).isoformat()
    ids = []
    for name in ("Oldest", "Middle", "Newest"):
        ids.append(_create(admin_client, sandbox_book, name)["id"])
        await asyncio.sleep(1.1)  # updated_at has whole seconds: keep the order unambiguous
    newest_first = ids[::-1]

    for scope, args in (
        (None, {"book_id": sandbox_book}),
        (f"book:{sandbox_book}=read", {}),
    ):
        async with _mcp(bookstack, bookstack.viewer, scope) as mcp:
            first = await _changes(mcp, since=since, count=2, **args)
            rest = await _changes(mcp, since=since, count=2, offset=2, **args)
        assert [p["page_id"] for p in first["pages"]] == newest_first[:2], scope
        assert [p["page_id"] for p in rest["pages"]] == newest_first[2:], scope
        assert (first["total"], rest["total"], rest["offset"]) == (3, 3, 2), scope


async def test_drafts_are_left_out(
    bookstack: BookStackInstance,
    admin_client: httpx2.Client,
    sandbox_book: int,
    tinker: Callable[[str], str],
) -> None:
    published = _create(admin_client, sandbox_book, "Published")["id"]
    draft = _new_draft(tinker, sandbox_book)
    # BookStack lists a user's own drafts: only the draft filter keeps them out.
    listed = _expect(
        api(admin_client, "GET", "/pages", params={"filter[book_id]": sandbox_book}), 200
    )["data"]
    assert {(row["id"], bool(row["draft"])) for row in listed} == {
        (published, False),
        (draft, True),
    }

    for scope, args in (
        (None, {"book_id": sandbox_book}),
        (f"book:{sandbox_book}=read", {}),
    ):
        async with _mcp(bookstack, bookstack.admin, scope) as mcp:
            out = await _changes(mcp, **args)
        assert [p["page_id"] for p in out["pages"]] == [published], scope
        assert out["total"] == 1, scope
