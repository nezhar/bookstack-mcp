"""update_page through MCP: request shape, input rules, guards and the result fields.

The fake stores what was PUT so the re-read sees it; what BookStack really stores is
proven by tests/integration/test_update_page.py.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from typing import Any

import httpx2
import pytest
from fastmcp import Client

from bookstack_mcp.client import BookStackClient
from bookstack_mcp.server import build_server
from bookstack_mcp.tools.update_page import update_page

from .conftest import BASE_URL, MakeServer, RegistryCheck, make_settings, system_info
from .test_edit_page import LATER, UPDATED, PageStore


class MetaPageStore(PageStore):
    """PageStore that also applies name, tags, moves and priority from a PUT."""

    def __init__(self) -> None:
        super().__init__()
        self.ignore_meta = False
        self.editor_after_put: str | None = None

    def handler(self, request: httpx2.Request) -> httpx2.Response:
        match = re.fullmatch(r"/api/pages/(\d+)", request.url.path)
        if (
            request.method == "PUT"
            and match is not None
            and int(match.group(1)) in self.pages
            and not self.ignore_meta
        ):
            page = self.pages[int(match.group(1))]
            body = json.loads(request.content)
            for key in ("name", "tags", "priority"):
                if key in body:
                    page[key] = body[key]
            if "book_id" in body:
                page["book_id"], page["chapter_id"] = body["book_id"], 0
            if "chapter_id" in body:
                page["chapter_id"] = body["chapter_id"]
            if self.editor_after_put is not None:
                page["editor"] = self.editor_after_put
        return super().handler(request)


@pytest.fixture
def fake_bookstack() -> MetaPageStore:
    return MetaPageStore()


def add_page(store: MetaPageStore, page_id: int, **fields: Any) -> dict[str, Any]:
    defaults: dict[str, Any] = {"book_id": 1, "chapter_id": 0, "priority": 2, "tags": []}
    return store.page(page_id, **(defaults | fields))


async def call(server: Any, **args: Any) -> Any:
    async with Client(server) as mcp:
        return await mcp.call_tool("update_page", args, raise_on_error=False)


async def test_rename_only_sends_name_and_changelog(
    make_server: MakeServer, fake_bookstack: MetaPageStore
) -> None:
    add_page(fake_bookstack, 7, markdown="text")
    result = await call(make_server(tools=[update_page]), page_id=7, name="New name")
    assert not result.is_error, result.content
    assert fake_bookstack.puts == [{"name": "New name", "changelog": "Updated via bookstack-mcp"}]
    assert [r.method for r in fake_bookstack.requests] == ["PUT", "GET"]
    data = result.structured_content
    assert data["changed"] == ["name"]
    assert data["name"] == "New name"
    assert (data["written"], data["verified"], data["dry_run"]) == (True, True, False)
    assert data["content"] is None
    assert data["location"] is None
    assert data["tags"] is None
    assert data["updated_at"] == LATER
    assert data["revision_count"] == 4
    assert data["url"] == "https://docs.example.com/link/7"


@pytest.mark.parametrize("markdown", [None, "New body."])
async def test_name_is_compared_as_bookstack_trims_it(
    make_server: MakeServer, fake_bookstack: MetaPageStore, markdown: str | None
) -> None:
    # BookStack strips whitespace and invisible characters such as U+FEFF from both ends.
    add_page(fake_bookstack, 7, markdown="Old body.")
    fake_bookstack.ignore_meta = True
    fake_bookstack.pages[7]["name"] = "New name"
    args = {} if markdown is None else {"markdown": markdown}
    result = await call(make_server(tools=[update_page]), page_id=7, name=" New name\ufeff", **args)
    assert not result.is_error, result.content
    data = result.structured_content
    assert (data["verified"], data["notes"]) == (True, [])


async def test_markdown_replacement_with_metadata_in_one_put(
    make_server: MakeServer, fake_bookstack: MetaPageStore
) -> None:
    add_page(fake_bookstack, 7, markdown="# Old\n\nOld body.")
    result = await call(
        make_server(tools=[update_page]),
        page_id=7,
        name="Renamed",
        markdown="# New\n\nNew body.",
        tags=[{"name": "status", "value": "draft"}],
        expected_updated_at=UPDATED,
        changelog="Rewrite",
    )
    assert not result.is_error, result.content
    assert fake_bookstack.puts == [
        {
            "name": "Renamed",
            "tags": [{"name": "status", "value": "draft"}],
            "markdown": "# New\n\nNew body.",
            "changelog": "Rewrite",
        }
    ]
    data = result.structured_content
    assert data["changed"] == ["name", "markdown", "tags"]
    assert data["verified"] is True
    assert data["name"] == "Renamed"
    assert data["tags"] == [{"name": "status", "value": "draft"}]
    assert data["content"]["source_field"] == "markdown"
    assert data["content"]["verified"] is True
    assert "@@" in data["content"]["diff"]
    assert not {"markdown", "html", "raw_html"} & data.keys()


async def test_html_page_takes_html(make_server: MakeServer, fake_bookstack: MetaPageStore) -> None:
    add_page(fake_bookstack, 8, raw_html="<p>Old</p>", editor="wysiwyg")
    result = await call(make_server(tools=[update_page]), page_id=8, html="<p>New text</p>")
    assert not result.is_error, result.content
    assert fake_bookstack.puts[0]["html"] == "<p>New text</p>"
    assert result.structured_content["verified"] is True


@pytest.mark.parametrize(
    ("stored", "args", "sent", "refusal"),
    [
        (
            {"markdown": "# Text"},
            {"html": "<p>Text</p>"},
            "html",
            "Page 7 is stored as markdown; sending html would convert it to an html page. Send "
            "markdown instead, or set allow_format_change=true to convert it.",
        ),
        (
            {"raw_html": "<p>Text</p>", "editor": "wysiwyg"},
            {"markdown": "Text here"},
            "markdown",
            "Page 7 is stored as html; sending markdown would convert it to a markdown page. "
            "Send html instead, or set allow_format_change=true to convert it.",
        ),
    ],
)
async def test_format_change_needs_the_flag(
    make_server: MakeServer,
    fake_bookstack: MetaPageStore,
    stored: dict[str, str],
    args: dict[str, str],
    sent: str,
    refusal: str,
) -> None:
    add_page(fake_bookstack, 7, **stored)
    result = await call(make_server(tools=[update_page]), page_id=7, **args)
    assert result.is_error
    assert result.content[0].text == refusal
    assert fake_bookstack.puts == []

    result = await call(
        make_server(tools=[update_page]), page_id=7, allow_format_change=True, **args
    )
    assert not result.is_error, result.content
    assert list(fake_bookstack.puts[0]) == [sent, "changelog"]
    data = result.structured_content
    assert data["content"]["source_field"] == sent
    assert data["verified"] is True
    assert any("converted" in n for n in data["notes"])


@pytest.mark.parametrize(
    ("stored", "args", "editor_after", "note"),
    [
        (
            {"raw_html": "<p>Some text</p>", "editor": "wysiwyg"},
            {"markdown": "Some text"},
            "markdown",
            "The page was converted from html to markdown. BookStack opens it in the markdown "
            "editor now.",
        ),
        (
            {"raw_html": "<p>Some text</p>", "editor": "wysiwyg"},
            {"markdown": "Some text"},
            None,
            "The page was converted from html to markdown. Its editor is still wysiwyg: the API "
            "user's role lacks the editor-change permission, so people will open the page in "
            "the wysiwyg editor.",
        ),
        (
            {"markdown": "Some text", "editor": "markdown"},
            {"html": "<p>Some text</p>"},
            "wysiwyg2024",
            "The page was converted from markdown to html. BookStack opens it in the "
            "wysiwyg2024 editor now.",
        ),
        (
            {"markdown": "Some text", "editor": "markdown"},
            {"html": "<p>Some text</p>"},
            None,
            "The page was converted from markdown to html. Its editor is still markdown: the "
            "API user's role lacks the editor-change permission, so people will open the page "
            "in the markdown editor.",
        ),
    ],
)
async def test_format_change_reports_the_stored_editor(
    make_server: MakeServer,
    fake_bookstack: MetaPageStore,
    stored: dict[str, str],
    args: dict[str, str],
    editor_after: str | None,
    note: str,
) -> None:
    add_page(fake_bookstack, 7, **stored)
    fake_bookstack.editor_after_put = editor_after
    result = await call(
        make_server(tools=[update_page]), page_id=7, allow_format_change=True, **args
    )
    assert not result.is_error, result.content
    data = result.structured_content
    assert data["notes"] == [note]
    assert data["editor"] == (editor_after or stored["editor"])


async def test_format_change_without_a_re_read_says_when_the_editor_changes(
    make_server: MakeServer, fake_bookstack: MetaPageStore
) -> None:
    add_page(fake_bookstack, 7, raw_html="<p>Some text</p>", editor="wysiwyg")
    server = make_server(tools=[update_page])
    result = await call(
        server, page_id=7, markdown="Some text", allow_format_change=True, dry_run=True
    )
    data = result.structured_content
    assert data["editor"] is None
    assert data["notes"] == [
        "Dry run: nothing was written.",
        "The page would be converted from html to markdown. Its editor only changes when the "
        "API user's role has the editor-change permission.",
    ]
    fake_bookstack.reads_fail_after_put = True
    result = await call(server, page_id=7, markdown="Some text", allow_format_change=True)
    data = result.structured_content
    assert data["editor"] is None
    assert data["notes"][-1] == (
        "The page was converted from html to markdown. Its editor only changes when the API "
        "user's role has the editor-change permission."
    )


async def test_shrink_is_refused_without_allow_shrink(
    make_server: MakeServer, fake_bookstack: MetaPageStore
) -> None:
    add_page(fake_bookstack, 7, markdown="x" * 100)
    result = await call(make_server(tools=[update_page]), page_id=7, markdown="short")
    assert result.is_error
    assert "from 100 to 5 characters" in result.content[0].text
    assert fake_bookstack.puts == []

    result = await call(
        make_server(tools=[update_page]), page_id=7, markdown="short", allow_shrink=True
    )
    assert not result.is_error
    assert fake_bookstack.puts[0]["markdown"] == "short"


async def test_format_change_needs_no_allow_shrink_for_the_same_text(
    make_server: MakeServer, fake_bookstack: MetaPageStore
) -> None:
    html = (
        '<h2 id="bkmrk-install">Install</h2>\n<p id="bkmrk-run-the-installer" class="callout">'
        '<a href="https://example.com/files/setup.exe">Run the installer</a> as '
        "<strong>administrator</strong>.</p>"
    )
    markdown = "## Install\n\nRun the installer as **administrator**."
    assert len(markdown) < len(html) / 2
    add_page(fake_bookstack, 7, raw_html=html, editor="wysiwyg")
    result = await call(
        make_server(tools=[update_page]), page_id=7, markdown=markdown, allow_format_change=True
    )
    assert not result.is_error, result.content
    assert fake_bookstack.puts[0]["markdown"] == markdown

    add_page(fake_bookstack, 8, raw_html=html, editor="wysiwyg")
    result = await call(
        make_server(tools=[update_page]), page_id=8, markdown="## Install", allow_format_change=True
    )
    assert result.is_error
    assert "text would shrink" in result.content[0].text


@pytest.mark.parametrize("markdown", [None, "new text"])
async def test_stale_page_is_refused(
    make_server: MakeServer, fake_bookstack: MetaPageStore, markdown: str | None
) -> None:
    add_page(fake_bookstack, 7, markdown="old text", updated_at=LATER)
    args: dict[str, Any] = {"name": "X"} if markdown is None else {"markdown": markdown}
    result = await call(
        make_server(tools=[update_page]), page_id=7, expected_updated_at=UPDATED, **args
    )
    assert result.is_error
    assert LATER in result.content[0].text and UPDATED in result.content[0].text
    assert fake_bookstack.puts == []


async def test_refusals_are_logged_as_warnings(
    make_server: MakeServer, fake_bookstack: MetaPageStore, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    add_page(fake_bookstack, 7, markdown="old text", updated_at=LATER)
    server = make_server(tools=[update_page])
    for args in (
        {"html": "<p>old text</p>"},
        {"markdown": "new text", "expected_updated_at": UPDATED},
        {"name": "X", "expected_updated_at": UPDATED},
    ):
        result = await call(server, page_id=7, **args)
        assert result.is_error
    errors = [r for r in caplog.records if "Error calling tool" in r.getMessage()]
    assert len(errors) == 3
    assert {r.levelno for r in errors} == {logging.WARNING}


async def test_parallel_renames_with_the_same_read_refuse_the_second() -> None:
    store = MetaPageStore()
    add_page(store, 7, markdown="text")

    async def slow(request: httpx2.Request) -> httpx2.Response:
        await asyncio.sleep(0.01)
        return store.handler(request)

    check = RegistryCheck(slow)
    async with BookStackClient(
        BASE_URL, "id", "secret", transport=httpx2.MockTransport(check)
    ) as client:
        server = build_server(make_settings(), client, system_info(), tools=[update_page])
        async with Client(server) as mcp:
            results = await asyncio.gather(
                *(
                    mcp.call_tool(
                        "update_page",
                        {"page_id": 7, "name": name, "expected_updated_at": UPDATED},
                        raise_on_error=False,
                    )
                    for name in ("First", "Second")
                )
            )
    assert sorted(r.is_error for r in results) == [False, True]
    [refused] = [r for r in results if r.is_error]
    assert "changed since it was read" in refused.content[0].text
    assert len(store.puts) == 1
    check.verify()
    assert [r.method for r in store.requests] == ["GET", "PUT", "GET", "GET"]


async def test_failed_re_read_after_a_rename_reports_the_write(
    make_server: MakeServer, fake_bookstack: MetaPageStore
) -> None:
    add_page(fake_bookstack, 7, markdown="text")
    fake_bookstack.reads_fail_after_put = True
    result = await call(make_server(tools=[update_page]), page_id=7, name="New name")
    assert not result.is_error, result.content
    data = result.structured_content
    assert (data["written"], data["verified"], data["dry_run"]) == (True, None, False)
    assert data["name"] == "New name"
    assert (data["updated_at"], data["revision_count"]) == (None, None)
    assert any("Read the page before retrying" in note for note in data["notes"])


async def test_failed_re_read_after_a_content_update_reports_the_write(
    make_server: MakeServer, fake_bookstack: MetaPageStore
) -> None:
    add_page(fake_bookstack, 7, markdown="Old body.")
    fake_bookstack.reads_fail_after_put = True
    result = await call(
        make_server(tools=[update_page]),
        page_id=7,
        markdown="New body.",
        tags=[{"name": "status", "value": "done"}],
    )
    assert not result.is_error, result.content
    data = result.structured_content
    assert (data["written"], data["verified"], data["dry_run"]) == (True, None, False)
    assert any("Read the page before retrying" in note for note in data["notes"])
    assert len(fake_bookstack.puts) == 1


@pytest.mark.parametrize(
    ("args", "name"),
    [
        # The name sent, not the one read before the write.
        ({"markdown": "New body.", "name": "New name"}, "New name"),
        ({"markdown": "New body."}, "Page 7"),
        ({"tags": [], "expected_updated_at": UPDATED}, "Page 7"),
        # Nothing was read before the write and no name was sent: the name is not known.
        ({"tags": []}, None),
        ({"priority": 1}, None),
    ],
)
async def test_failed_re_read_reports_the_name_sent_or_known(
    make_server: MakeServer, fake_bookstack: MetaPageStore, args: dict[str, Any], name: str | None
) -> None:
    add_page(fake_bookstack, 7, markdown="Old body.")
    fake_bookstack.reads_fail_after_put = True
    result = await call(make_server(tools=[update_page]), page_id=7, **args)
    assert not result.is_error, result.content
    data = result.structured_content
    assert (data["written"], data["verified"]) == (True, None)
    assert data["name"] == name


@pytest.mark.parametrize("args", [{"name": "New name"}, {"markdown": "New body."}])
async def test_failed_re_read_quotes_bookstack_without_the_hint(
    make_server: MakeServer, fake_bookstack: MetaPageStore, args: dict[str, str]
) -> None:
    # The hint for a 403 says to give the token's role a permission, but the same token
    # has just written the page: quote only BookStack's status and message.
    add_page(fake_bookstack, 7, markdown="Old body.")
    fake_bookstack.reads_fail_after_put = True
    result = await call(make_server(tools=[update_page]), page_id=7, **args)
    assert not result.is_error, result.content
    [note] = [n for n in result.structured_content["notes"] if "reading it back" in n]
    assert note == (
        "The page was written, but reading it back to verify failed (HTTP 403: No "
        "permission). Read the page before retrying: the change is most likely stored, and "
        "repeating it could apply it twice."
    )


@pytest.mark.parametrize(
    ("move", "location"),
    [
        ({"book_id": 5}, {"book_id": 5, "chapter_id": None}),
        ({"chapter_id": 9}, {"book_id": 1, "chapter_id": 9}),
    ],
)
async def test_move_reports_the_new_location(
    make_server: MakeServer,
    fake_bookstack: MetaPageStore,
    move: dict[str, int],
    location: dict[str, Any],
) -> None:
    add_page(fake_bookstack, 7, markdown="text", chapter_id=3)
    result = await call(make_server(tools=[update_page]), page_id=7, priority=4, **move)
    assert not result.is_error, result.content
    assert fake_bookstack.puts == [
        {**move, "priority": 4, "changelog": "Updated via bookstack-mcp"}
    ]
    data = result.structured_content
    assert data["location"] == location
    assert data["changed"] == [*move, "priority"]
    assert data["verified"] is True


async def test_empty_tag_list_clears_tags(
    make_server: MakeServer, fake_bookstack: MetaPageStore
) -> None:
    add_page(fake_bookstack, 7, markdown="text", tags=[{"name": "a", "value": "1"}])
    result = await call(make_server(tools=[update_page]), page_id=7, tags=[])
    assert fake_bookstack.puts[0]["tags"] == []
    assert result.structured_content["tags"] == []


async def test_stored_tags_are_reported_as_stored(
    make_server: MakeServer, fake_bookstack: MetaPageStore
) -> None:
    # The input limits on tags apply to what is sent, not to what is read back.
    stored = [{"name": "team", "value": "v" * 250}]
    add_page(fake_bookstack, 7, markdown="text", tags=stored)
    fake_bookstack.ignore_meta = True
    result = await call(
        make_server(tools=[update_page]), page_id=7, tags=[{"name": "team", "value": "ops"}]
    )
    assert not result.is_error, result.content
    data = result.structured_content
    assert data["tags"] == stored
    assert (data["written"], data["verified"]) == (True, False)


async def test_unstored_metadata_is_unverified(
    make_server: MakeServer, fake_bookstack: MetaPageStore
) -> None:
    add_page(fake_bookstack, 7, markdown="text")
    fake_bookstack.ignore_meta = True
    result = await call(
        make_server(tools=[update_page]),
        page_id=7,
        name="New",
        tags=[{"name": "t"}],
        chapter_id=9,
    )
    data = result.structured_content
    assert (data["written"], data["verified"]) == (True, False)
    notes = " ".join(data["notes"])
    assert "name:" in notes and "tags:" in notes and "chapter_id:" in notes


async def test_dry_run_writes_nothing(
    make_server: MakeServer, fake_bookstack: MetaPageStore
) -> None:
    add_page(fake_bookstack, 7, markdown="old text here")
    for args in ({"name": "New"}, {"markdown": "new text here", "tags": []}):
        result = await call(make_server(tools=[update_page]), page_id=7, dry_run=True, **args)
        assert not result.is_error, result.content
        data = result.structured_content
        assert (data["dry_run"], data["written"], data["verified"]) == (True, False, None)
        assert data["updated_at"] == UPDATED
        assert "Dry run: nothing was written." in data["notes"]
    assert fake_bookstack.puts == []
    assert {r.method for r in fake_bookstack.requests} == {"GET"}


@pytest.mark.parametrize("content", [{}, {"markdown": "new text"}])
async def test_changelog_is_not_sent_before_26_09(
    make_server: MakeServer, fake_bookstack: MetaPageStore, content: dict[str, str]
) -> None:
    add_page(fake_bookstack, 7, markdown="text")
    server = make_server(tools=[update_page], version="v26.05.5")
    result = await call(server, page_id=7, name="N", changelog="Renamed", **content)
    assert fake_bookstack.puts == [{"name": "N", **content}]
    assert any("changelog not sent" in n for n in result.structured_content["notes"])

    # The default revision note goes unsaid: there is nothing to tell.
    result = await call(server, page_id=7, name="M", **content)
    assert fake_bookstack.puts[-1] == {"name": "M", **content}
    assert result.structured_content["notes"] == []


@pytest.mark.parametrize("content", [{}, {"markdown": "new text"}])
async def test_changelog_note_says_when_the_version_is_not_known_yet(
    bookstack_client: BookStackClient,
    fake_bookstack: MetaPageStore,
    registry_check: RegistryCheck,
    content: dict[str, str],
) -> None:
    # What the server runs with until BookStack tells it its version.
    assumed = system_info("v26.05.0").model_copy(update={"version_assumed": True})
    registry_check.features = assumed.features
    add_page(fake_bookstack, 7, markdown="text")
    server = build_server(make_settings(), bookstack_client, assumed, tools=[update_page])
    result = await call(server, page_id=7, name="N", changelog="Renamed", **content)
    assert fake_bookstack.puts == [{"name": "N", **content}]
    assert result.structured_content["notes"] == [
        "changelog not sent: BookStack's version is not known yet (it did not tell it at "
        "startup), and only 26.09 or later accepts one."
    ]


@pytest.mark.parametrize(
    "args",
    [
        {},
        {"expected_updated_at": UPDATED, "dry_run": True},
        {"markdown": "a", "html": "<p>a</p>"},
        {"book_id": 1, "chapter_id": 2},
        {"name": ""},
        {"name": "x" * 256},
        # BookStack keeps 191 characters of a trimmed name and cuts the rest without an error.
        {"name": "x" * 192},
        {"name": "\u200b" + "x" * 192 + " "},
        # BookStack trims a name and would store an empty one.
        {"name": "   "},
        {"name": "\u200b"},
        {"name": "\ufeff\u00ad \u3000"},
    ],
)
async def test_invalid_input_is_refused_before_any_request(
    make_server: MakeServer, fake_bookstack: MetaPageStore, args: dict[str, Any]
) -> None:
    add_page(fake_bookstack, 7, markdown="text")
    result = await call(make_server(tools=[update_page]), page_id=7, **args)
    assert result.is_error
    assert fake_bookstack.requests == []


async def test_blank_name_is_refused_with_a_reason(
    make_server: MakeServer, fake_bookstack: MetaPageStore
) -> None:
    add_page(fake_bookstack, 7, markdown="text")
    result = await call(make_server(tools=[update_page]), page_id=7, name="\u200b ")
    assert result.is_error
    assert "page name must not be blank" in result.content[0].text
    assert fake_bookstack.requests == []


async def test_annotations_and_read_only_mode(make_server: MakeServer) -> None:
    async with Client(make_server(tools=[update_page])) as mcp:
        [listed] = await mcp.list_tools()
    assert listed.annotations is not None
    assert listed.annotations.read_only_hint is False
    assert listed.annotations.destructive_hint is False
    # Every field is set to the value given, so a repeated call leaves the page as it was.
    assert listed.annotations.idempotent_hint is True
    assert "deps" not in listed.input_schema["properties"]
    assert "replaces ALL" in listed.input_schema["properties"]["tags"]["description"]
    assert "REPLACES THE WHOLE TAG SET" in " ".join((listed.description or "").split())
    async with Client(make_server(tools=[update_page], read_only=True)) as mcp:
        assert await mcp.list_tools() == []
