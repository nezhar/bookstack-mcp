"""append_to_page against a real BookStack: where the content lands and what is stored."""

from __future__ import annotations

import asyncio
import re
from collections.abc import AsyncIterator, Callable
from html import unescape
from typing import Any

import httpx2
import pytest
from fastmcp import Client, FastMCP

from bookstack_mcp.client import BookStackClient
from bookstack_mcp.client.version import Features
from bookstack_mcp.config import Settings
from bookstack_mcp.editing.outline import TableRows
from bookstack_mcp.server import build_server
from bookstack_mcp.tools.append_to_page import DEFAULT_CHANGELOG, append_to_page

from .conftest import BookStackInstance, _expect, api
from .test_create_page import _has_changelog, _revision_summary, _version

pytestmark = pytest.mark.integration

OUTLINE_PAGE = (
    "# Guide\n\nIntro.\n\n## Setup\n\nInstall.\n\n### Linux\n\nUse apt.\n\n## Usage\n\nRun it.\n"
)


@pytest.fixture
async def server(bookstack: BookStackInstance) -> AsyncIterator[FastMCP[Any]]:
    creds = bookstack.admin
    settings = Settings(
        url=bookstack.base_url,
        token_id=creds.token_id,
        token_secret=creds.token_secret,
        _env_file=None,
    )
    async with BookStackClient(bookstack.base_url, creds.token_id, creds.token_secret) as client:
        system = await client.system()
        yield build_server(settings, client, system, tools=[append_to_page])


def create_page(admin_client: httpx2.Client, book_id: int, **content: str) -> dict[str, Any]:
    body = {"book_id": book_id, "name": "Append target", **content}
    page: dict[str, Any] = _expect(api(admin_client, "POST", "/pages", json=body), 200)
    return page


def read_page(admin_client: httpx2.Client, page_id: int) -> dict[str, Any]:
    page: dict[str, Any] = _expect(api(admin_client, "GET", f"/pages/{page_id}"), 200)
    return page


async def append(server: FastMCP[Any], **args: Any) -> Any:
    async with Client(server) as mcp:
        return await mcp.call_tool("append_to_page", args, raise_on_error=False)


async def test_append_to_the_end_of_a_markdown_page(
    server: FastMCP[Any], admin_client: httpx2.Client, sandbox_book: int
) -> None:
    page = create_page(admin_client, sandbox_book, markdown="# Title\n\nHello.\n")
    before = read_page(admin_client, page["id"])

    result = await append(
        server,
        page_id=page["id"],
        content="Appended **line**.",
        expected_updated_at=before["updated_at"],
    )

    assert not result.is_error, result.content
    data = result.structured_content
    assert data["verified"] is True
    assert data["position"] == "end"
    assert data["revision_count"] == before["revision_count"] + 1
    after = read_page(admin_client, page["id"])
    assert after["markdown"].rstrip().endswith("Hello.\n\nAppended **line**.")
    assert after["revision_count"] == before["revision_count"] + 1


async def test_section_end_lands_after_the_subsection(
    server: FastMCP[Any], admin_client: httpx2.Client, sandbox_book: int
) -> None:
    page = create_page(admin_client, sandbox_book, markdown=OUTLINE_PAGE)

    result = await append(
        server,
        page_id=page["id"],
        content="Windows: use the installer.",
        position="section_end",
        section="Setup",
    )

    assert not result.is_error, result.content
    assert result.structured_content["verified"] is True
    stored = read_page(admin_client, page["id"])["markdown"]
    assert "Use apt.\n\nWindows: use the installer.\n\n## Usage" in stored


async def test_after_heading_lands_right_below_the_heading(
    server: FastMCP[Any], admin_client: httpx2.Client, sandbox_book: int
) -> None:
    page = create_page(admin_client, sandbox_book, markdown=OUTLINE_PAGE)

    result = await append(
        server,
        page_id=page["id"],
        content="Read this first.",
        position="after_heading",
        section="Setup",
    )

    assert not result.is_error, result.content
    assert result.structured_content["verified"] is True
    stored = read_page(admin_client, page["id"])["markdown"]
    assert "## Setup\n\nRead this first.\n\nInstall." in stored


def block_texts(html: str) -> list[str]:
    """The text of each heading, paragraph and list item in the HTML, in order."""
    blocks = re.findall(r"<(h[1-6]|p|li)\b[^>]*>(.*?)</\1>", html, re.DOTALL)
    return [" ".join(unescape(re.sub(r"<[^>]*>", " ", body)).split()) for _, body in blocks]


@pytest.mark.parametrize("separator", [None, "\n"])
async def test_after_heading_keeps_text_right_below_the_heading_apart(
    server: FastMCP[Any], admin_client: httpx2.Client, sandbox_book: int, separator: str | None
) -> None:
    page = create_page(admin_client, sandbox_book, markdown="## Setup\nInstall it.\n\n## Usage\n")
    args = {} if separator is None else {"separator": separator}

    result = await append(
        server,
        page_id=page["id"],
        content="Read this first.",
        position="after_heading",
        section="Setup",
        **args,
    )

    assert not result.is_error, result.content
    assert result.structured_content["verified"] is True
    stored = read_page(admin_client, page["id"])
    assert block_texts(stored["html"]) == [
        "Setup",
        "Read this first.",
        "Install it.",
        "Usage",
    ]


async def test_after_heading_refuses_a_separator_that_would_join_the_heading(
    server: FastMCP[Any], admin_client: httpx2.Client, sandbox_book: int
) -> None:
    page = create_page(admin_client, sandbox_book, markdown="## Setup\nInstall it.\n")
    before = read_page(admin_client, page["id"])

    result = await append(
        server,
        page_id=page["id"],
        content="Read this first.",
        position="after_heading",
        section="Setup",
        separator=" ",
    )

    assert result.is_error
    assert "line break" in result.content[0].text
    assert read_page(admin_client, page["id"])["updated_at"] == before["updated_at"]


ALL_TABLE_RULES: tuple[TableRows, ...] = ("pipe", "contained", "no_block")


@pytest.mark.parametrize(
    ("markdown", "content", "html", "joined"),
    [
        (
            "Steps:\n\n- one\n- two\n",
            "- three",
            "<ul><li>one</li><li>two</li><li>three</li></ul>",
            ALL_TABLE_RULES,
        ),
        (
            "1. one\n2. two\n",
            "3. three",
            "<ol><li>one</li><li>two</li><li>three</li></ol>",
            ALL_TABLE_RULES,
        ),
        (
            "| a | b |\n|---|---|\n| 1 | 2 |\n",
            "| 3 | 4 |",
            "<table><thead><tr><th>a</th><th>b</th></tr></thead>"
            "<tbody><tr><td>1</td><td>2</td></tr><tr><td>3</td><td>4</td></tr></tbody></table>",
            ALL_TABLE_RULES,
        ),
        # From BookStack 26.12 an item ends the table before it, pipe or not, and goes on
        # with the list in the item. Before, the line would be a row ("- b" and "c"), so it
        # takes a blank line to stay an item.
        (
            "- a\n  | x | y |\n  |---|---|\n",
            "  - b | c",
            "<table><thead><tr><th>x</th><th>y</th></tr></thead></table>"
            "<ul><li>b | c</li></ul></li></ul>",
            ("no_block",),
        ),
    ],
)
async def test_an_item_or_row_goes_on_with_the_list_or_table_it_follows(
    server: FastMCP[Any],
    admin_client: httpx2.Client,
    sandbox_book: int,
    markdown: str,
    content: str,
    html: str,
    joined: tuple[TableRows, ...],
) -> None:
    page = create_page(admin_client, sandbox_book, markdown=markdown)

    result = await append(server, page_id=page["id"], content=content)

    assert not result.is_error, result.content
    assert result.structured_content["verified"] is True
    stored = read_page(admin_client, page["id"])
    tables = Features.from_version(_version(admin_client)).markdown.tables
    separator = "\n" if tables in joined else "\n\n"
    assert stored["markdown"] == markdown.rstrip("\n") + separator + content
    # One tight list (no paragraph in the items), one table with the new row, or the item in
    # a list after the table.
    rendered = re.sub(r"\s*\n\s*", "", re.sub(r'\s(?:id|start)="[^"]*"', "", stored["html"]))
    assert html in rendered, rendered


async def test_content_for_a_heading_in_a_list_item_stays_in_the_item(
    server: FastMCP[Any], admin_client: httpx2.Client, sandbox_book: int
) -> None:
    markdown = "1. ## Install\n\n   Existing instructions.\n2. ## Usage\n\n   Run it.\n"
    page = create_page(admin_client, sandbox_book, markdown=markdown)

    for content, position in (("Read this first.", "after_heading"), ("Restart.", "section_end")):
        result = await append(
            server, page_id=page["id"], content=content, position=position, section="Install"
        )
        assert not result.is_error, result.content
        assert result.structured_content["verified"] is True

    # BookStack renders one list, the new paragraphs inside the first item.
    stored = read_page(admin_client, page["id"])["html"]
    assert stored.count("<ol") == 1
    items = [
        " ".join(re.sub(r"<[^>]*>", " ", item).split())
        for item in re.findall(r"<li\b[^>]*>(.*?)</li>", stored, re.DOTALL)
    ]
    assert items == ["Install Read this first. Existing instructions. Restart.", "Usage Run it."]


@pytest.mark.parametrize(
    ("markdown", "position", "expected"),
    [
        (
            "- ## Install\n\n  Existing instructions.\n",
            "section_end",
            ["Install Existing instructions. Restart."],
        ),
        ("- a\n- ## Install\n", "after_heading", ["a", "Install Restart."]),
    ],
)
async def test_content_for_the_last_list_item_of_a_page_stays_in_it(
    server: FastMCP[Any],
    admin_client: httpx2.Client,
    sandbox_book: int,
    markdown: str,
    position: str,
    expected: list[str],
) -> None:
    page = create_page(admin_client, sandbox_book, markdown=markdown)
    # BookStack stores the markdown trimmed: the page ends right after the last item.
    assert read_page(admin_client, page["id"])["markdown"] == markdown.rstrip("\n")

    result = await append(
        server, page_id=page["id"], content="Restart.", position=position, section="Install"
    )

    assert not result.is_error, result.content
    assert result.structured_content["verified"] is True
    stored = read_page(admin_client, page["id"])["html"]
    assert stored.count("<ul") == 1
    items = [
        " ".join(re.sub(r"<[^>]*>", " ", item).split())
        for item in re.findall(r"<li\b[^>]*>(.*?)</li>", stored, re.DOTALL)
    ]
    assert items == expected


async def test_plain_text_on_an_html_page_arrives_as_a_paragraph(
    server: FastMCP[Any], admin_client: httpx2.Client, sandbox_book: int
) -> None:
    page = create_page(admin_client, sandbox_book, html="<h2>Notes</h2>\n<p>First.</p>")

    result = await append(server, page_id=page["id"], content="Second & last.")

    assert not result.is_error, result.content
    data = result.structured_content
    assert data["source_field"] == "html"
    assert data["verified"] is True
    stored = read_page(admin_client, page["id"])["raw_html"]
    assert re.search(r"<p[^>]*>Second &amp; last\.</p>", stored), stored
    assert stored.index("First.") < stored.index("Second &amp; last.")


async def test_unknown_section_lists_the_headings(
    server: FastMCP[Any], admin_client: httpx2.Client, sandbox_book: int
) -> None:
    page = create_page(admin_client, sandbox_book, markdown=OUTLINE_PAGE)
    before = read_page(admin_client, page["id"])

    result = await append(
        server, page_id=page["id"], content="x", position="section_end", section="Deploy"
    )

    assert result.is_error
    message = result.content[0].text
    assert all(f"'{h}'" in message for h in ("Guide", "Setup", "Linux", "Usage"))
    assert 'format="outline"' in message
    after = read_page(admin_client, page["id"])
    assert after["updated_at"] == before["updated_at"]
    assert after["markdown"] == before["markdown"]


async def test_dry_run_writes_nothing(
    server: FastMCP[Any], admin_client: httpx2.Client, sandbox_book: int
) -> None:
    page = create_page(admin_client, sandbox_book, markdown="Some text.")
    before = read_page(admin_client, page["id"])

    result = await append(server, page_id=page["id"], content="More text.", dry_run=True)

    assert not result.is_error, result.content
    data = result.structured_content
    assert (data["dry_run"], data["written"]) == (True, False)
    assert "+More text." in data["diff"]
    after = read_page(admin_client, page["id"])
    assert after["updated_at"] == before["updated_at"]
    assert after["revision_count"] == before["revision_count"]
    assert after["markdown"] == "Some text."


@pytest.mark.parametrize("changelog", [None, "Added the Windows steps"])
async def test_changelog_is_the_revision_note(
    server: FastMCP[Any],
    admin_client: httpx2.Client,
    sandbox_book: int,
    tinker: Callable[[str], str],
    changelog: str | None,
) -> None:
    page = create_page(admin_client, sandbox_book, markdown="Linux steps.")
    args = {} if changelog is None else {"changelog": changelog}

    result = await append(server, page_id=page["id"], content="Windows steps.", **args)

    assert not result.is_error, result.content
    notes = result.structured_content["notes"]
    has_changelog = _has_changelog(admin_client)
    if has_changelog:
        assert _revision_summary(tinker, page["id"]) == (changelog or DEFAULT_CHANGELOG)
    if has_changelog or changelog is None:
        assert notes == []  # the default note goes unsaid where it cannot be sent
    else:
        [note] = notes
        assert note.startswith("changelog not sent")
    assert read_page(admin_client, page["id"])["markdown"] == "Linux steps.\n\nWindows steps."


async def test_page_changed_since_the_read_is_refused(
    server: FastMCP[Any], admin_client: httpx2.Client, sandbox_book: int
) -> None:
    page = create_page(admin_client, sandbox_book, markdown="The first text.")
    read = read_page(admin_client, page["id"])
    await asyncio.sleep(1.1)  # updated_at has whole seconds
    other = {"markdown": "Someone else's text."}
    _expect(api(admin_client, "PUT", f"/pages/{page['id']}", json=other), 200)
    changed = read_page(admin_client, page["id"])
    assert changed["updated_at"] != read["updated_at"]

    result = await append(
        server, page_id=page["id"], content="Appended.", expected_updated_at=read["updated_at"]
    )

    assert result.is_error
    message = result.content[0].text
    assert "changed since it was read" in message
    assert read["updated_at"] in message and changed["updated_at"] in message
    after = read_page(admin_client, page["id"])
    assert after["markdown"] == "Someone else's text."
    assert after["updated_at"] == changed["updated_at"]


HTML_SECTIONS = (
    "<h2>Setup</h2>\n<p>Install.</p>\n<h3>Linux</h3>\n<p>Use apt.</p>\n"
    "<h2>Usage</h2>\n<p>Run it.</p>"
)


async def test_html_section_end_and_after_heading(
    server: FastMCP[Any], admin_client: httpx2.Client, sandbox_book: int
) -> None:
    page = create_page(admin_client, sandbox_book, html=HTML_SECTIONS)

    for position, section, content in (
        ("section_end", "Setup", "<p>Windows: use the installer.</p>"),
        ("after_heading", "Usage", "Read this first."),
    ):
        result = await append(
            server, page_id=page["id"], content=content, position=position, section=section
        )
        assert not result.is_error, result.content
        assert result.structured_content["verified"] is True

    stored = read_page(admin_client, page["id"])["raw_html"]
    assert block_texts(stored) == [
        "Setup",
        "Install.",
        "Linux",
        "Use apt.",
        "Windows: use the installer.",
        "Usage",
        "Read this first.",
        "Run it.",
    ]


async def test_html_section_end_stays_out_of_the_next_sections_wrapper(
    server: FastMCP[Any], admin_client: httpx2.Client, sandbox_book: int
) -> None:
    html = "<div><h2>A</h2><p>a</p></div>\n<div><h2>B</h2><p>b</p></div>"
    page = create_page(admin_client, sandbox_book, html=html)

    result = await append(
        server, page_id=page["id"], content="<p>x</p>", position="section_end", section="A"
    )

    assert not result.is_error, result.content
    assert result.structured_content["verified"] is True
    stored = read_page(admin_client, page["id"])["raw_html"]
    assert re.search(r"<p>a</p></div>\s*<p\b[^>]*>x</p>\s*<div\b[^>]*><h2\b[^>]*>B</h2>", stored), (
        stored
    )


async def test_appended_html_keeps_its_tags(
    server: FastMCP[Any], admin_client: httpx2.Client, sandbox_book: int
) -> None:
    page = create_page(admin_client, sandbox_book, html="<h2>Notes</h2>\n<p>First.</p>")
    content = '<ul><li>One</li><li><strong>Two</strong> &amp; <a href="#notes">back</a></li></ul>'

    result = await append(server, page_id=page["id"], content=content)

    assert not result.is_error, result.content
    data = result.structured_content
    assert (data["source_field"], data["verified"]) == ("html", True)
    stored = read_page(admin_client, page["id"])["raw_html"]
    link = r'<a href="#[^"]*">back</a>'
    assert re.search(
        rf"<ul\b[^>]*><li>One</li><li><strong>Two</strong> &amp; {link}</li></ul>", stored
    ), stored
    assert block_texts(stored) == ["Notes", "First.", "One", "Two & back"]
