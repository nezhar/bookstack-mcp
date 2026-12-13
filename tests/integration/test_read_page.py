"""read_page against a real BookStack."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import httpx2
import pytest
from fastmcp import Client

from bookstack_mcp.client import BookStackClient
from bookstack_mcp.config import Settings
from bookstack_mcp.server import build_server
from bookstack_mcp.tools.read_page import (
    EXPORT_DENIED_NOTE,
    HTML_ANCHOR_NOTE,
    SECTION_FROM_SOURCE_NOTE,
    read_page,
)

from .conftest import BookStackInstance, Credentials, _expect, api

pytestmark = pytest.mark.integration

# No trailing newline: BookStack trims every request field (TrimStrings middleware).
MARKDOWN = "Lead paragraph.\n\n# Setup\n\nInstall it.\n\n## Linux\n\nUse apt.\n\n# Usage\n\nRun it."
HTML = (
    "<p>Lead &amp; paragraph.</p>"
    "<h2>Setup</h2><p>Install <strong>the tool</strong> first.</p>"
    "<h2>Usage</h2><p>Run it.</p>"
)


@asynccontextmanager
async def _mcp(bookstack: BookStackInstance, creds: Credentials) -> AsyncIterator[Client[Any]]:
    async with BookStackClient(bookstack.base_url, creds.token_id, creds.token_secret) as client:
        settings = Settings(
            url=bookstack.base_url,
            token_id=creds.token_id,
            token_secret=creds.token_secret,
            _env_file=None,
        )
        server = build_server(settings, client, await client.system(), tools=[read_page])
        async with Client(server) as mcp_client:
            yield mcp_client


@pytest.fixture
async def mcp(bookstack: BookStackInstance) -> AsyncIterator[Client[Any]]:
    async with _mcp(bookstack, bookstack.admin) as mcp_client:
        yield mcp_client


def create_page(admin_client: httpx2.Client, book_id: int, **fields: Any) -> dict[str, Any]:
    body = {"book_id": book_id, **fields}
    page: dict[str, Any] = _expect(api(admin_client, "POST", "/pages", json=body), 200)
    return page


async def read(mcp: Client[Any], **args: Any) -> dict[str, Any]:
    result = await mcp.call_tool("read_page", args)
    assert result.structured_content is not None
    return result.structured_content


async def test_markdown_page(
    mcp: Client[Any], admin_client: httpx2.Client, sandbox_book: int
) -> None:
    page = create_page(admin_client, sandbox_book, name="MD page", markdown=MARKDOWN)

    out = await read(mcp, page_id=page["id"])

    assert out["source_field"] == "markdown"
    assert out["content"] == MARKDOWN == page["markdown"]
    assert out["book_id"] == sandbox_book
    assert out["updated_at"] == page["updated_at"]
    assert out["url"].endswith(f"/link/{page['id']}")
    assert out["notes"] == []


async def test_html_page_markdown_view(
    mcp: Client[Any], admin_client: httpx2.Client, sandbox_book: int
) -> None:
    page = create_page(admin_client, sandbox_book, name="HTML page", html=HTML)

    out = await read(mcp, page_id=page["id"])

    assert (out["source_field"], out["content_format"]) == ("html", "markdown")
    assert not out["content"].startswith("# HTML page")
    assert "## Setup" in out["content"]
    assert "**the tool**" in out["content"]
    assert HTML_ANCHOR_NOTE in out["notes"]


async def test_html_page_without_export_permission_reads_the_source(
    bookstack: BookStackInstance, admin_client: httpx2.Client, sandbox_book: int
) -> None:
    # The viewer role can see pages but has no "Export content" permission.
    page = create_page(admin_client, sandbox_book, name="HTML page", html=HTML)
    stored = _expect(api(admin_client, "GET", f"/pages/{page['id']}"), 200)

    async with _mcp(bookstack, bookstack.viewer) as viewer:
        out = await read(viewer, page_id=page["id"])

    assert (out["source_field"], out["content_format"]) == ("html", "html")
    assert out["content"] == stored["raw_html"]
    assert out["notes"] == [EXPORT_DENIED_NOTE]


async def test_outline_offsets_point_at_headings(
    mcp: Client[Any], admin_client: httpx2.Client, sandbox_book: int
) -> None:
    md = create_page(admin_client, sandbox_book, name="MD", markdown=MARKDOWN)
    html = create_page(admin_client, sandbox_book, name="HTML", html=HTML)
    raw_html = _expect(api(admin_client, "GET", f"/pages/{html['id']}"), 200)["raw_html"]

    md_outline = (await read(mcp, page_id=md["id"], format="outline"))["outline"]
    html_outline = (await read(mcp, page_id=html["id"], format="outline"))["outline"]

    assert [h["text"] for h in md_outline] == ["Setup", "Linux", "Usage"]
    for heading in md_outline:
        assert MARKDOWN[heading["offset"] :].lstrip("#").startswith(" " + heading["text"])
    assert [h["text"] for h in html_outline] == ["Setup", "Usage"]
    for heading in html_outline:
        assert raw_html[heading["offset"] :].lower().startswith("<h2")
        assert heading["anchor"]


async def test_long_page_reads_in_three_chunks(
    mcp: Client[Any], admin_client: httpx2.Client, sandbox_book: int
) -> None:
    paragraph = "Lorem ipsum dolor sit amet, consectetur adipiscing elit. " * 3 + "\n\n"
    text = (paragraph * (50_000 // len(paragraph) + 1))[:50_000]
    page = create_page(admin_client, sandbox_book, name="Long", markdown=text)
    stored = _expect(api(admin_client, "GET", f"/pages/{page['id']}"), 200)["markdown"]

    parts: list[str] = []
    offset = 0
    while True:
        out = await read(mcp, page_id=page["id"], format="source", offset=offset)
        parts.append(out["content"])
        if not out["truncated"]:
            break
        offset = out["next_offset"]

    assert len(parts) == 3
    assert "".join(parts) == stored
    assert out["total_chars"] == len(stored)


async def test_grep_excerpts_appear_in_raw_html(
    mcp: Client[Any], admin_client: httpx2.Client, sandbox_book: int
) -> None:
    page = create_page(admin_client, sandbox_book, name="HTML", html=HTML)
    raw_html = _expect(api(admin_client, "GET", f"/pages/{page['id']}"), 200)["raw_html"]

    out = await read(mcp, page_id=page["id"], grep="the tool", context=20)

    assert out["grep"]["total"] == 1
    for match in out["grep"]["matches"]:
        assert match["excerpt"].strip("…") in raw_html
        assert raw_html[match["offset"] :].startswith(match["match"])


async def test_include_tag_survives_in_source(
    mcp: Client[Any], admin_client: httpx2.Client, sandbox_book: int
) -> None:
    target = create_page(admin_client, sandbox_book, name="Target", html=HTML)
    tag = f"{{{{@{target['id']}#bkmrk-setup}}}}"
    html_page = create_page(admin_client, sandbox_book, name="Includer", html=f"<p>{tag}</p>")
    md_page = create_page(admin_client, sandbox_book, name="MD includer", markdown=f"{tag}\n")

    html_out = await read(mcp, page_id=html_page["id"], format="source")
    html_view = await read(mcp, page_id=html_page["id"])
    md_out = await read(mcp, page_id=md_page["id"], format="source")
    md_view = await read(mcp, page_id=md_page["id"])

    assert tag in html_out["content"]
    # BookStack's markdown view of an HTML page converts the stored HTML, includes unresolved.
    assert html_view["notes"] == [HTML_ANCHOR_NOTE]
    assert tag in html_view["content"]
    assert "Setup" not in html_view["content"]
    assert tag in md_out["content"]
    assert tag in md_view["content"]


async def test_unknown_section_lists_headings(
    mcp: Client[Any], admin_client: httpx2.Client, sandbox_book: int
) -> None:
    page = create_page(admin_client, sandbox_book, name="MD", markdown=MARKDOWN)

    result = await mcp.call_tool(
        "read_page", {"page_id": page["id"], "section": "Missing"}, raise_on_error=False
    )

    assert result.is_error
    text = result.content[0].text  # type: ignore[union-attr]
    for heading in ("Setup", "Linux", "Usage"):
        assert repr(heading) in text


async def test_html_sections_when_the_markdown_view_has_other_headings(
    mcp: Client[Any], admin_client: httpx2.Client, sandbox_book: int
) -> None:
    # BookStack's markdown view writes the quoted heading as "> ### Note", which is no
    # heading, and drops the empty one: the view has fewer headings than the HTML.
    html = (
        "<h2>Install <strong>the tool</strong></h2><p>Run it.</p>"
        "<blockquote><h3>Note</h3><p>Quoted.</p></blockquote>"
        "<h2></h2>"
        "<h2>Note on upgrades</h2><p>Upgrade.</p>"
    )
    page = create_page(admin_client, sandbox_book, name="Quoted", html=html)
    view = await read(mcp, page_id=page["id"])
    assert "> ### Note" in view["content"]

    install = await read(mcp, page_id=page["id"], section="Install the tool")
    note = await read(mcp, page_id=page["id"], section="Note")
    upgrades = await read(mcp, page_id=page["id"], section="Note on upgrades")

    assert install["section"] == "Install the tool"
    assert install["content"].startswith("## Install **the tool**")
    assert "Quoted." in install["content"]
    assert "Upgrade." not in install["content"]
    assert note["section"] == "Note"
    assert note["notes"] == [SECTION_FROM_SOURCE_NOTE]
    assert note["content"].startswith("<h3")
    assert "Quoted." in note["content"]
    assert "Upgrade." not in note["content"]
    assert upgrades["content"].startswith("## Note on upgrades")
    assert upgrades["notes"] == [HTML_ANCHOR_NOTE]


async def test_repeated_html_section_is_never_taken_from_another_place(
    mcp: Client[Any], admin_client: httpx2.Client, sandbox_book: int
) -> None:
    # The first "Example" sits in a quote, so the markdown view has only the second one, and
    # the icons make the parent headings read differently there.
    html = (
        '<h2><img src="get.png" alt="GET"> /books</h2><p>List books.</p>'
        "<blockquote><h3>Example</h3><p>books example</p></blockquote>"
        '<h2><img src="get.png" alt="GET"> /pages</h2><p>List pages.</p>'
        "<h3>Example</h3><p>pages example</p>"
    )
    page = create_page(admin_client, sandbox_book, name="API", html=html)
    view = await read(mcp, page_id=page["id"])
    assert "> ### Example" in view["content"]

    books = await read(mcp, page_id=page["id"], section="/books > Example")
    pages = await read(mcp, page_id=page["id"], section="/pages > Example")

    assert books["notes"] == [SECTION_FROM_SOURCE_NOTE]
    assert "books example" in books["content"]
    assert "pages example" not in books["content"]
    assert "pages example" in pages["content"]
    assert "books example" not in pages["content"]


async def test_html_headings_the_view_writes_otherwise(
    mcp: Client[Any], admin_client: httpx2.Client, sandbox_book: int
) -> None:
    # The view writes "Usage #" as "Usage" and keeps only the first line of "Install<br>Linux".
    renamed = create_page(
        admin_client,
        sandbox_book,
        name="Renamed",
        html="<h2>Usage #</h2><p>hash usage</p><h2>Install<br>Linux</h2><p>linux install</p>"
        "<h2>Notes</h2><p>notes</p>",
    )
    usage = await read(mcp, page_id=renamed["id"], section="Usage #")
    linux = await read(mcp, page_id=renamed["id"], section="Linux")

    assert (usage["content_format"], usage["notes"]) == ("markdown", [HTML_ANCHOR_NOTE])
    assert usage["content"].startswith("## Usage")
    assert "hash usage" in usage["content"]
    assert "linux install" not in usage["content"]
    assert (linux["content_format"], linux["notes"]) == ("markdown", [HTML_ANCHOR_NOTE])
    assert linux["content"].startswith("## Install")
    assert "linux install" in linux["content"]
    assert "notes" not in linux["content"]


async def test_html_heading_is_never_paired_with_one_the_view_renames(
    mcp: Client[Any], admin_client: httpx2.Client, sandbox_book: int
) -> None:
    # The quoted and table headings are no headings in the view, where "Usage #" and
    # "Install<br>Linux" read as they do.
    page = create_page(
        admin_client,
        sandbox_book,
        name="Hidden",
        html="<h2>Install<br>Linux</h2><p>linux install</p>"
        "<table><tbody><tr><td><h2>Install</h2><p>cell install</p></td></tr></tbody></table>"
        "<h2>Notes</h2><p>notes</p><h2>Usage #</h2><p>hash usage</p>"
        "<blockquote><h2>Usage</h2><p>quoted usage</p></blockquote>",
    )
    for section, own, other in (
        ("Install", "cell install", "linux install"),
        ("Usage", "quoted usage", "hash usage"),
    ):
        out = await read(mcp, page_id=page["id"], section=section)
        assert out["notes"] == [SECTION_FROM_SOURCE_NOTE], section
        assert own in out["content"]
        assert other not in out["content"]


async def test_text_that_reads_as_a_heading_in_the_view_is_never_paired(
    mcp: Client[Any], admin_client: httpx2.Client, sandbox_book: int
) -> None:
    # The text after "x<br>" reads as a heading in the view, as the quoted one does not.
    page = create_page(
        admin_client,
        sandbox_book,
        name="Paragraph",
        html="<h2>Usage</h2><p>usage text</p><p>x<br> ## Setup</p><p>more usage</p>"
        "<blockquote><h2>Setup</h2><p>quoted setup</p></blockquote>",
    )
    usage = await read(mcp, page_id=page["id"], section="Usage")
    setup = await read(mcp, page_id=page["id"], section="Setup")

    assert usage["notes"] == setup["notes"] == [SECTION_FROM_SOURCE_NOTE]
    assert "more usage" in usage["content"]
    assert "quoted setup" in setup["content"]
    assert "more usage" not in setup["content"]


async def test_heading_with_a_blank_first_line_still_ends_a_section(
    mcp: Client[Any], admin_client: httpx2.Client, sandbox_book: int
) -> None:
    # The quoted heading is no heading in the view, so its section there runs on to "End".
    page = create_page(
        admin_client,
        sandbox_book,
        name="Blank line",
        html="<h2>Setup</h2><p>setup text</p><blockquote><h2><br>Usage</h2><p>usage text</p>"
        "</blockquote><h2>End</h2><p>end text</p>",
    )
    out = await read(mcp, page_id=page["id"], section="Setup")

    assert out["notes"] == [SECTION_FROM_SOURCE_NOTE]
    assert "setup text" in out["content"]
    assert "usage text" not in out["content"]


async def test_code_that_may_end_its_fence_early_is_read_from_the_html(
    mcp: Client[Any], admin_client: httpx2.Client, sandbox_book: int
) -> None:
    # BookStack 26.05 fences this code in three backticks, so the fence ends at its second line
    # and "# Install" reads as a heading in the view.
    page = create_page(
        admin_client,
        sandbox_book,
        name="Fence",
        html="<h2>Readme</h2><pre><code>a\n```\n# Install\n</code></pre><p>readme text</p>"
        "<blockquote><h1>Install</h1><p>quoted install</p></blockquote>",
    )
    readme = await read(mcp, page_id=page["id"], section="Readme")
    install = await read(mcp, page_id=page["id"], section="Install")

    assert readme["notes"] == install["notes"] == [SECTION_FROM_SOURCE_NOTE]
    assert "readme text" in readme["content"]
    assert "quoted install" in install["content"]
    assert "readme text" not in install["content"]


@pytest.mark.parametrize(
    ("html", "own", "other"),
    [
        # BookStack 26.05 leaves "```" in text as it is, so it opens a fence that the code
        # below closes, and the code's "## Install" reads as a heading.
        (
            "<h1>Guide</h1><p>```</p><h2>Install</h2><p>real install text</p>"
            "<pre><code>## Install\nfake from sample</code></pre>",
            "real install text",
            "```",
        ),
        # A carriage return ends a line of code in the view.
        (
            "<h2>Readme</h2><pre><code>a&#13;```&#13;# Install&#13;</code></pre>"
            "<p>readme text</p><blockquote><h1>Install</h1><p>quoted install</p></blockquote>",
            "quoted install",
            "readme text",
        ),
    ],
)
async def test_page_whose_view_may_open_or_end_a_fence_is_read_from_the_html(
    mcp: Client[Any],
    admin_client: httpx2.Client,
    sandbox_book: int,
    html: str,
    own: str,
    other: str,
) -> None:
    page = create_page(admin_client, sandbox_book, name="Fence text", html=html)
    out = await read(mcp, page_id=page["id"], section="Install")

    assert out["notes"] == [SECTION_FROM_SOURCE_NOTE]
    assert own in out["content"]
    assert other not in out["content"]


async def test_name_only_code_gives_the_view_is_an_unknown_section(
    mcp: Client[Any], admin_client: httpx2.Client, sandbox_book: int
) -> None:
    # BookStack 26.05 ends the code's fence at its second line, so "# Install" reads as a
    # heading in the view only.
    page = create_page(
        admin_client,
        sandbox_book,
        name="Code name",
        html="<h2>Readme</h2><pre><code>a\n```\n# Install\nfake</code></pre><p>readme text</p>",
    )

    result = await mcp.call_tool(
        "read_page", {"page_id": page["id"], "section": "Install"}, raise_on_error=False
    )

    assert result.is_error
    assert "'Readme'" in result.content[0].text  # type: ignore[union-attr]
