"""The resources through MCP: listing, visibility, the text they render, scope and error mapping.

BookStack is faked here; what BookStack returns is proven in tests/integration/test_resources.py.
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from fastmcp import Client
from fastmcp.exceptions import McpError

from bookstack_mcp import __version__
from bookstack_mcp.tools import discover_tools
from bookstack_mcp.tools import read_page as read_page_module
from bookstack_mcp.tools.read_page import (
    EXPORT_DENIED_NOTE,
    EXPORT_TOO_LARGE_NOTE,
    HTML_ANCHOR_NOTE,
    read_page,
)

from .conftest import MakeServer
from .test_read_page import TextFakeBookStack

LINK = "https://docs.example.com/link"
UPDATED = "2026-10-01T10:00:00.000000Z"
MISSING_PAGE = {"error": {"code": 404, "message": "Page not found."}}
MISSING_BOOK = {"error": {"code": 404, "message": "The requested resource could not be found."}}
SECRET = "Quarterly salaries"  # noqa: S105 - page text that must not leak
URIS = {"bookstack://instance", "bookstack://page/{page_id}", "bookstack://book/{book_id}"}


def page(page_id: int, book_id: int = 3, **fields: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "id": page_id,
        "name": f"Page {page_id}",
        "book_id": book_id,
        "chapter_id": 0,
        "editor": "markdown",
        "markdown": f"Text of page {page_id}.",
        "raw_html": "",
        "html": f"<p>{SECRET}</p>",
        "updated_at": UPDATED,
        "revision_count": 1,
        "tags": [],
    }
    body.update(fields)
    return body


BOOK = {
    "id": 3,
    "name": "Operations [ops]",
    "slug": "operations",
    "tags": [{"name": "team", "value": "infra"}, {"name": "public", "value": ""}],
    "contents": [
        {
            "type": "chapter",
            "id": 5,
            "name": "Setup",
            "slug": "setup",
            "url": "https://docs.example.com/books/operations/chapter/setup",
            "pages": [
                {"id": 12, "name": "Install", "slug": "install"},
                {"id": 14, "name": "Draft", "slug": "draft", "draft": True},
            ],
        },
        {"type": "chapter", "id": 6, "name": "Empty", "slug": "empty", "pages": []},
        {"type": "page", "id": 13, "name": "FAQ\nand more", "slug": "faq"},
    ],
}

BOOK_TEXT = """\
# Operations [ops]

Book 3: https://docs.example.com/books/operations

Tags: team=infra, public

- [Setup](https://docs.example.com/books/operations/chapter/setup) (chapter 5)
  - [Install](https://docs.example.com/link/12) (page 12)
- [Empty](https://docs.example.com/books/operations/chapter/empty) (chapter 6)
- [FAQ and more](https://docs.example.com/link/13) (page 13)
"""


@pytest.fixture
def fake_bookstack() -> TextFakeBookStack:
    return TextFakeBookStack()


@pytest.fixture
def library(fake_bookstack: TextFakeBookStack) -> TextFakeBookStack:
    """Book 3 (pages 12 and 13) is in the scope `book:3=read`; book 9 (page 90) is not."""
    fake_bookstack.add("GET", "/api/pages/12", page(12))
    fake_bookstack.add("GET", "/api/pages/90", page(90, book_id=9, name=SECRET))
    fake_bookstack.add("GET", "/api/pages/99", MISSING_PAGE, status=404)
    fake_bookstack.add("GET", "/api/books/3", BOOK)
    fake_bookstack.add("GET", "/api/books/9", {**BOOK, "id": 9, "name": SECRET})
    fake_bookstack.add("GET", "/api/books/99", MISSING_BOOK, status=404)
    return fake_bookstack


async def read(server: Any, uri: str) -> str:
    async with Client(server) as mcp:
        [content] = await mcp.read_resource(uri)
    return str(content.text)  # type: ignore[union-attr]


async def read_error(server: Any, uri: str) -> str:
    async with Client(server) as mcp:
        with pytest.raises(McpError) as caught:
            await mcp.read_resource(uri)
    return str(caught.value)


async def listed(server: Any) -> set[str]:
    async with Client(server) as mcp:
        resources = await mcp.list_resources()
        templates = await mcp.list_resource_templates()
    return {str(r.uri) for r in resources} | {t.uri_template for t in templates}


# -- listing ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "settings",
    [
        {},
        {"toolsets": "core"},
        {"toolsets": "core,collab"},
        {"read_only": True},
        {"scope": "book:3=read"},
    ],
)
async def test_resources_are_listed_whenever_core_is_on(
    make_server: MakeServer, settings: dict[str, Any]
) -> None:
    assert await listed(make_server(tools=discover_tools(), **settings)) == URIS


async def test_resources_are_core_and_hidden_without_it(make_server: MakeServer) -> None:
    async with Client(make_server(tools=discover_tools())) as mcp:
        resources = await mcp.list_resources()
        templates = await mcp.list_resource_templates()
    for item in [*resources, *templates]:
        assert item.meta == {"fastmcp": {"tags": ["core"]}}
    assert await listed(make_server(tools=discover_tools(), toolsets="collab")) == set()


async def test_listing_describes_each_resource(make_server: MakeServer) -> None:
    async with Client(make_server(tools=[])) as mcp:
        [instance] = await mcp.list_resources()
        templates = {t.uri_template: t for t in await mcp.list_resource_templates()}
    assert instance.mime_type == "application/json"
    assert templates["bookstack://page/{page_id}"].mime_type == "text/markdown"
    assert templates["bookstack://book/{book_id}"].mime_type == "text/markdown"
    assert "read_page" in (templates["bookstack://page/{page_id}"].description or "")


# -- bookstack://page/{page_id} --------------------------------------------------------


async def test_page_is_its_markdown_with_a_footer(
    make_server: MakeServer, library: TextFakeBookStack
) -> None:
    text = await read(make_server(tools=[]), "bookstack://page/12")
    assert text == (
        f"# Page 12\n\nText of page 12.\n\n---\n\n"
        f"Page 12 in book 3: {LINK}/12, last updated {UPDATED}.\n"
    )
    assert SECRET not in text
    assert [r.url.path for r in library.requests] == ["/api/pages/12"]


async def test_cut_page_names_the_read_page_call_that_reads_on(
    make_server: MakeServer, fake_bookstack: TextFakeBookStack
) -> None:
    markdown = "".join(f"Paragraph {n}. " + "word " * 40 + "\n\n" for n in range(20))
    fake_bookstack.add("GET", "/api/pages/12", page(12, markdown=markdown))
    server = make_server(tools=[read_page], max_read_chars=1000)

    text = await read(server, "bookstack://page/12")
    body, footer = text.split("\n\n---\n\n")
    offset = int(footer.rsplit("offset=", 1)[1].rstrip(".\n"))
    async with Client(server) as mcp:
        rest = (await mcp.call_tool("read_page", {"page_id": 12, "offset": offset})).data
    assert rest is not None

    assert 900 <= offset <= 1000
    assert footer.endswith(
        f"The page is cut here, after {offset} of {len(markdown)} characters. A read_page "
        f"answer with an updated_at other than {UPDATED} means the page changed in between: "
        "read it again from offset 0. To read on, call read_page with page_id=12 and "
        f"offset={offset}.\n"
    )
    assert body == "# Page 12\n\n" + markdown[:offset].rstrip()
    assert rest.content == markdown[offset : offset + rest.returned_chars]


async def test_page_stays_whole_up_to_the_read_limit(
    make_server: MakeServer, fake_bookstack: TextFakeBookStack
) -> None:
    fake_bookstack.add("GET", "/api/pages/12", page(12, markdown="x" * 1000))
    text = await read(make_server(tools=[], max_read_chars=1000), "bookstack://page/12")
    assert "x" * 1000 in text
    assert "read_page" not in text


async def test_html_page_uses_the_markdown_export(
    make_server: MakeServer, fake_bookstack: TextFakeBookStack
) -> None:
    fake_bookstack.add(
        "GET", "/api/pages/12", page(12, name="Guide", markdown="", raw_html="<p>Hi</p>")
    )
    fake_bookstack.add_text(
        "GET", "/api/pages/12/export/markdown", "# Guide\n\nHi **there** {{@90}}\n"
    )
    text = await read(make_server(tools=[]), "bookstack://page/12")
    assert text.startswith("# Guide\n\nHi **there** {{@90}}\n\n---\n\n")
    assert text.endswith(f"\n\n{HTML_ANCHOR_NOTE}\n")
    assert SECRET not in text


async def test_html_page_without_export_permission_gives_the_source(
    make_server: MakeServer, fake_bookstack: TextFakeBookStack
) -> None:
    fake_bookstack.add("GET", "/api/pages/12", page(12, markdown="", raw_html="<p>Hi</p>"))
    fake_bookstack.add(
        "GET",
        "/api/pages/12/export/markdown",
        {"error": {"code": 403, "message": "You do not have permission to access this page."}},
        status=403,
    )
    text = await read(make_server(tools=[]), "bookstack://page/12")
    assert text.startswith("# Page 12\n\n<p>Hi</p>\n\n---\n\n")
    assert text.endswith(f"\n\n{EXPORT_DENIED_NOTE}\n")


async def test_html_page_with_a_too_large_export_gives_the_source(
    make_server: MakeServer, fake_bookstack: TextFakeBookStack, monkeypatch: pytest.MonkeyPatch
) -> None:
    export = "# Page 12\n\nHi\n"
    monkeypatch.setattr(read_page_module, "MAX_EXPORT_BYTES", len(export.encode()) - 1)
    fake_bookstack.add("GET", "/api/pages/12", page(12, markdown="", raw_html="<p>Hi</p>"))
    fake_bookstack.add_text("GET", "/api/pages/12/export/markdown", export)
    text = await read(make_server(tools=[]), "bookstack://page/12")
    assert text.startswith("# Page 12\n\n<p>Hi</p>\n\n---\n\n")
    assert text.endswith(f"\n\n{EXPORT_TOO_LARGE_NOTE}\n")


async def test_page_outside_the_scope_fails_like_a_missing_page(
    make_server: MakeServer, library: TextFakeBookStack
) -> None:
    missing = await read_error(make_server(tools=[]), "bookstack://page/99")
    server = make_server(tools=[], scope="book:3=read")
    outside = await read_error(server, "bookstack://page/90")

    assert outside == missing == await read_error(server, "bookstack://page/99")
    assert outside.startswith("BookStack error (HTTP 404): Page not found. Hint: ")
    assert SECRET not in outside
    assert "Text of page 12." in await read(server, "bookstack://page/12")
    assert "/api/pages/90/export/markdown" not in [r.url.path for r in library.requests]


@pytest.mark.parametrize("value", ["abc", "0", "-1", "1.5", "12x", "1" * 19])
async def test_page_id_must_be_a_positive_whole_number(
    make_server: MakeServer, library: TextFakeBookStack, value: str
) -> None:
    message = await read_error(make_server(tools=[]), f"bookstack://page/{value}")
    assert message == (
        "The page id in bookstack://page/{page_id} must be a whole number from 1 up, such as "
        "bookstack://page/12."
    )
    assert library.requests == []


# -- bookstack://book/{book_id} --------------------------------------------------------


async def test_book_is_a_nested_list_of_links(
    make_server: MakeServer, library: TextFakeBookStack
) -> None:
    assert await read(make_server(tools=[]), "bookstack://book/3") == BOOK_TEXT


async def test_empty_book_says_so(
    make_server: MakeServer, fake_bookstack: TextFakeBookStack
) -> None:
    fake_bookstack.add("GET", "/api/books/4", {"id": 4, "name": "New", "slug": "new"})
    assert await read(make_server(tools=[]), "bookstack://book/4") == (
        "# New\n\nBook 4: https://docs.example.com/books/new\n\n"
        "This book has no chapters or pages.\n"
    )


async def test_book_outside_the_scope_fails_like_a_missing_book(
    make_server: MakeServer, library: TextFakeBookStack
) -> None:
    missing = await read_error(make_server(tools=[]), "bookstack://book/99")
    server = make_server(tools=[], scope="book:3=read")
    outside = await read_error(server, "bookstack://book/9")

    assert outside == missing
    assert outside.startswith("BookStack error (HTTP 404): The requested resource could not")
    assert SECRET not in outside
    assert "/api/books/9" not in [r.url.path for r in library.requests]
    assert await read(server, "bookstack://book/3") == BOOK_TEXT


async def test_book_id_must_be_a_positive_whole_number(
    make_server: MakeServer, library: TextFakeBookStack
) -> None:
    message = await read_error(make_server(tools=[]), "bookstack://book/zero")
    assert message.startswith("The book id in bookstack://book/{book_id} must be a whole number")
    assert library.requests == []


# -- bookstack://instance --------------------------------------------------------------


async def test_instance_without_a_scope(make_server: MakeServer) -> None:
    info = json.loads(await read(make_server(tools=[]), "bookstack://instance"))
    assert info == {
        "version": "v26.09.2",
        "app_name": "BookStack",
        "base_url": "https://docs.example.com",
        "toolsets": ["core"],
        "read_only": False,
        "allow_delete": False,
        "scope": None,
        "server_version": __version__,
    }


async def test_instance_with_flags_and_a_scope(make_server: MakeServer) -> None:
    server = make_server(
        tools=[],
        version="v26.05.5",
        toolsets="files,core,collab",
        read_only=True,
        allow_delete=True,
        scope="shelf:7=write,book:3=read",
    )
    info = json.loads(await read(server, "bookstack://instance"))
    assert info["version"] == "v26.05.5"
    assert info["toolsets"] == ["core", "collab", "files"]
    assert (info["read_only"], info["allow_delete"]) == (True, True)
    # Ids and modes only, with read-only mode applied.
    assert info["scope"] == ["shelf:7=read", "book:3=read"]


# -- logging ---------------------------------------------------------------------------


async def test_one_log_line_per_read_without_the_uri_values(
    make_server: MakeServer, library: TextFakeBookStack, json_logs: Any
) -> None:
    server = make_server(tools=[], scope="book:3=read")
    await read(server, "bookstack://page/12")
    await read_error(server, "bookstack://page/90")

    lines = [r for r in json_logs() if r["msg"] == "resource read"]
    assert [(r["resource"], r["outcome"]) for r in lines] == [
        ("page", "ok"),
        ("page", "BookStackNotFound"),
    ]
    requests = [r for r in json_logs() if r.get("path") == "/api/pages/12"]
    assert requests and requests[0]["request_id"] == lines[0]["request_id"]
    assert SECRET not in json.dumps(json_logs())
