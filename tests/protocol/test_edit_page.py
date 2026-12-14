"""edit_page through MCP: request shape, guards, error details and the result fields.

The fake below stores what was PUT so the re-read sees it, with the ids BookStack gives
plain paragraphs; what BookStack really stores is proven by
tests/integration/test_edit_page.py.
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
from bookstack_mcp.tools.edit_page import edit_page

from .conftest import (
    BASE_URL,
    FakeBookStack,
    MakeServer,
    RegistryCheck,
    make_settings,
    system_info,
)

UPDATED = "2026-10-01T10:00:00.000000Z"
LATER = "2026-10-02T10:00:00.000000Z"


class PageStore(FakeBookStack):
    """A fake that keeps pages: GET returns the current page, PUT updates it."""

    def __init__(self) -> None:
        super().__init__()
        self.pages: dict[int, dict[str, Any]] = {}
        self.puts: list[dict[str, Any]] = []
        self.ignore_puts = False
        self.markdown_as_html = False
        self.other_save_before_put: str | None = None
        self.reads_fail_after_put = False

    def page(self, page_id: int, **fields: Any) -> dict[str, Any]:
        page = {
            "id": page_id,
            "name": f"Page {page_id}",
            "markdown": "",
            "raw_html": "",
            "html": "",
            "editor": "markdown",
            "updated_at": UPDATED,
            "revision_count": 3,
        }
        page.update(fields)
        self.pages[page_id] = page
        return page

    def handler(self, request: httpx2.Request) -> httpx2.Response:
        match = re.fullmatch(r"/api/pages/(\d+)", request.url.path)
        if match is None or int(match.group(1)) not in self.pages:
            return super().handler(request)
        self.requests.append(request)
        page = self.pages[int(match.group(1))]
        if request.method == "GET" and self.reads_fail_after_put and self.puts:
            return httpx2.Response(403, json={"error": {"code": 403, "message": "No permission"}})
        if request.method == "PUT":
            body = json.loads(request.content)
            self.puts.append(body)
            if self.other_save_before_put is not None:  # someone else saves first
                page["markdown"] = self.other_save_before_put
                page["revision_count"] += 1
                self.other_save_before_put = None
            if not self.ignore_puts:
                if "markdown" in body and self.markdown_as_html:
                    page["markdown"] = ""
                    page["raw_html"] = f"<p>{body['markdown']}</p>"
                elif "markdown" in body:
                    page["markdown"] = body["markdown"]
                if "html" in body:
                    page["markdown"] = ""
                    page["raw_html"] = _with_ids(body["html"])
                page["updated_at"] = LATER
                page["revision_count"] += 1
        return httpx2.Response(200, json=page)


def _with_ids(html: str) -> str:
    """``html`` with the ids BookStack gives its plain paragraphs: ``bkmrk-`` and the text,
    lower case, numbered when taken."""
    taken: set[str] = set()

    def named(match: re.Match[str]) -> str:
        new = base = "bkmrk-" + "-".join(match[1].split()).lower()[:20]
        number = 0
        while new in taken:
            number += 1
            new = f"{base}-{number}"
        taken.add(new)
        return f'<p id="{new}">{match[1]}'

    return re.sub(r"<p>([^<]*)", named, html)


@pytest.fixture
def fake_bookstack() -> PageStore:
    return PageStore()


async def call(server: Any, **args: Any) -> Any:
    async with Client(server) as mcp:
        return await mcp.call_tool("edit_page", args, raise_on_error=False)


async def test_markdown_edit_writes_only_the_source_field(
    make_server: MakeServer, fake_bookstack: PageStore
) -> None:
    fake_bookstack.page(7, markdown="# Title\n\nHello world.\n")
    result = await call(
        make_server(tools=[edit_page]),
        page_id=7,
        edits=[{"old_string": "Hello world.", "new_string": "Hello there."}],
        expected_updated_at=UPDATED,
    )
    assert not result.is_error
    assert fake_bookstack.puts == [
        {
            "markdown": "# Title\n\nHello there.\n",
            "changelog": "Edited via bookstack-mcp: 1 change(s)",
        }
    ]
    data = result.structured_content
    assert data["verified"] is True
    assert data["written"] is True
    assert data["dry_run"] is False
    assert data["unverified_count"] == 0
    assert data["source_field"] == "markdown"
    assert (data["chars_before"], data["chars_after"], data["delta"]) == (22, 22, 0)
    assert data["updated_at"] == LATER
    assert data["revision_count"] == 4
    assert data["url"] == "https://docs.example.com/link/7"
    assert data["name"] == "Page 7"
    assert data["contexts"] == [
        {"index": 0, "occurrences_replaced": 1, "context": "# Title\n\nHello there.\n"}
    ]
    assert data["diff"] == "@@ -3 +3 @@\n-Hello world.\n+Hello there."
    assert not {"markdown", "html", "raw_html"} & data.keys()


async def test_html_page_is_written_as_html_and_verifies_despite_ids(
    make_server: MakeServer, fake_bookstack: PageStore
) -> None:
    fake_bookstack.page(8, raw_html="<p>One</p>\n<p>Two</p>", html="rendered", editor="wysiwyg")
    result = await call(
        make_server(tools=[edit_page]),
        page_id=8,
        edits=[{"old_string": "<p>Two</p>", "new_string": "<p>Deux</p>"}],
        changelog="Translate",
    )
    assert fake_bookstack.puts == [{"html": "<p>One</p>\n<p>Deux</p>", "changelog": "Translate"}]
    assert fake_bookstack.pages[8]["raw_html"] == (
        '<p id="bkmrk-one">One</p>\n<p id="bkmrk-deux">Deux</p>'
    )
    assert result.structured_content["source_field"] == "html"
    assert result.structured_content["verified"] is True


async def test_markdown_wins_over_a_wysiwyg_editor_field(
    make_server: MakeServer, fake_bookstack: PageStore
) -> None:
    fake_bookstack.page(9, markdown="a b c", raw_html="<p>a b c</p>", editor="wysiwyg")
    result = await call(
        make_server(tools=[edit_page]),
        page_id=9,
        edits=[{"old_string": "b", "new_string": "B"}],
    )
    assert list(fake_bookstack.puts[0]) == ["markdown", "changelog"]
    assert result.structured_content["source_field"] == "markdown"


async def test_several_edits_and_replace_all(
    make_server: MakeServer, fake_bookstack: PageStore
) -> None:
    fake_bookstack.page(7, markdown="x y x w x")
    result = await call(
        make_server(tools=[edit_page]),
        page_id=7,
        edits=[
            {"old_string": "x", "new_string": "z", "replace_all": True},
            {"old_string": "z y z", "new_string": "z-y-z"},
        ],
    )
    assert fake_bookstack.puts[0]["markdown"] == "z-y-z w z"
    assert fake_bookstack.puts[0]["changelog"] == "Edited via bookstack-mcp: 2 change(s)"
    contexts = result.structured_content["contexts"]
    assert [(c["index"], c["occurrences_replaced"]) for c in contexts] == [(0, 3), (1, 1)]


async def test_changelog_is_not_sent_before_26_09(
    make_server: MakeServer, fake_bookstack: PageStore
) -> None:
    fake_bookstack.page(7, markdown="old text here")
    server = make_server(tools=[edit_page], version="v26.05.5")
    edits = [{"old_string": "old", "new_string": "new"}]
    result = await call(server, page_id=7, edits=edits, changelog="Renew")
    assert fake_bookstack.puts == [{"markdown": "new text here"}]
    assert any("changelog not sent" in n for n in result.structured_content["notes"])

    # The default revision note goes unsaid: there is nothing to tell.
    result = await call(server, page_id=7, edits=[{"old_string": "new", "new_string": "fresh"}])
    assert fake_bookstack.puts[-1] == {"markdown": "fresh text here"}
    assert result.structured_content["notes"] == []


async def test_dry_run_writes_nothing(make_server: MakeServer, fake_bookstack: PageStore) -> None:
    fake_bookstack.page(7, markdown="old text here")
    result = await call(
        make_server(tools=[edit_page]),
        page_id=7,
        edits=[{"old_string": "old", "new_string": "new"}],
        dry_run=True,
    )
    assert fake_bookstack.puts == []
    assert [r.method for r in fake_bookstack.requests] == ["GET"]
    data = result.structured_content
    assert (data["dry_run"], data["written"], data["verified"]) == (True, False, None)
    assert data["updated_at"] == UPDATED
    assert data["revision_count"] == 3
    assert data["diff"] == "@@ -1 +1 @@\n-old text here\n+new text here"
    assert data["notes"] == ["Dry run: nothing was written."]


async def test_stale_page_is_refused_with_both_timestamps(
    make_server: MakeServer, fake_bookstack: PageStore
) -> None:
    fake_bookstack.page(7, markdown="old text", updated_at=LATER)
    result = await call(
        make_server(tools=[edit_page]),
        page_id=7,
        edits=[{"old_string": "old", "new_string": "new"}],
        expected_updated_at=UPDATED,
    )
    assert result.is_error
    message = result.content[0].text
    assert LATER in message
    assert UPDATED in message
    assert "Read the page again and rebuild the anchors." in message
    assert fake_bookstack.puts == []


async def _parallel_edits(store: PageStore, **extra: Any) -> list[Any]:
    """Two edit_page calls on page 7 at once, over a transport that yields on every request."""

    async def slow(request: httpx2.Request) -> httpx2.Response:
        await asyncio.sleep(0.01)
        return store.handler(request)

    store.page(7, markdown="## A\nalpha: todo\n\n## B\nbeta: todo\n")
    check = RegistryCheck(slow)
    async with BookStackClient(
        BASE_URL, "id", "secret", transport=httpx2.MockTransport(check)
    ) as client:
        server = build_server(make_settings(), client, system_info(), tools=[edit_page])
        async with Client(server) as mcp:
            outs = await asyncio.gather(
                *(
                    mcp.call_tool(
                        "edit_page",
                        {
                            "page_id": 7,
                            "edits": [{"old_string": f"{w}: todo", "new_string": f"{w}: done"}],
                            **extra,
                        },
                        raise_on_error=False,
                    )
                    for w in ("alpha", "beta")
                )
            )
    check.verify()
    return list(outs)


async def test_parallel_edits_of_one_page_both_land() -> None:
    store = PageStore()
    results = await _parallel_edits(store)
    assert [r.is_error for r in results] == [False, False]
    assert [r.structured_content["verified"] for r in results] == [True, True]
    assert store.pages[7]["markdown"] == "## A\nalpha: done\n\n## B\nbeta: done\n"
    # Each call reads, writes and re-reads before the other one starts.
    assert [r.method for r in store.requests] == ["GET", "PUT", "GET"] * 2


async def test_parallel_edits_with_the_same_read_refuse_the_second() -> None:
    store = PageStore()
    results = await _parallel_edits(store, expected_updated_at=UPDATED)
    assert sorted(r.is_error for r in results) == [False, True]
    [refused] = [r for r in results if r.is_error]
    assert "changed since it was read" in refused.content[0].text
    assert len(store.puts) == 1
    assert store.pages[7]["markdown"].count(": done") == 1


@pytest.mark.parametrize(
    ("version", "assumed", "certain"),
    [
        ("v26.09.2", False, True),
        # 26.12's upgrade can raise a page's count by more than one save, so it is a "may";
        # so it is while the version is only assumed, as the instance may be 26.12.
        ("v26.12", False, False),
        ("v26.05.0", True, False),
    ],
)
async def test_another_save_between_read_and_write_is_reported(
    bookstack_client: BookStackClient,
    fake_bookstack: PageStore,
    registry_check: RegistryCheck,
    version: str,
    assumed: bool,
    certain: bool,
) -> None:
    fake_bookstack.page(7, markdown="Hello world.\n")
    fake_bookstack.other_save_before_put = "Hello world. Someone else's line.\n"
    system = system_info(version).model_copy(update={"version_assumed": assumed})
    registry_check.features = system.features
    server = build_server(make_settings(), bookstack_client, system, tools=[edit_page])
    result = await call(server, page_id=7, edits=[{"old_string": "world", "new_string": "there"}])
    data = result.structured_content
    assert data["verified"] is True
    assert data["revision_count"] == 5
    [note] = [n for n in data["notes"] if "revision count went from 3 to 5, not 4" in n]
    lead = "Another save reached the page" if certain else "Another save may have reached the page"
    assert note.startswith(lead)
    assert ("renumbered duplicate revision numbers" in note) == (not certain)


async def test_failed_re_read_reports_the_write_and_no_error(
    make_server: MakeServer, fake_bookstack: PageStore
) -> None:
    fake_bookstack.page(7, markdown="See the docs.\n")
    fake_bookstack.reads_fail_after_put = True
    result = await call(
        make_server(tools=[edit_page]),
        page_id=7,
        edits=[{"old_string": "docs.", "new_string": "docs. Updated in v2."}],
    )
    assert not result.is_error
    data = result.structured_content
    assert (data["written"], data["verified"]) == (True, None)
    assert (data["updated_at"], data["revision_count"]) == (None, None)
    assert any("Read the page before retrying" in note for note in data["notes"])
    assert len(fake_bookstack.puts) == 1


async def test_errors_in_later_edits_name_what_they_were_matched_against(
    make_server: MakeServer, fake_bookstack: PageStore
) -> None:
    fake_bookstack.page(7, markdown="Use foo here. Use bar there.\n")
    server = make_server(tools=[edit_page])
    ambiguous = await call(
        server,
        page_id=7,
        edits=[
            {"old_string": "foo", "new_string": "bar"},
            {"old_string": "bar", "new_string": "qux"},
        ],
    )
    assert "Edit 1: old_string occurs 2 times in the source as edit 0 left it." in (
        ambiguous.content[0].text
    )
    missing = await call(
        server,
        page_id=7,
        edits=[
            {"old_string": "foo", "new_string": "foo!"},
            {"old_string": "foo! here. Use", "new_string": "foo! here. Then use"},
            {"old_string": "Use bar", "new_string": "Use baz"},
        ],
    )
    assert missing.is_error
    assert "edit 2 was matched against the source as edits 0 to 1 left it" in (
        missing.content[0].text
    )
    assert fake_bookstack.puts == []


async def test_refusals_are_logged_as_warnings(
    make_server: MakeServer, fake_bookstack: PageStore, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    fake_bookstack.page(7, markdown="TODO TODO", updated_at=LATER)
    server = make_server(tools=[edit_page])
    for args in (
        {"edits": [{"old_string": "TODO", "new_string": "done"}]},
        {"edits": [{"old_string": "x", "new_string": "y"}], "expected_updated_at": UPDATED},
    ):
        result = await call(server, page_id=7, **args)
        assert result.is_error
    errors = [r for r in caplog.records if "Error calling tool" in r.getMessage()]
    assert len(errors) == 2
    assert {r.levelno for r in errors} == {logging.WARNING}


async def test_ambiguous_anchor_lists_the_first_three_matches(
    make_server: MakeServer, fake_bookstack: PageStore
) -> None:
    fake_bookstack.page(7, markdown="\n".join(f"item {n}: TODO" for n in range(5)))
    result = await call(
        make_server(tools=[edit_page]),
        page_id=7,
        edits=[{"old_string": "TODO", "new_string": "done"}],
    )
    assert result.is_error
    message = result.content[0].text
    assert "occurs 5 times" in message
    assert "1. " in message and "2. " in message and "3. " in message
    assert "4. " not in message
    assert "replace_all" in message
    assert fake_bookstack.puts == []


async def test_ambiguous_anchor_excerpts_stay_out_of_the_logs(
    make_server: MakeServer, fake_bookstack: PageStore, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    fake_bookstack.page(7, markdown="salary of Ann: 91k TODO\n\nsalary of Bob: 87k TODO")
    result = await call(
        make_server(tools=[edit_page]),
        page_id=7,
        edits=[{"old_string": "TODO", "new_string": "done"}],
    )
    assert result.is_error
    assert "91k" in result.content[0].text  # the caller sees the excerpts
    assert caplog.records
    for record in caplog.records:
        logged = record.getMessage() + repr(record.__dict__)
        assert "91k" not in logged
        assert "87k" not in logged


async def test_missing_anchor_shows_the_near_miss(
    make_server: MakeServer, fake_bookstack: PageStore
) -> None:
    fake_bookstack.page(8, raw_html="<p>Hello\n   world</p>")
    result = await call(
        make_server(tools=[edit_page]),
        page_id=8,
        edits=[{"old_string": "Hello world", "new_string": "Hi"}],
    )
    assert result.is_error
    assert "'Hello\\n   world'" in result.content[0].text


async def test_near_miss_text_stays_out_of_the_logs(
    make_server: MakeServer, fake_bookstack: PageStore, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    fake_bookstack.page(8, raw_html="<p>salary of Ann:\n   91k</p>")
    result = await call(
        make_server(tools=[edit_page]),
        page_id=8,
        edits=[{"old_string": "salary of Ann: 91k", "new_string": "Hi"}],
    )
    assert result.is_error
    assert "91k" in result.content[0].text  # the caller sees the near miss
    assert caplog.records
    for record in caplog.records:
        assert "91k" not in record.getMessage() + repr(record.__dict__)


async def test_shrink_is_refused_with_both_sizes(
    make_server: MakeServer, fake_bookstack: PageStore
) -> None:
    fake_bookstack.page(7, markdown="keep " + "x" * 95)
    args: dict[str, Any] = {
        "page_id": 7,
        "edits": [{"old_string": "x" * 95, "new_string": ""}],
    }
    result = await call(make_server(tools=[edit_page]), **args)
    assert result.is_error
    assert "from 100 to 5 characters" in result.content[0].text
    assert fake_bookstack.puts == []

    result = await call(make_server(tools=[edit_page]), **args, allow_shrink=True)
    assert not result.is_error
    assert fake_bookstack.puts[0]["markdown"] == "keep "


async def test_unstored_change_is_reported_unverified(
    make_server: MakeServer, fake_bookstack: PageStore
) -> None:
    fake_bookstack.page(7, markdown="old text here")
    fake_bookstack.ignore_puts = True
    result = await call(
        make_server(tools=[edit_page]),
        page_id=7,
        edits=[{"old_string": "old", "new_string": "new"}],
    )
    data = result.structured_content
    assert (data["written"], data["verified"], data["unverified_count"]) == (True, False, 1)
    assert any("verification check(s) failed" in n for n in data["notes"])


async def test_stored_in_another_format_is_unverified(
    make_server: MakeServer, fake_bookstack: PageStore
) -> None:
    fake_bookstack.page(7, markdown="old text here")
    fake_bookstack.markdown_as_html = True
    result = await call(
        make_server(tools=[edit_page]),
        page_id=7,
        edits=[{"old_string": "old", "new_string": "new"}],
    )
    data = result.structured_content
    assert (data["verified"], data["unverified_count"]) == (False, 1)
    assert any("stored it as html" in n for n in data["notes"])


@pytest.mark.parametrize("count", [0, 21])
async def test_edit_count_is_limited(
    make_server: MakeServer, fake_bookstack: PageStore, count: int
) -> None:
    fake_bookstack.page(7, markdown="text")
    edits = [{"old_string": f"a{n}", "new_string": "b"} for n in range(count)]
    result = await call(make_server(tools=[edit_page]), page_id=7, edits=edits)
    assert result.is_error
    assert fake_bookstack.requests == []


async def test_annotations_and_read_only_mode(make_server: MakeServer) -> None:
    async with Client(make_server(tools=[edit_page])) as mcp:
        [listed] = await mcp.list_tools()
    assert listed.annotations is not None
    assert listed.annotations.read_only_hint is False
    assert listed.annotations.destructive_hint is False
    assert "deps" not in listed.input_schema["properties"]
    async with Client(make_server(tools=[edit_page], read_only=True)) as mcp:
        assert await mcp.list_tools() == []
