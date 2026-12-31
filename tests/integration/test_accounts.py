"""Grants against a real BookStack: the picker's reads, and a grant token end to end.

The picker (`ui.tree`) reads shelves, books, chapters and pages through a picker scope; a grant
token over HTTP runs a request under the intersection of its grant, its owner's allowance and
the server's own limits. Each test builds its own content in a sandbox book and removes it.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx2
import pytest
from fastmcp.utilities.tests import asgi_server

from bookstack_mcp.accounts.store import Store
from bookstack_mcp.accounts.tokens import new_grant_token, token_hash
from bookstack_mcp.client import BookStackClient, BookStackNotFound
from bookstack_mcp.config import Settings, parse_grant
from bookstack_mcp.http_transport import MCP_PATH, build_auth, http_options
from bookstack_mcp.scope import Scope
from bookstack_mcp.server import build_server
from bookstack_mcp.tools import discover_tools
from bookstack_mcp.ui.search import Search, search_items
from bookstack_mcp.ui.tree import Reads, resolve_item, tree_level

from .conftest import BookStackInstance, _expect, api

pytestmark = pytest.mark.integration

PUBLIC_URL = "https://mcp.example.com"
ISSUER = "https://keycloak.example.com/realms/team"
MISSING = 999_999_999


def create(admin: httpx2.Client, path: str, **body: Any) -> int:
    return int(_expect(api(admin, "POST", path, json=body), 200)["id"])


def content(admin: httpx2.Client, book_id: int) -> dict[str, int]:
    """A chapter with one page, and two pages at the book's top level, in `book_id`."""
    word = uuid.uuid4().hex[:8]
    chapter = create(admin, "/chapters", book_id=book_id, name=f"Chapter {word}")
    return {
        "chapter": chapter,
        "in_chapter": create(
            admin, "/pages", chapter_id=chapter, name=f"In chapter {word}", markdown="Inside."
        ),
        "kept": create(admin, "/pages", book_id=book_id, name=f"Kept {word}", markdown="Kept."),
        "carved": create(
            admin, "/pages", book_id=book_id, name=f"Carved {word}", markdown="Carved out."
        ),
    }


def settings_for(bookstack: BookStackInstance, **overrides: Any) -> Settings:
    creds = bookstack.admin
    values: dict[str, Any] = {
        "url": bookstack.base_url,
        "token_id": creds.token_id,
        "token_secret": creds.token_secret,
    }
    return Settings(**values, **overrides, _env_file=None)


@asynccontextmanager
async def real_client(bookstack: BookStackInstance) -> AsyncIterator[BookStackClient]:
    creds = bookstack.admin
    async with BookStackClient(bookstack.base_url, creds.token_id, creds.token_secret) as client:
        yield client


# -- the picker ---------------------------------------------------------------------------


async def test_the_search_finds_what_the_scope_reads(
    bookstack: BookStackInstance, admin_client: httpx2.Client, sandbox_book: int
) -> None:
    """BookStack's name filter, sorts and dates, and an escaped `%` and `_`."""
    word = uuid.uuid4().hex[:8]
    names = {name: f"{word} {name}" for name in ("Alpha 5%_x", "beta 5%_x", "carved 5%_x", "50 ax")}
    items = {
        name: create(admin_client, "/pages", book_id=sandbox_book, name=full, markdown="Text.")
        for name, full in names.items()
    }
    chapter = create(
        admin_client, "/chapters", book_id=sandbox_book, name=f"In {word.upper()} 5%_x"
    )
    book_name = _expect(api(admin_client, "GET", f"/books/{sandbox_book}"), 200)["name"]
    entries = parse_grant(f"book:{sandbox_book}=r,page:{items['carved 5%_x']}=")

    async with real_client(bookstack) as client:
        scope = Scope(entries, client)
        every = await search_items(scope, Search(term=word), Reads(client))
        escaped = await search_items(
            scope, Search(term="5%_x", sort="name", descending=True), Reads(client)
        )
        for sort in ("updated", "created"):
            newest = await search_items(
                scope, Search(term=word, sort=sort, descending=True), Reads(client)
            )
            dates = [getattr(found, sort) for found in newest.rows]
            assert len(dates) == 4 and all(dates) and dates == sorted(dates, reverse=True)

    assert [(found.row.kind, found.row.id) for found in every.rows] == [
        ("chapter", chapter),
        ("page", items["50 ax"]),
        ("page", items["Alpha 5%_x"]),
        ("page", items["beta 5%_x"]),
    ]
    assert {found.book for found in every.rows} == {book_name}
    ours = [found.row.id for found in escaped.rows if word in found.row.name.casefold()]
    assert ours == [chapter, items["beta 5%_x"], items["Alpha 5%_x"]]


async def test_picker_levels_show_what_the_scope_reads(
    bookstack: BookStackInstance, admin_client: httpx2.Client, sandbox_book: int
) -> None:
    items = content(admin_client, sandbox_book)
    # The book is granted for reading, with one page carved out (empty rights).
    entries = parse_grant(f"book:{sandbox_book}=r,page:{items['carved']}=")

    async with real_client(bookstack) as client:
        scope = Scope(entries, client)
        root = await tree_level(client, scope)
        book = await tree_level(client, scope, book=sandbox_book)
        chapter = await tree_level(client, scope, chapter=items["chapter"])

    assert ("book", sandbox_book) in {(row.kind, row.id) for row in root.rows}
    # At the book level: the chapter and the page kept, not the carved-out page.
    assert {(row.kind, row.id) for row in book.rows} == {
        ("chapter", items["chapter"]),
        ("page", items["kept"]),
    }
    assert all(row.rights == "r" for row in book.rows)
    assert [(row.kind, row.id) for row in chapter.rows] == [("page", items["in_chapter"])]


async def test_resolve_item_reads_each_kind(
    bookstack: BookStackInstance, admin_client: httpx2.Client, sandbox_book: int
) -> None:
    items = content(admin_client, sandbox_book)
    book_name = _expect(api(admin_client, "GET", f"/books/{sandbox_book}"), 200)["name"]
    chapter_name = _expect(api(admin_client, "GET", f"/chapters/{items['chapter']}"), 200)["name"]
    page_name = _expect(api(admin_client, "GET", f"/pages/{items['kept']}"), 200)["name"]
    entries = parse_grant(
        f"book:{sandbox_book}=ru,chapter:{items['chapter']}=r,page:{items['carved']}="
    )

    async with real_client(bookstack) as client:
        scope = Scope(entries, client)
        book = await resolve_item(client, scope, "book", sandbox_book)
        chapter = await resolve_item(client, scope, "chapter", items["chapter"])
        page = await resolve_item(client, scope, "page", items["kept"])
        with pytest.raises(BookStackNotFound):
            await resolve_item(client, scope, "page", items["carved"])
        with pytest.raises(BookStackNotFound):
            await resolve_item(client, scope, "page", MISSING)

    assert (book[0], "".join(sorted(book[1]))) == (book_name, "ru")
    assert (chapter[0], "".join(sorted(chapter[1]))) == (chapter_name, "r")
    assert (page[0], "".join(sorted(page[1]))) == (page_name, "ru")


# -- a grant token end to end -------------------------------------------------------------


async def test_a_grant_token_reads_but_the_allowance_stops_a_write(
    bookstack: BookStackInstance,
    admin_client: httpx2.Client,
    sandbox_book: int,
    tmp_path: Path,
) -> None:
    items = content(admin_client, sandbox_book)
    page_id = items["kept"]
    before = _expect(api(admin_client, "GET", f"/pages/{page_id}"), 200)

    store = await Store.open(tmp_path / "store.sqlite3")
    try:
        # The grant asks for read and update; the allowance caps it at read.
        user = await store.create_user(
            "bob", "unused-hash", role="user", must_change_password=False
        )
        await store.set_allowance(user.id, parse_grant(f"book:{sandbox_book}=r"), {}, by=None)
        grant = await store.create_grant(user.id, "integration")
        await store.set_grant_entries(grant.id, parse_grant(f"book:{sandbox_book}=ru"), {})
        token = new_grant_token()
        await store.issue_token(grant.id, token_hash(token), expires_at=store.now() + 86400)

        settings = settings_for(
            bookstack, transport="http", public_url=PUBLIC_URL, oauth_issuer=ISSUER
        )
        async with real_client(bookstack) as client:
            mcp = build_server(
                settings,
                client,
                await client.system(),
                tools=discover_tools(),
                auth=build_auth(settings, store=store),
            )
            async with (
                asgi_server(mcp, path=MCP_PATH, **http_options(settings)) as server,
                server.client(auth=token) as session,
            ):
                names = {tool.name for tool in await session.list_tools()}
                read = await session.call_tool("read_page", {"page_id": page_id})
                with pytest.raises(Exception, match="Unknown tool"):
                    await session.call_tool(
                        "update_page", {"page_id": page_id, "markdown": "Changed."}
                    )
    finally:
        await store.close()

    assert "read_page" in names
    assert "update_page" not in names
    assert read.structured_content is not None
    assert read.structured_content["page_id"] == page_id
    after = _expect(api(admin_client, "GET", f"/pages/{page_id}"), 200)
    assert (after["markdown"], after["revision_count"]) == (
        before["markdown"],
        before["revision_count"],
    )
