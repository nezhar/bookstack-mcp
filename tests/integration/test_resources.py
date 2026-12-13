"""The resources against a real BookStack, with and without BOOKSTACK_MCP_SCOPE."""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from typing import Any

import httpx2
import pytest
from fastmcp import Client
from fastmcp.exceptions import McpError

from bookstack_mcp.client import BookStackClient
from bookstack_mcp.config import Settings
from bookstack_mcp.server import build_server
from bookstack_mcp.tools import discover_tools
from bookstack_mcp.tools.read_page import HTML_ANCHOR_NOTE

from .conftest import BookStackInstance, _expect, api

pytestmark = pytest.mark.integration

SECRET = "Outside-only salary table"  # noqa: S105 - page text that must never leak
MISSING = 999_999_999
# No trailing newline: BookStack trims every request field (TrimStrings middleware).
MARKDOWN = "Lead paragraph.\n\n# Setup\n\nInstall it.\n\n# Usage\n\nRun it."
HTML = (
    "<p>Lead &amp; paragraph.</p>"
    "<h2>Setup</h2><p>Install <strong>the tool</strong> first.</p>"
    "<h2>Usage</h2><p>Run it.</p>"
)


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


def create(admin: httpx2.Client, path: str, **body: Any) -> dict[str, Any]:
    item: dict[str, Any] = _expect(api(admin, "POST", path, json=body), 200)
    return item


def stored(admin: httpx2.Client, page_id: int) -> dict[str, Any]:
    page: dict[str, Any] = _expect(api(admin, "GET", f"/pages/{page_id}"), 200)
    return page


async def read(mcp: Client[Any], uri: str) -> str:
    [content] = await mcp.read_resource(uri)
    return str(content.text)  # type: ignore[union-attr]


async def read_error(mcp: Client[Any], uri: str) -> str:
    with pytest.raises(McpError) as caught:
        await mcp.read_resource(uri)
    return str(caught.value)


async def call(mcp: Client[Any], tool: str, **args: Any) -> dict[str, Any]:
    result = await mcp.call_tool(tool, args)
    assert result.structured_content is not None
    return dict(result.structured_content)


# -- bookstack://page/{page_id} --------------------------------------------------------


async def test_markdown_page(
    bookstack: BookStackInstance, admin_client: httpx2.Client, sandbox_book: int
) -> None:
    page = create(admin_client, "/pages", book_id=sandbox_book, name="MD page", markdown=MARKDOWN)

    async with _mcp(bookstack) as mcp:
        text = await read(mcp, f"bookstack://page/{page['id']}")

    body, footer = text.split("\n\n---\n\n")
    assert body == f"# MD page\n\n{MARKDOWN}"
    assert footer.startswith(f"Page {page['id']} in book {sandbox_book}: ")
    assert f"/link/{page['id']}, last updated {page['updated_at']}." in footer
    assert "read_page" not in footer


async def test_html_page_is_the_read_page_markdown_view(
    bookstack: BookStackInstance, admin_client: httpx2.Client, sandbox_book: int
) -> None:
    page = create(admin_client, "/pages", book_id=sandbox_book, name="HTML page", html=HTML)

    async with _mcp(bookstack) as mcp:
        text = await read(mcp, f"bookstack://page/{page['id']}")
        view = await call(mcp, "read_page", page_id=page["id"])

    body, footer = text.split("\n\n---\n\n")
    assert body == "# HTML page\n\n" + view["content"].rstrip()
    assert "## Setup" in body
    assert "**the tool**" in body
    assert not body.startswith("# HTML page\n\n# HTML page")
    assert footer.endswith(f"\n\n{HTML_ANCHOR_NOTE}\n")


async def test_long_page_is_cut_and_read_page_reads_on(
    bookstack: BookStackInstance, admin_client: httpx2.Client, sandbox_book: int
) -> None:
    paragraph = "Lorem ipsum dolor sit amet, consectetur adipiscing elit. " * 3 + "\n\n"
    text = (paragraph * (50_000 // len(paragraph) + 1))[:50_000]
    page = create(admin_client, "/pages", book_id=sandbox_book, name="Long", markdown=text)
    whole = stored(admin_client, page["id"])["markdown"]

    async with _mcp(bookstack) as mcp:
        resource = await read(mcp, f"bookstack://page/{page['id']}")
        body, footer = resource.split("\n\n---\n\n")
        offset = int(footer.rsplit("offset=", 1)[1].rstrip(".\n"))
        parts = [whole[:offset]]
        while True:
            out = await call(mcp, "read_page", page_id=page["id"], offset=offset)
            parts.append(out["content"])
            if not out["truncated"]:
                break
            offset = out["next_offset"]

    assert f"call read_page with page_id={page['id']} and offset=" in footer
    assert 18_000 <= len(body) <= 20_100
    assert body == "# Long\n\n" + parts[0].rstrip()
    assert "".join(parts) == whole


async def test_missing_page_and_bad_id(bookstack: BookStackInstance) -> None:
    async with _mcp(bookstack) as mcp:
        missing = await read_error(mcp, f"bookstack://page/{MISSING}")
        bad = await read_error(mcp, "bookstack://page/abc")
    assert missing.startswith("BookStack error (HTTP 404): Page not found. Hint: ")
    assert bad.startswith("The page id in bookstack://page/{page_id} must be a whole number")


# -- bookstack://book/{book_id} --------------------------------------------------------


async def test_book_lists_chapters_and_pages_as_links(
    bookstack: BookStackInstance, admin_client: httpx2.Client, sandbox_book: int
) -> None:
    chapter = create(admin_client, "/chapters", book_id=sandbox_book, name="Chapter [one]")
    inner = create(admin_client, "/pages", chapter_id=chapter["id"], name="Inner", markdown="x")
    loose = create(admin_client, "/pages", book_id=sandbox_book, name="Loose", markdown="y")

    async with _mcp(bookstack) as mcp:
        text = await read(mcp, f"bookstack://book/{sandbox_book}")
        tree = await call(mcp, "browse", book_id=sandbox_book)

    nodes = {(n["type"], n["id"]): n for n in tree["contents"]}
    chapter_node = nodes["chapter", chapter["id"]]
    [inner_node] = chapter_node["pages"]
    lines = text.splitlines()
    assert lines[:3] == [f"# {tree['name']}", "", f"Book {sandbox_book}: {tree['url']}"]
    chapter_line = f"- [Chapter \\[one\\]]({chapter_node['url']}) (chapter {chapter['id']})"
    inner_line = f"  - [Inner]({inner_node['url']}) (page {inner['id']})"
    loose_line = f"- [Loose]({nodes['page', loose['id']]['url']}) (page {loose['id']})"
    assert lines[lines.index(chapter_line) + 1] == inner_line
    assert loose_line in lines
    assert len([line for line in lines if line.lstrip().startswith("- ")]) == 3


async def test_missing_book(bookstack: BookStackInstance) -> None:
    async with _mcp(bookstack) as mcp:
        missing = await read_error(mcp, f"bookstack://book/{MISSING}")
    assert missing.startswith("BookStack error (HTTP 404): The requested resource could not")


# -- bookstack://instance --------------------------------------------------------------


async def test_instance(bookstack: BookStackInstance, admin_client: httpx2.Client) -> None:
    system = _expect(api(admin_client, "GET", "/system"), 200)
    async with _mcp(bookstack) as mcp:
        info = json.loads(await read(mcp, "bookstack://instance"))
    assert (info["version"], info["app_name"], info["base_url"]) == (
        system["version"],
        system["app_name"],
        system["base_url"],
    )
    assert info["toolsets"] == ["core"]
    assert (info["read_only"], info["allow_delete"], info["scope"]) == (False, False, None)


# -- scope -----------------------------------------------------------------------------


@pytest.fixture
def outside_book(admin_client: httpx2.Client) -> Iterator[int]:
    book = create(admin_client, "/books", name=f"it-outside-{uuid.uuid4().hex}")
    yield int(book["id"])
    api(admin_client, "DELETE", f"/books/{book['id']}")


async def test_scope_hides_pages_and_books_outside_it(
    bookstack: BookStackInstance,
    admin_client: httpx2.Client,
    sandbox_book: int,
    outside_book: int,
) -> None:
    outside = create(
        admin_client, "/pages", book_id=outside_book, name=SECRET, html=f"<p>{SECRET}</p>"
    )
    tag = f"{{{{@{outside['id']}}}}}"
    includers = [
        create(admin_client, "/pages", book_id=sandbox_book, name="MD", markdown=f"A\n\n{tag}"),
        create(admin_client, "/pages", book_id=sandbox_book, name="HTML", html=f"<p>{tag}</p>"),
    ]
    # BookStack resolves the include as the API user: the rendered html has the secret.
    assert all(SECRET in stored(admin_client, p["id"])["html"] for p in includers)

    async with _mcp(bookstack) as plain:
        missing_page = await read_error(plain, f"bookstack://page/{MISSING}")
        missing_book = await read_error(plain, f"bookstack://book/{MISSING}")
    async with _mcp(bookstack, scope=f"book:{sandbox_book}=read") as mcp:
        page = await read_error(mcp, f"bookstack://page/{outside['id']}")
        book = await read_error(mcp, f"bookstack://book/{outside_book}")
        texts = [await read(mcp, f"bookstack://page/{p['id']}") for p in includers]
        contents = await read(mcp, f"bookstack://book/{sandbox_book}")
        info = json.loads(await read(mcp, "bookstack://instance"))

    assert (page, book) == (missing_page, missing_book)
    for text in [page, book, *texts, contents]:
        assert SECRET not in text
    assert tag in texts[0]
    assert info["scope"] == [f"book:{sandbox_book}=read"]
