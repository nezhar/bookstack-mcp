"""recent_changes through MCP: request shape, result mapping and errors."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from fastmcp import Client

import bookstack_mcp.tools.recent_changes as recent_changes_module
from bookstack_mcp.tools.recent_changes import recent_changes

from .conftest import BASE_URL, FakeBookStack, MakeServer


class UnpaddedYear(datetime):
    """A datetime whose strftime writes %Y without zero padding, as glibc does for Python
    before 3.14, so a test that uses it fails on any Python when the year loses its padding."""

    def strftime(self, format: str) -> str:
        return super().strftime(format.replace("%Y", str(self.year)))


PAGE = {
    "id": 9,
    "name": "Runbook",
    "slug": "runbook",
    "book_id": 2,
    "chapter_id": 0,
    "draft": False,
    "updated_at": "2026-10-29T08:00:00.000000Z",
    "updated_by": 4,
}


async def test_filters_and_maps_pages(
    make_server: MakeServer, fake_bookstack: FakeBookStack
) -> None:
    fake_bookstack.add("GET", "/api/pages", {"data": [PAGE], "total": 3})
    async with Client(make_server(tools=[recent_changes])) as mcp:
        result = await mcp.call_tool(
            "recent_changes",
            {"since": "2026-10-28T10:30:00+02:00", "book_id": 2, "count": 1, "offset": 2},
        )

    params = dict(fake_bookstack.requests[0].url.params)
    assert params == {
        "count": "1",
        "offset": "2",
        "sort": "-updated_at",
        "filter[updated_at:gte]": "2026-10-28 08:30:00",
        "filter[draft]": "0",
        "filter[book_id]": "2",
    }
    content = result.structured_content
    assert content is not None
    assert content["since"] == "2026-10-28T08:30:00Z"
    assert content["total"] == 3
    assert content["pages"] == [
        {
            "page_id": 9,
            "name": "Runbook",
            "url": f"{BASE_URL}/link/9",
            "book_id": 2,
            "chapter_id": None,
            "updated_at": "2026-10-29T08:00:00.000000Z",
            "updated_by": 4,
        }
    ]


async def test_defaults_to_seven_days(
    make_server: MakeServer, fake_bookstack: FakeBookStack
) -> None:
    fake_bookstack.add("GET", "/api/pages", {"data": [], "total": 0})
    async with Client(make_server(tools=[recent_changes])) as mcp:
        await mcp.call_tool("recent_changes", {})

    params = dict(fake_bookstack.requests[0].url.params)
    assert "filter[book_id]" not in params
    assert params["count"] == "20"
    sent = datetime.strptime(params["filter[updated_at:gte]"], "%Y-%m-%d %H:%M:%S")
    expected = datetime.now(UTC).replace(tzinfo=None) - timedelta(days=7)
    assert abs(sent - expected) < timedelta(minutes=1)


async def test_early_and_late_since_are_sent_whole(
    make_server: MakeServer, fake_bookstack: FakeBookStack, monkeypatch: pytest.MonkeyPatch
) -> None:
    # MySQL reads a year of one or two digits as 19xx or 20xx, so years are padded to four;
    # a time with an offset past year 1 or 9999 is clamped instead of failing.
    parse_since = recent_changes_module.parse_since

    def unpadded(since: str | None, now: datetime | None = None) -> datetime:
        moment = parse_since(since, now)
        return UnpaddedYear.combine(moment.date(), moment.timetz())

    monkeypatch.setattr(recent_changes_module, "parse_since", unpadded)
    fake_bookstack.add("GET", "/api/pages", {"data": [], "total": 0})
    cases = [
        ("0999-05-06", "0999-05-06 00:00:00", "0999-05-06T00:00:00Z"),
        ("0001-01-01T00:00:00+05:00", "0001-01-01 00:00:00", "0001-01-01T00:00:00Z"),
        ("9999-12-31T23:00:00-05:00", "9999-12-31 23:59:59", "9999-12-31T23:59:59Z"),
    ]
    async with Client(make_server(tools=[recent_changes])) as mcp:
        for since, sent, reported in cases:
            fake_bookstack.requests.clear()
            result = await mcp.call_tool("recent_changes", {"since": since})
            params = dict(fake_bookstack.requests[0].url.params)
            assert params["filter[updated_at:gte]"] == sent, since
            assert result.structured_content is not None
            assert result.structured_content["since"] == reported, since


async def test_bad_since_is_a_tool_error(
    make_server: MakeServer, fake_bookstack: FakeBookStack
) -> None:
    async with Client(make_server(tools=[recent_changes])) as mcp:
        result = await mcp.call_tool("recent_changes", {"since": "last week"}, raise_on_error=False)
    assert result.is_error
    assert "ISO" in result.content[0].text
    assert fake_bookstack.requests == []


async def test_read_only_and_core(make_server: MakeServer) -> None:
    async with Client(make_server(tools=[recent_changes], read_only=True)) as mcp:
        [listed] = await mcp.list_tools()
    assert listed.name == "recent_changes"
    assert listed.annotations is not None
    assert listed.annotations.read_only_hint is True
