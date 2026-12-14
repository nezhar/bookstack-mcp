"""read_page through MCP: formats, sections, grep, chunking and error mapping.

BookStack is faked here; what BookStack returns is proven in tests/integration.
"""

from __future__ import annotations

from typing import Any

import httpx2
import pytest
from fastmcp import Client

import bookstack_mcp.tools.read_page as read_page_module
from bookstack_mcp.tools.read_page import (
    EXPORT_DENIED_NOTE,
    EXPORT_TOO_LARGE_NOTE,
    HTML_ANCHOR_NOTE,
    SECTION_FROM_SOURCE_NOTE,
    read_page,
)

from .conftest import FakeBookStack, MakeServer

MARKDOWN = "Intro text\n\n# Setup\n\nInstall it.\n\n## Linux\n\nUse apt.\n\n# Usage\n\nRun it.\n"
RAW_HTML = (
    '<p id="bkmrk-a">Lead &amp; more</p>\n'
    '<h2 id="bkmrk-setup">Setup</h2>\n<p id="bkmrk-b">Install <strong>it</strong>.</p>\n'
    '<h2 id="bkmrk-usage">Usage</h2>\n<p id="bkmrk-c">{{@7#bkmrk-x}}</p>\n'
)
EXPORT = "# HTML page\n\nLead & more\n\n## Setup\n\nInstall **it**.\n\n## Usage\n\n{{@7#bkmrk-x}}\n"


class TextFakeBookStack(FakeBookStack):
    """Adds plain-text routes, for exports."""

    def __init__(self) -> None:
        super().__init__()
        self.texts: dict[tuple[str, str], str] = {}

    def add_text(self, method: str, path: str, body: str) -> None:
        self.texts[(method.upper(), path)] = body

    def handler(self, request: httpx2.Request) -> httpx2.Response:
        key = (request.method, request.url.path)
        if key in self.texts:
            self.requests.append(request)
            return httpx2.Response(
                200, text=self.texts[key], headers={"Content-Type": "text/plain; charset=utf-8"}
            )
        return super().handler(request)


@pytest.fixture
def fake_bookstack() -> TextFakeBookStack:
    return TextFakeBookStack()


def page(page_id: int, **fields: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "id": page_id,
        "name": "Page",
        "book_id": 3,
        "chapter_id": 0,
        "editor": "markdown",
        "markdown": "",
        "raw_html": "",
        "html": "<p>rendered</p>",
        "updated_at": "2026-10-01T10:00:00.000000Z",
        "revision_count": 4,
        "tags": [{"name": "team", "value": "ops", "order": 0}],
        "comments": {"active": [{"html": "<p>a comment</p>"}], "archived": []},
    }
    body.update(fields)
    return body


@pytest.fixture
def pages(fake_bookstack: TextFakeBookStack) -> TextFakeBookStack:
    fake_bookstack.add("GET", "/api/pages/1", page(1, name="MD page", markdown=MARKDOWN))
    fake_bookstack.add(
        "GET",
        "/api/pages/2",
        page(2, name="HTML page", editor="wysiwyg", raw_html=RAW_HTML, chapter_id=9),
    )
    fake_bookstack.add_text("GET", "/api/pages/2/export/markdown", EXPORT)
    return fake_bookstack


async def call(server: Any, **args: Any) -> dict[str, Any]:
    async with Client(server) as mcp:
        result = await mcp.call_tool("read_page", args)
    assert result.structured_content is not None
    return result.structured_content


async def test_markdown_page_metadata_and_content(make_server: MakeServer, pages: Any) -> None:
    out = await call(make_server(tools=[read_page]), page_id=1)
    assert out["page_id"] == 1
    assert out["name"] == "MD page"
    assert out["url"] == "https://docs.example.com/link/1"
    assert out["book_id"] == 3
    assert out["chapter_id"] is None
    assert out["tags"] == [{"name": "team", "value": "ops"}]
    assert out["editor"] == "markdown"
    assert out["source_field"] == "markdown"
    assert out["updated_at"] == "2026-10-01T10:00:00.000000Z"
    assert out["revision_count"] == 4
    assert out["content"] == MARKDOWN
    assert out["total_chars"] == out["returned_chars"] == len(MARKDOWN)
    assert out["offset"] == 0
    assert out["next_offset"] is None
    assert out["truncated"] is False
    assert out["notes"] == []
    assert "comment" not in str(out)
    assert [r.url.path for r in pages.requests] == ["/api/pages/1"]


async def test_html_page_markdown_view_uses_the_export(make_server: MakeServer, pages: Any) -> None:
    out = await call(make_server(tools=[read_page]), page_id=2)
    assert out["source_field"] == "html"
    assert out["chapter_id"] == 9
    assert out["content"] == EXPORT.removeprefix("# HTML page\n\n")
    assert "{{@7#bkmrk-x}}" in out["content"]
    assert HTML_ANCHOR_NOTE in out["notes"]


async def test_html_page_without_export_permission_gets_the_source(
    make_server: MakeServer, pages: TextFakeBookStack
) -> None:
    del pages.texts[("GET", "/api/pages/2/export/markdown")]
    pages.add(
        "GET",
        "/api/pages/2/export/markdown",
        {"error": {"code": 403, "message": "You do not have permission to access this page."}},
        status=403,
    )
    out = await call(make_server(tools=[read_page]), page_id=2)
    assert out["content"] == RAW_HTML
    assert out["source_field"] == "html"
    assert out["notes"] == [EXPORT_DENIED_NOTE]
    section = await call(make_server(tools=[read_page]), page_id=2, section="Setup")
    assert section["content"].startswith('<h2 id="bkmrk-setup">Setup</h2>')
    assert "Usage" not in section["content"]


async def test_markdown_view_too_large_gets_the_source(
    make_server: MakeServer, pages: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The page, with its stored source, is already read; only the markdown view is too big.
    monkeypatch.setattr(read_page_module, "MAX_EXPORT_BYTES", len(EXPORT.encode()) - 1)
    out = await call(make_server(tools=[read_page]), page_id=2)
    assert out["content"] == RAW_HTML
    assert (out["source_field"], out["content_format"]) == ("html", "html")
    assert out["notes"] == [EXPORT_TOO_LARGE_NOTE]
    section = await call(make_server(tools=[read_page]), page_id=2, section="Setup")
    assert section["content"].startswith('<h2 id="bkmrk-setup">Setup</h2>')


async def test_source_returns_raw_html(make_server: MakeServer, pages: Any) -> None:
    out = await call(make_server(tools=[read_page]), page_id=2, format="source")
    assert out["content"] == RAW_HTML
    assert out["notes"] == []
    assert [r.url.path for r in pages.requests] == ["/api/pages/2"]


async def test_outline_has_source_offsets_and_no_content(
    make_server: MakeServer, pages: Any
) -> None:
    out = await call(make_server(tools=[read_page]), page_id=2, format="outline")
    assert out["content"] == ""
    assert [(h["level"], h["text"], h["anchor"]) for h in out["outline"]] == [
        (2, "Setup", "bkmrk-setup"),
        (2, "Usage", "bkmrk-usage"),
    ]
    for heading in out["outline"]:
        assert RAW_HTML[heading["offset"] :].startswith("<h2")


@pytest.mark.parametrize(("version", "outline"), [("v26.09.3", []), ("v26.12", ["B | C"])])
async def test_outline_reads_tables_as_the_version_does(
    make_server: MakeServer, fake_bookstack: TextFakeBookStack, version: str, outline: list[str]
) -> None:
    # From BookStack 26.12 a line that starts a block ends a table, even with a pipe.
    markdown = "x | y\n--- | ---\na | b\n# B | C\n"
    fake_bookstack.add("GET", "/api/pages/3", page(3, markdown=markdown))
    out = await call(make_server(tools=[read_page], version=version), page_id=3, format="outline")
    assert [h["text"] for h in out["outline"]] == outline


async def test_section_of_markdown(make_server: MakeServer, pages: Any) -> None:
    out = await call(make_server(tools=[read_page]), page_id=1, section="setup")
    assert out["section"] == "Setup"
    assert out["content"] == "# Setup\n\nInstall it.\n\n## Linux\n\nUse apt.\n\n"


async def test_section_of_html_markdown_view(make_server: MakeServer, pages: Any) -> None:
    out = await call(make_server(tools=[read_page]), page_id=2, section="Usage")
    assert out["content"] == "## Usage\n\n{{@7#bkmrk-x}}\n"


async def test_html_section_named_as_the_outline_lists_it(
    make_server: MakeServer, fake_bookstack: TextFakeBookStack
) -> None:
    raw_html = (
        "<h2>Install <strong>the tool</strong></h2>\n<p>Run it.</p>\n<h2>Usage</h2>\n<p>Use.</p>"
    )
    export = "# Tool page\n\n## Install **the tool**\n\nRun it.\n\n## Usage\n\nUse.\n"
    fake_bookstack.add(
        "GET", "/api/pages/5", page(5, name="Tool page", editor="wysiwyg", raw_html=raw_html)
    )
    fake_bookstack.add_text("GET", "/api/pages/5/export/markdown", export)
    server = make_server(tools=[read_page])
    outline = await call(server, page_id=5, format="outline")
    name = outline["outline"][0]["text"]
    assert name == "Install the tool"
    for args in ({}, {"format": "source"}, {"grep": "Run"}):
        out = await call(server, page_id=5, section=name, **args)
        assert out["section"] == "Install the tool"
    out = await call(server, page_id=5, section=name)
    assert out["content"] == "## Install **the tool**\n\nRun it.\n\n"


QUOTED_RAW_HTML = (
    "<h2>Install <strong>the tool</strong></h2>\n<p>Run it.</p>\n"
    "<blockquote><h3>Note</h3><p>Quoted.</p></blockquote>\n"
    "<h2></h2>\n"
    "<h2>Note on upgrades</h2>\n<p>Upgrade.</p>\n"
)
# BookStack's conversion: the quoted heading is no heading in markdown, the empty one is gone.
QUOTED_EXPORT = (
    "# Tool page\n\n## Install **the tool**\n\nRun it.\n\n> ### Note\n> \n> Quoted.\n\n"
    "## Note on upgrades\n\nUpgrade.\n"
)


@pytest.fixture
def quoted(fake_bookstack: TextFakeBookStack) -> TextFakeBookStack:
    fake_bookstack.add(
        "GET", "/api/pages/6", page(6, name="Tool page", editor="wysiwyg", raw_html=QUOTED_RAW_HTML)
    )
    fake_bookstack.add_text("GET", "/api/pages/6/export/markdown", QUOTED_EXPORT)
    return fake_bookstack


async def test_html_section_found_when_the_view_has_other_headings(
    make_server: MakeServer, quoted: TextFakeBookStack
) -> None:
    server = make_server(tools=[read_page])
    names = [h["text"] for h in (await call(server, page_id=6, format="outline"))["outline"]]
    assert names == ["Install the tool", "Note", "", "Note on upgrades"]

    install = await call(server, page_id=6, section="Install the tool")
    assert install["section"] == "Install the tool"
    assert (
        install["content"] == "## Install **the tool**\n\nRun it.\n\n> ### Note\n> \n> Quoted.\n\n"
    )
    upgrades = await call(server, page_id=6, section="Note on upgrades")
    assert upgrades["content"] == "## Note on upgrades\n\nUpgrade.\n"


async def test_html_section_that_is_no_heading_in_the_view_comes_from_the_source(
    make_server: MakeServer, quoted: TextFakeBookStack
) -> None:
    # "Note" is a heading of the stored HTML only: the view's "Note on upgrades" is another
    # section, so the stored HTML of the section is returned, and the result says so.
    out = await call(make_server(tools=[read_page]), page_id=6, section="Note")
    assert out["section"] == "Note"
    assert out["content"] == "<h3>Note</h3><p>Quoted.</p></blockquote>\n"
    assert out["source_field"] == "html"
    assert out["notes"] == [SECTION_FROM_SOURCE_NOTE]


async def test_unknown_html_section_lists_the_outline_names(
    make_server: MakeServer, quoted: TextFakeBookStack
) -> None:
    async with Client(make_server(tools=[read_page])) as mcp:
        result = await mcp.call_tool(
            "read_page", {"page_id": 6, "section": "Missing"}, raise_on_error=False
        )
    assert result.is_error
    text = result.content[0].text  # type: ignore[union-attr]
    assert "'Install the tool'" in text
    assert "**" not in text


async def test_section_of_outline(make_server: MakeServer, pages: Any) -> None:
    out = await call(make_server(tools=[read_page]), page_id=1, format="outline", section="Setup")
    assert [h["text"] for h in out["outline"]] == ["Setup", "Linux"]
    assert MARKDOWN[out["outline"][1]["offset"] :].startswith("## Linux")


async def test_unknown_section_lists_headings(make_server: MakeServer, pages: Any) -> None:
    async with Client(make_server(tools=[read_page])) as mcp:
        result = await mcp.call_tool(
            "read_page", {"page_id": 1, "section": "Nope"}, raise_on_error=False
        )
    assert result.is_error
    text = result.content[0].text  # type: ignore[union-attr]
    assert "'Setup'" in text and "'Linux'" in text and "'Usage'" in text


async def test_grep_excerpts_come_from_the_stored_source(
    make_server: MakeServer, pages: Any
) -> None:
    out = await call(make_server(tools=[read_page]), page_id=2, grep="install", context=5)
    assert out["content"] == ""
    assert out["grep"]["total"] == 1
    assert out["grep"]["truncated"] is False
    [match] = out["grep"]["matches"]
    assert match["match"] == "Install"
    assert RAW_HTML[match["offset"] :].startswith("Install <strong>")
    assert match["excerpt"].strip("…") in RAW_HTML
    assert [r.url.path for r in pages.requests] == ["/api/pages/2"]


async def test_grep_within_section_reports_absolute_offsets(
    make_server: MakeServer, pages: Any
) -> None:
    out = await call(
        make_server(tools=[read_page]), page_id=1, grep="it", section="Usage", case_sensitive=True
    )
    [match] = out["grep"]["matches"]
    assert MARKDOWN[match["offset"] :].startswith("it.\n")
    assert match["offset"] > MARKDOWN.index("# Usage")


async def test_grep_truncation(make_server: MakeServer, pages: Any) -> None:
    out = await call(make_server(tools=[read_page]), page_id=1, grep="t", max_matches=1)
    assert len(out["grep"]["matches"]) == 1
    assert out["grep"]["total"] > 1
    assert out["grep"]["truncated"] is True


async def test_chunks_join_exactly(make_server: MakeServer, fake_bookstack: Any) -> None:
    text = "".join(f"Paragraph {i} " + "x" * 80 + "\n\n" for i in range(60))
    fake_bookstack.add("GET", "/api/pages/5", page(5, markdown=text))
    server = make_server(tools=[read_page])
    parts, offset = [], 0
    while True:
        out = await call(server, page_id=5, offset=offset, max_chars=1000)
        parts.append(out["content"])
        assert out["total_chars"] == len(text)
        if not out["truncated"]:
            assert out["next_offset"] is None
            break
        assert f"offset={out['next_offset']}" in " ".join(out["notes"])
        offset = out["next_offset"]
    assert "".join(parts) == text
    assert len(parts) > 1


async def test_default_max_chars_comes_from_settings(
    make_server: MakeServer, fake_bookstack: Any
) -> None:
    fake_bookstack.add("GET", "/api/pages/5", page(5, markdown="y" * 3000))
    out = await call(make_server(tools=[read_page], max_read_chars=1000), page_id=5)
    assert out["returned_chars"] == 1000
    assert out["next_offset"] == 1000


async def test_offset_past_end_is_a_tool_error(make_server: MakeServer, pages: Any) -> None:
    async with Client(make_server(tools=[read_page])) as mcp:
        result = await mcp.call_tool(
            "read_page", {"page_id": 1, "offset": 10_000}, raise_on_error=False
        )
    assert result.is_error
    assert "offset must be between" in result.content[0].text  # type: ignore[union-attr]


async def test_missing_page_maps_to_tool_error(make_server: MakeServer, pages: Any) -> None:
    async with Client(make_server(tools=[read_page])) as mcp:
        result = await mcp.call_tool("read_page", {"page_id": 99}, raise_on_error=False)
    assert result.is_error
    assert "HTTP 404" in result.content[0].text  # type: ignore[union-attr]


@pytest.mark.parametrize(
    "args",
    [
        {"grep": ""},
        {"grep": "x" * 1001},
        {"max_chars": 100_001},
        {"format": "html"},
        {"max_matches": 51},
    ],
)
async def test_invalid_inputs_are_rejected(
    make_server: MakeServer, pages: Any, args: dict[str, Any]
) -> None:
    async with Client(make_server(tools=[read_page])) as mcp:
        result = await mcp.call_tool("read_page", {"page_id": 1, **args}, raise_on_error=False)
    assert result.is_error


async def test_read_page_is_read_only_and_visible_in_read_only_mode(
    make_server: MakeServer,
) -> None:
    async with Client(make_server(tools=[read_page], read_only=True)) as mcp:
        [listed] = [t for t in await mcp.list_tools() if t.name == "read_page"]
    assert listed.annotations is not None
    assert listed.annotations.read_only_hint is True


async def test_grep_description_says_to_leave_out_the_cut_marks(
    make_server: MakeServer, pages: Any
) -> None:
    server = make_server(tools=[read_page])
    out = await call(server, page_id=1, grep="Linux", context=5)
    [match] = out["grep"]["matches"]
    # Cut on both sides: the excerpt as given is not in the source, the text between is.
    assert match["excerpt"].startswith("…") and match["excerpt"].endswith("…")
    assert match["excerpt"] not in MARKDOWN
    assert match["excerpt"][1:-1] in MARKDOWN
    async with Client(server) as mcp:
        [listed] = await mcp.list_tools()
    grep_description = listed.input_schema["properties"]["grep"]["description"]
    assert "can be used as old_string" not in grep_description
    assert "between the '…' marks" in grep_description


async def test_chunks_say_to_compare_updated_at(
    make_server: MakeServer, fake_bookstack: Any
) -> None:
    # Each chunk, and an HTML page's metadata and markdown view, come from separate requests:
    # a save in between mixes two versions, which updated_at shows.
    fake_bookstack.add("GET", "/api/pages/5", page(5, markdown="y" * 3000))
    server = make_server(tools=[read_page])
    out = await call(server, page_id=5, max_chars=1000)
    [note] = out["notes"]
    assert "offset=1000" in note
    assert "updated_at" in note
    async with Client(server) as mcp:
        [listed] = await mcp.list_tools()
    description = " ".join((listed.description or "").split())
    assert "compare updated_at" in description
    assert "markdown view of an HTML page is read after its metadata" in description


async def test_result_says_which_format_the_content_is_in(
    make_server: MakeServer, pages: TextFakeBookStack, quoted: TextFakeBookStack
) -> None:
    server = make_server(tools=[read_page])
    cases = [
        ({"page_id": 1}, "markdown"),
        ({"page_id": 2}, "markdown"),
        ({"page_id": 2, "format": "source"}, "html"),
        ({"page_id": 2, "grep": "Install"}, "html"),
        ({"page_id": 6, "section": "Note"}, "html"),
    ]
    for args, expected in cases:
        assert (await call(server, **args))["content_format"] == expected, args

    # Without the "Export content" permission, an HTML page's markdown view is its HTML.
    del pages.texts[("GET", "/api/pages/2/export/markdown")]
    pages.add(
        "GET",
        "/api/pages/2/export/markdown",
        {"error": {"code": 403, "message": "You do not have permission to access this page."}},
        status=403,
    )
    out = await call(server, page_id=2)
    assert (out["format"], out["content_format"]) == ("markdown", "html")


# Two endpoints with an "Example" each; the first one's sits in a quote, so BookStack's markdown
# view has only the second. The parents' icons make them read differently in the view.
API_RAW_HTML = (
    '<h2><img src="get.png" alt="GET"> /books</h2><p>List books.</p>'
    "<blockquote><h3>Example</h3><p>books example</p></blockquote>"
    '<h2><img src="get.png" alt="GET"> /pages</h2><p>List pages.</p>'
    "<h3>Example</h3><p>pages example</p>"
)
API_EXPORT = (
    "# API\n\n## ![GET](get.png) /books\n\nList books.\n\n> ### Example\n> \n> books example\n\n"
    "## ![GET](get.png) /pages\n\nList pages.\n\n### Example\n\npages example"
)
# A collapsible block: its heading stays one in the view, but the next one does not.
DETAILS_RAW_HTML = (
    "<h2>List books</h2><details><summary>Show</summary><h3>Example</h3><p>books example</p>"
    "</details><h2>List pages</h2><h3>Example</h3><p>pages example</p>"
)
DETAILS_EXPORT = (
    "# Guide\n\n## List books\n\n<details><summary>Show</summary>\n\n### Example\n\n"
    "books example\n\n</details>## List pages\n\n### Example\n\npages example"
)


@pytest.fixture
def repeated(fake_bookstack: TextFakeBookStack) -> TextFakeBookStack:
    for page_id, name, raw_html, export in (
        (10, "API", API_RAW_HTML, API_EXPORT),
        (11, "Guide", DETAILS_RAW_HTML, DETAILS_EXPORT),
    ):
        fake_bookstack.add(
            "GET",
            f"/api/pages/{page_id}",
            page(page_id, name=name, editor="wysiwyg", raw_html=raw_html),
        )
        fake_bookstack.add_text("GET", f"/api/pages/{page_id}/export/markdown", export)
    return fake_bookstack


async def test_repeated_section_is_never_taken_from_another_place(
    make_server: MakeServer, repeated: TextFakeBookStack
) -> None:
    server = make_server(tools=[read_page])
    books = await call(server, page_id=10, section="/books > Example")
    pages = await call(server, page_id=10, section="/pages > Example")
    listed = await call(server, page_id=11, section="List books > Example")
    last = await call(server, page_id=11, section="List pages > Example")
    whole = await call(server, page_id=11, section="List books")

    assert books["content"] == "<h3>Example</h3><p>books example</p></blockquote>"
    assert (books["content_format"], books["notes"]) == ("html", [SECTION_FROM_SOURCE_NOTE])
    assert "pages example" in pages["content"]
    assert "books example" not in pages["content"]
    # The view's section would run on into "List pages": the stored HTML's is used instead.
    assert listed["content"] == "<h3>Example</h3><p>books example</p></details>"
    assert listed["notes"] == [SECTION_FROM_SOURCE_NOTE]
    assert whole["content_format"] == "html"
    assert "List pages" not in whole["content"]
    assert last["content"] == "### Example\n\npages example"
    assert (last["content_format"], last["notes"]) == ("markdown", [HTML_ANCHOR_NOTE])


async def _html_section(
    make_server: MakeServer, fake: TextFakeBookStack, raw_html: str, export: str, section: str
) -> dict[str, Any]:
    """read_page's ``section`` of an HTML page whose markdown view is ``export``."""
    fake.add("GET", "/api/pages/12", page(12, name="P", editor="wysiwyg", raw_html=raw_html))
    fake.add_text("GET", "/api/pages/12/export/markdown", "# P\n\n" + export)
    return await call(make_server(tools=[read_page]), page_id=12, section=section)


async def test_heading_matched_only_from_one_end_is_not_paired(
    make_server: MakeServer, fake_bookstack: TextFakeBookStack
) -> None:
    # The view's one "Install" can be the first stored one (matched from the start) or the
    # quoted last one (matched from the end): it is paired with neither.
    out = await _html_section(
        make_server,
        fake_bookstack,
        "<h1>Linux</h1><p>intro</p><h2>Install</h2><p>linux install</p><h1></h1>"
        "<blockquote><h2>Install</h2><p>quoted install</p></blockquote>",
        "# Linux\n\nintro\n\n## Install\n\nlinux install\n\n\n> ## Install\n> \n> quoted install",
        "> Install",
    )
    assert out["content"] == "<h2>Install</h2><p>quoted install</p></blockquote>"
    assert out["notes"] == [SECTION_FROM_SOURCE_NOTE]


@pytest.mark.parametrize(
    ("raw_html", "export", "section", "content"),
    [
        # The view drops a closing " #": "Usage #" reads "Usage" there, as the quoted one does.
        (
            "<h2>Usage #</h2><p>hash-usage text</p>"
            "<blockquote><h2>Usage</h2><p>quoted usage text</p></blockquote>",
            "## Usage #\n\nhash-usage text\n\n> ## Usage\n> \n> quoted usage text",
            "Usage",
            "<h2>Usage</h2><p>quoted usage text</p></blockquote>",
        ),
        # The view keeps only the first line of a heading with a line break in it.
        (
            "<h2>Install<br>Linux</h2><p>linux text</p><table><tbody><tr><td><h2>Install</h2>"
            "<p>cell install text</p></td></tr></tbody></table><h2>Other</h2><p>other text</p>",
            "## Install  \nLinux\n\nlinux text\n\n<table><tbody><tr><td>## Install\n\n"
            "cell install text\n\n</td></tr></tbody></table>\n\n## Other\n\nother text",
            "Install",
            "<h2>Install</h2><p>cell install text</p></td></tr></tbody></table>",
        ),
    ],
)
async def test_heading_the_view_renames_is_not_taken_for_another(
    make_server: MakeServer,
    fake_bookstack: TextFakeBookStack,
    raw_html: str,
    export: str,
    section: str,
    content: str,
) -> None:
    out = await _html_section(make_server, fake_bookstack, raw_html, export, section)
    assert out["content"] == content
    assert out["notes"] == [SECTION_FROM_SOURCE_NOTE]


async def test_renamed_heading_still_pairs_when_nothing_else_reads_the_same(
    make_server: MakeServer, fake_bookstack: TextFakeBookStack
) -> None:
    out = await _html_section(
        make_server,
        fake_bookstack,
        "<h2>Usage #</h2><p>usage text</p><h2>Install<br>Linux</h2><p>linux text</p>",
        "## Usage #\n\nusage text\n\n## Install  \nLinux\n\nlinux text",
        "Usage #",
    )
    assert out["content"] == "## Usage #\n\nusage text\n\n"
    assert out["notes"] == [HTML_ANCHOR_NOTE]


@pytest.mark.parametrize(
    ("raw_html", "export", "section", "content"),
    [
        # Text after a line break reads as a heading in the view, as the quoted one does not.
        (
            "<h2>Usage</h2><p>usage text</p><p>x<br> ## Setup</p><p>more usage</p>"
            "<blockquote><h2>Setup</h2><p>quoted setup</p></blockquote>",
            "## Usage\n\nusage text\n\nx  \n ## Setup\n\nmore usage\n\n"
            "> ## Setup\n> \n> quoted setup",
            "Setup",
            "<h2>Setup</h2><p>quoted setup</p></blockquote>",
        ),
        (
            "<h1>Usage</h1><p>usage text</p><p>Setup<br>===</p><p>more usage</p>"
            "<blockquote><h1>Setup</h1><p>quoted setup</p></blockquote>",
            "# Usage\n\nusage text\n\nSetup  \n===\n\nmore usage\n\n> # Setup\n> \n> quoted setup",
            "Setup",
            "<h1>Setup</h1><p>quoted setup</p></blockquote>",
        ),
        # The view's section would end at that text.
        (
            "<h2>Usage</h2><p>usage text</p><p>x<br> ## Setup</p><p>more usage</p>"
            "<blockquote><h2>Setup</h2><p>quoted setup</p></blockquote>",
            "## Usage\n\nusage text\n\nx  \n ## Setup\n\nmore usage\n\n"
            "> ## Setup\n> \n> quoted setup",
            "Usage",
            "<h2>Usage</h2><p>usage text</p><p>x<br> ## Setup</p><p>more usage</p><blockquote>",
        ),
    ],
)
async def test_text_that_reads_as_a_heading_in_the_view_is_no_heading(
    make_server: MakeServer,
    fake_bookstack: TextFakeBookStack,
    raw_html: str,
    export: str,
    section: str,
    content: str,
) -> None:
    out = await _html_section(make_server, fake_bookstack, raw_html, export, section)
    assert out["content"] == content
    assert out["notes"] == [SECTION_FROM_SOURCE_NOTE]


@pytest.mark.parametrize(
    ("raw_html", "export"),
    [
        (
            "<h2>Setup</h2><p>setup text</p><blockquote><h2><br>Usage</h2><p>usage text</p>"
            "</blockquote><h2>End</h2><p>end text</p>",
            "## Setup\n\nsetup text\n\n> ##   \n> Usage\n> \n> usage text\n\n## End\n\nend text",
        ),
        (
            "<h2>Setup</h2><p>setup text</p><blockquote><h2>&nbsp;<br>Usage</h2><p>usage text</p>"
            "</blockquote><h2>End</h2><p>end text</p>",
            "## Setup\n\nsetup text\n\n> ## \xa0  \n> Usage\n> \n> usage text\n\n"
            "## End\n\nend text",
        ),
    ],
)
async def test_heading_with_a_blank_first_line_still_ends_a_section(
    make_server: MakeServer, fake_bookstack: TextFakeBookStack, raw_html: str, export: str
) -> None:
    # The quoted heading is no heading in the view, so its section there runs on to "End".
    out = await _html_section(make_server, fake_bookstack, raw_html, export, "Setup")
    assert out["content"] == "<h2>Setup</h2><p>setup text</p><blockquote>"
    assert out["notes"] == [SECTION_FROM_SOURCE_NOTE]


@pytest.mark.parametrize(
    ("section", "content"),
    [
        ("Install", "<h1>Install</h1><p>quoted install</p></blockquote>"),
        (
            "Readme",
            "<h2>Readme</h2><pre><code>a\n```\n# Install\n</code></pre><p>readme text</p>"
            "<blockquote>",
        ),
    ],
)
async def test_code_that_ends_its_fence_early_is_no_heading(
    make_server: MakeServer, fake_bookstack: TextFakeBookStack, section: str, content: str
) -> None:
    # BookStack 26.05 fences this code in three backticks, so the fence ends at its second line
    # and "# Install" reads as a heading in the view.
    out = await _html_section(
        make_server,
        fake_bookstack,
        "<h2>Readme</h2><pre><code>a\n```\n# Install\n</code></pre><p>readme text</p>"
        "<blockquote><h1>Install</h1><p>quoted install</p></blockquote>",
        "## Readme\n\n```\na\n```\n# Install\n\n```\n\nreadme text\n\n"
        "> # Install\n> \n> quoted install",
        section,
    )
    assert out["content"] == content
    assert out["notes"] == [SECTION_FROM_SOURCE_NOTE]


@pytest.mark.parametrize(
    ("raw_html", "export", "content"),
    [
        # BookStack 26.05 leaves "```" in text as it is, so it opens a fence that the code
        # below closes, and the code's "## Install" reads as a heading.
        (
            "<h1>Guide</h1><p>```</p><h2>Install</h2><p>real install text</p>"
            "<pre><code>## Install\nfake from sample</code></pre>",
            "# Guide\n\n```\n\n## Install\n\nreal install text\n\n"
            "```\n## Install\nfake from sample\n```",
            "<h2>Install</h2><p>real install text</p>"
            "<pre><code>## Install\nfake from sample</code></pre>",
        ),
        # A carriage return ends a line of code in the view.
        (
            "<h2>Readme</h2><pre><code>a&#13;```&#13;# Install&#13;</code></pre>"
            "<p>readme text</p><blockquote><h1>Install</h1><p>quoted install</p></blockquote>",
            "## Readme\n\n```\na\r```\r# Install\r\n```\n\nreadme text\n\n"
            "> # Install\n> \n> quoted install",
            "<h1>Install</h1><p>quoted install</p></blockquote>",
        ),
        # The view writes the backticks of an entity.
        (
            "<h2>Readme</h2><pre><code>a\n&#96;&#96;&#96;\n# Install\n</code></pre>"
            "<p>readme text</p><blockquote><h1>Install</h1><p>quoted install</p></blockquote>",
            "## Readme\n\n```\na\n```\n# Install\n\n```\n\nreadme text\n\n"
            "> # Install\n> \n> quoted install",
            "<h1>Install</h1><p>quoted install</p></blockquote>",
        ),
    ],
)
async def test_page_whose_view_may_open_or_end_a_fence_is_read_from_the_html(
    make_server: MakeServer,
    fake_bookstack: TextFakeBookStack,
    raw_html: str,
    export: str,
    content: str,
) -> None:
    out = await _html_section(make_server, fake_bookstack, raw_html, export, "Install")
    assert out["content"] == content
    assert out["notes"] == [SECTION_FROM_SOURCE_NOTE]


async def test_fence_line_in_a_comment_does_not_count(
    make_server: MakeServer, fake_bookstack: TextFakeBookStack
) -> None:
    out = await _html_section(
        make_server,
        fake_bookstack,
        "<h2>Install</h2><p>install text</p><!-- see <pre>\n```\n</pre> -->"
        "<h2>Next</h2><p>next text</p>",
        "## Install\n\ninstall text\n\n## Next\n\nnext text",
        "Install",
    )
    assert out["content"] == "## Install\n\ninstall text\n\n"
    assert out["notes"] == [HTML_ANCHOR_NOTE]


async def test_name_only_code_gives_the_view_is_an_unknown_section(
    make_server: MakeServer, fake_bookstack: TextFakeBookStack
) -> None:
    # BookStack 26.05 ends the code's fence at its second line, so "# Install" reads as a
    # heading in the view only.
    fake_bookstack.add(
        "GET",
        "/api/pages/12",
        page(
            12,
            name="P",
            editor="wysiwyg",
            raw_html="<h2>Readme</h2><pre><code>a\n```\n# Install\nfake</code></pre>"
            "<p>readme text</p>",
        ),
    )
    fake_bookstack.add_text(
        "GET",
        "/api/pages/12/export/markdown",
        "# P\n\n## Readme\n\n```\na\n```\n# Install\nfake\n```\n\nreadme text",
    )
    async with Client(make_server(tools=[read_page])) as mcp:
        result = await mcp.call_tool(
            "read_page", {"page_id": 12, "section": "Install"}, raise_on_error=False
        )
    assert result.is_error
    text = result.content[0].text  # type: ignore[union-attr]
    assert "'Readme'" in text
