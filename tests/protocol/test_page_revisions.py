"""list_page_revisions and read_page_revision through MCP: requests, paging, gating, scope and
error mapping. What BookStack's revision API returns is proven by the integration tests."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import httpx2
import pytest
from fastmcp import Client

from bookstack_mcp.tools.page_revisions import (
    AUTHOR_LOOKUPS_MAX,
    PERMISSION_HINT,
    list_page_revisions,
    read_page_revision,
)

from .conftest import FakeBookStack, MakeServer

VERSION = "v26.12"
TOOLS = [list_page_revisions, read_page_revision]
NAMES = {"list_page_revisions", "read_page_revision"}

ADMIN = {"id": 1, "name": "Admin", "slug": "admin"}
EDITOR = {"id": 2, "name": "Editor", "slug": "editor"}
PAGE = {
    "id": 7,
    "book_id": 1,
    "name": "Setup",
    "created_by": ADMIN,
    "updated_by": EDITOR,
    "owned_by": ADMIN,
}
PAGE_NOT_FOUND = {"error": {"code": 404, "message": "Page not found."}}
MODEL_NOT_FOUND = {"error": {"code": 404, "message": "The requested resource could not be found."}}
FORBIDDEN = {
    "error": {"code": 403, "message": "You do not have permission to access the requested page."}
}
MARKDOWN = "# Setup\n\n{{@12}}\n\nInstall it, then run it."


def row(revision_id: int, number: int, author: int | None = 2, **extra: Any) -> dict[str, Any]:
    return {
        "id": revision_id,
        "page_id": 7,
        "name": f"Setup {number}",
        "slug": "setup",
        "book_slug": "guide",
        "changelog": f"Change {number}",
        "revision_number": number,
        "created_at": f"2026-12-0{number}T10:00:00.000000Z",
        "created_by": author,
        **extra,
    }


def revision(**extra: Any) -> dict[str, Any]:
    return {
        **row(30, 2),
        "created_by": EDITOR,
        "html": "<p>RENDERED with an included page</p>",
        "raw_html": "<h1>Setup</h1><p>{{@12}}</p>",
        "markdown": MARKDOWN,
        **extra,
    }


def store(*rows: dict[str, Any]) -> Callable[[httpx2.Request], dict[str, Any]]:
    """A fake `GET /api/revisions` holding `rows`: the rows whose fields equal the request's
    `filter[...]` values, paged by `count` and `offset`."""

    def answer(request: httpx2.Request) -> dict[str, Any]:
        params = request.url.params
        filters = {k[len("filter[") : -1]: v for k, v in params.items() if k.startswith("filter[")}
        kept = [r for r in rows if all(str(r.get(k)) == v for k, v in filters.items())]
        offset, count = int(params.get("offset", 0)), int(params.get("count", 100))
        return {"data": kept[offset : offset + count], "total": len(kept)}

    return answer


def server(make_server: MakeServer, **settings: Any) -> Any:
    return make_server(tools=TOOLS, version=VERSION, **settings)


async def call(mcp: Client[Any], tool: str, **args: Any) -> dict[str, Any]:
    result = await mcp.call_tool(tool, args)
    assert result.structured_content is not None
    return dict(result.structured_content)


async def error(mcp: Client[Any], tool: str, **args: Any) -> str:
    result = await mcp.call_tool(tool, args, raise_on_error=False)
    assert result.is_error, f"{tool} succeeded"
    return str(result.content[0].text)  # type: ignore[union-attr]


def paths(fake: FakeBookStack) -> list[str]:
    return [request.url.path for request in fake.requests]


# -- visibility ------------------------------------------------------------------------


@pytest.mark.parametrize("version", ["v26.05.5", "v26.09.3"])
async def test_hidden_before_26_12(make_server: MakeServer, version: str) -> None:
    async with Client(make_server(tools=TOOLS, version=version)) as mcp:
        assert not NAMES & {t.name for t in await mcp.list_tools()}


async def test_listed_from_26_12_as_read_only(make_server: MakeServer) -> None:
    for settings in ({}, {"read_only": True}, {"scope": "book:1=read"}):
        async with Client(server(make_server, **settings)) as mcp:
            tools = {t.name: t for t in await mcp.list_tools()}
        assert set(tools) == NAMES
        for listed in tools.values():
            assert listed.annotations is not None
            assert listed.annotations.read_only_hint is True


# -- list_page_revisions ---------------------------------------------------------------


async def test_list_asks_for_the_page_newest_first(
    make_server: MakeServer, fake_bookstack: FakeBookStack
) -> None:
    fake_bookstack.add("GET", "/api/pages/7", PAGE)
    fake_bookstack.add(
        "GET", "/api/revisions", {"data": [row(31, 3), row(30, 2, author=1)], "total": 2}
    )
    async with Client(server(make_server)) as mcp:
        out = await call(mcp, "list_page_revisions", page_id=7)

    assert dict(fake_bookstack.requests[1].url.params) == {
        "count": "20",
        "offset": "0",
        "sort": "-id",
        "filter[page_id]": "7",
    }
    assert out["page_id"] == 7
    assert out["name"] == "Setup"
    assert out["url"] == "https://docs.example.com/link/7"
    assert out["revisions"] == [
        {
            "id": 31,
            "revision_number": 3,
            "name": "Setup 3",
            "changelog": "Change 3",
            "author": "Editor",
            "author_id": 2,
            "created_at": "2026-12-03T10:00:00.000000Z",
        },
        {
            "id": 30,
            "revision_number": 2,
            "name": "Setup 2",
            "changelog": "Change 2",
            "author": "Admin",
            "author_id": 1,
            "created_at": "2026-12-02T10:00:00.000000Z",
        },
    ]
    assert (out["total"], out["offset"], out["next_offset"]) == (2, 0, None)
    assert out["notes"] == []
    # Every author was named by the page: no revision was read for a name.
    assert paths(fake_bookstack) == ["/api/pages/7", "/api/revisions"]


async def test_list_pages_with_count_and_offset(
    make_server: MakeServer, fake_bookstack: FakeBookStack
) -> None:
    history = [row(40 - n, 5 - n) for n in range(5)]

    def listing(request: httpx2.Request) -> dict[str, Any]:
        offset, count = int(request.url.params["offset"]), int(request.url.params["count"])
        return {"data": history[offset : offset + count], "total": len(history)}

    fake_bookstack.add("GET", "/api/pages/7", PAGE)
    fake_bookstack.add("GET", "/api/revisions", listing)
    seen: list[int] = []
    offset: int | None = 0
    async with Client(server(make_server)) as mcp:
        while offset is not None:
            out = await call(mcp, "list_page_revisions", page_id=7, count=2, offset=offset)
            assert out["total"] == 5
            assert out["offset"] == offset
            seen += [r["revision_number"] for r in out["revisions"]]
            offset = out["next_offset"]
        past = await call(mcp, "list_page_revisions", page_id=7, count=2, offset=9)

    assert seen == [5, 4, 3, 2, 1]
    assert (past["revisions"], past["next_offset"]) == ([], None)


@pytest.mark.parametrize("count", [0, 101])
async def test_list_count_is_bounded(
    make_server: MakeServer, fake_bookstack: FakeBookStack, count: int
) -> None:
    async with Client(server(make_server)) as mcp:
        await error(mcp, "list_page_revisions", page_id=7, count=count)
    assert fake_bookstack.requests == []


async def test_list_names_other_authors_from_one_revision_each(
    make_server: MakeServer, fake_bookstack: FakeBookStack
) -> None:
    fake_bookstack.add("GET", "/api/pages/7", PAGE)
    rows = [row(33, 4, author=5), row(32, 3, author=5), row(31, 2, author=6), row(30, 1)]
    fake_bookstack.add("GET", "/api/revisions", {"data": rows, "total": 4})
    ann, bo = {"id": 5, "name": "Ann"}, {"id": 6, "name": "Bo"}
    fake_bookstack.add("GET", "/api/revisions/33", revision(id=33, created_by=ann))
    fake_bookstack.add("GET", "/api/revisions/31", revision(id=31, created_by=bo))
    async with Client(server(make_server)) as mcp:
        out = await call(mcp, "list_page_revisions", page_id=7)

    assert [r["author"] for r in out["revisions"]] == ["Ann", "Ann", "Bo", "Editor"]
    assert paths(fake_bookstack)[2:] == ["/api/revisions/33", "/api/revisions/31"]
    assert out["notes"] == []


async def test_list_reads_few_revisions_for_names_and_says_so(
    make_server: MakeServer, fake_bookstack: FakeBookStack
) -> None:
    authors = range(10, 10 + AUTHOR_LOOKUPS_MAX + 2)
    rows = [row(100 + author, author, author=author) for author in authors]
    fake_bookstack.add("GET", "/api/pages/7", PAGE)
    fake_bookstack.add("GET", "/api/revisions", {"data": rows, "total": len(rows)})
    for author in authors:
        body = revision(id=100 + author, created_by={"id": author, "name": f"User {author}"})
        fake_bookstack.add("GET", f"/api/revisions/{100 + author}", body)
    # A user who no longer exists: BookStack gives no user to name.
    fake_bookstack.add("GET", "/api/revisions/110", revision(id=110, created_by=None))
    async with Client(server(make_server)) as mcp:
        out = await call(mcp, "list_page_revisions", page_id=7)

    assert len(fake_bookstack.requests) == 2 + AUTHOR_LOOKUPS_MAX
    named = [r["author"] for r in out["revisions"]]
    assert named == [None, *(f"User {a}" for a in authors[1:AUTHOR_LOOKUPS_MAX]), None, None]
    assert [r["author_id"] for r in out["revisions"]] == list(authors)
    [note] = out["notes"]
    assert "read_page_revision names the author" in note


@pytest.mark.parametrize(
    "read",
    [
        pytest.param({"created_by": {"id": 9, "name": "Someone else"}}, id="another user"),
        pytest.param({"page_id": 9}, id="another page"),
        pytest.param({"id": 31}, id="another revision"),
    ],
)
async def test_list_takes_no_name_from_a_read_that_does_not_match(
    make_server: MakeServer, fake_bookstack: FakeBookStack, read: dict[str, Any]
) -> None:
    fake_bookstack.add("GET", "/api/pages/7", PAGE)
    fake_bookstack.add("GET", "/api/revisions", {"data": [row(33, 4, author=5)], "total": 1})
    body = {**revision(id=33, created_by={"id": 5, "name": "Ann"}), **read}
    fake_bookstack.add("GET", "/api/revisions/33", body)
    async with Client(server(make_server)) as mcp:
        out = await call(mcp, "list_page_revisions", page_id=7)

    [listed] = out["revisions"]
    assert (listed["author"], listed["author_id"]) == (None, 5)
    [note] = out["notes"]
    assert "read_page_revision names the author" in note


async def test_list_survives_failed_name_lookups(
    make_server: MakeServer, fake_bookstack: FakeBookStack
) -> None:
    fake_bookstack.add("GET", "/api/pages/7", PAGE)
    rows = [row(33, 4, author=5), row(32, 3, author=6), row(31, 2, author=8)]
    fake_bookstack.add("GET", "/api/revisions", {"data": rows, "total": 3})
    # Deleted since the list was read: the next author is looked up.
    fake_bookstack.add("GET", "/api/revisions/33", MODEL_NOT_FOUND, 404)
    # Any other failure: no more lookups.
    fake_bookstack.add("GET", "/api/revisions/32", FORBIDDEN, 403)
    fake_bookstack.add(
        "GET", "/api/revisions/31", revision(id=31, created_by={"id": 8, "name": "C"})
    )
    async with Client(server(make_server)) as mcp:
        out = await call(mcp, "list_page_revisions", page_id=7)

    assert [r["author"] for r in out["revisions"]] == [None, None, None]
    assert [r["author_id"] for r in out["revisions"]] == [5, 6, 8]
    assert paths(fake_bookstack)[2:] == ["/api/revisions/33", "/api/revisions/32"]
    [note] = out["notes"]
    assert "read_page_revision names the author" in note


async def test_list_sends_a_name_lookup_once(
    make_server: MakeServer, fake_bookstack: FakeBookStack
) -> None:
    fake_bookstack.add("GET", "/api/pages/7", PAGE)
    fake_bookstack.add("GET", "/api/revisions", {"data": [row(33, 4, author=5)], "total": 1})
    fake_bookstack.add("GET", "/api/revisions/33", {"error": {"message": "down"}}, 503)
    async with Client(server(make_server)) as mcp:
        out = await call(mcp, "list_page_revisions", page_id=7)
    assert out["revisions"][0]["author"] is None
    assert paths(fake_bookstack).count("/api/revisions/33") == 1


async def test_list_drops_rows_of_other_pages(
    make_server: MakeServer, fake_bookstack: FakeBookStack
) -> None:
    fake_bookstack.add("GET", "/api/pages/7", PAGE)
    rows = [row(33, 4, page_id=9, author=5), row(32, 3)]
    fake_bookstack.add("GET", "/api/revisions", {"data": rows, "total": 2})
    async with Client(server(make_server)) as mcp:
        out = await call(mcp, "list_page_revisions", page_id=7)

    assert [r["id"] for r in out["revisions"]] == [32]
    assert out["notes"] == []
    assert paths(fake_bookstack) == ["/api/pages/7", "/api/revisions"]


async def test_list_of_a_page_outside_the_scope_looks_missing(
    make_server: MakeServer, fake_bookstack: FakeBookStack
) -> None:
    fake_bookstack.add("GET", "/api/pages/7", {**PAGE, "book_id": 2})
    fake_bookstack.add("GET", "/api/pages/8", PAGE_NOT_FOUND, 404)
    async with Client(server(make_server, scope="book:1=read")) as mcp:
        outside = await error(mcp, "list_page_revisions", page_id=7)
        missing = await error(mcp, "list_page_revisions", page_id=8)

    assert outside == missing
    assert "Page not found." in outside
    assert "/api/revisions" not in paths(fake_bookstack)


async def test_list_forbidden_names_the_permission(
    make_server: MakeServer, fake_bookstack: FakeBookStack
) -> None:
    fake_bookstack.add("GET", "/api/pages/7", PAGE)
    fake_bookstack.add("GET", "/api/revisions", FORBIDDEN, 403)
    async with Client(server(make_server)) as mcp:
        text = await error(mcp, "list_page_revisions", page_id=7)

    assert "HTTP 403" in text
    assert PERMISSION_HINT in text


# -- read_page_revision ----------------------------------------------------------------


async def test_read_gives_the_stored_markdown_in_chunks(
    make_server: MakeServer, fake_bookstack: FakeBookStack
) -> None:
    fake_bookstack.add("GET", "/api/pages/7", PAGE)
    fake_bookstack.add("GET", "/api/revisions", store(row(30, 2)))
    fake_bookstack.add("GET", "/api/revisions/30", revision())
    chunks: list[str] = []
    offset: int | None = 0
    async with Client(server(make_server)) as mcp:
        while offset is not None:
            out = await call(
                mcp, "read_page_revision", page_id=7, revision_id=30, offset=offset, max_chars=10
            )
            assert out["total_chars"] == len(MARKDOWN)
            chunks.append(out["content"])
            offset = out["next_offset"]
            assert out["truncated"] is (offset is not None)
            assert bool(out["notes"]) is out["truncated"]

    assert "".join(chunks) == MARKDOWN
    assert len(chunks) > 2
    assert {
        key: out[key]
        for key in (
            "page_id",
            "revision_id",
            "revision_number",
            "name",
            "url",
            "changelog",
            "author",
            "author_id",
            "created_at",
            "source_field",
        )
    } == {
        "page_id": 7,
        "revision_id": 30,
        "revision_number": 2,
        "name": "Setup 2",
        "url": "https://docs.example.com/link/7",
        "changelog": "Change 2",
        "author": "Editor",
        "author_id": 2,
        "created_at": "2026-12-02T10:00:00.000000Z",
        "source_field": "markdown",
    }


async def test_read_gives_the_stored_html_never_the_rendered_one(
    make_server: MakeServer, fake_bookstack: FakeBookStack
) -> None:
    fake_bookstack.add("GET", "/api/pages/7", PAGE)
    fake_bookstack.add("GET", "/api/revisions", store(row(30, 2)))
    fake_bookstack.add("GET", "/api/revisions/30", revision(markdown=""))
    for settings in ({}, {"scope": "book:1=read"}):
        async with Client(server(make_server, **settings)) as mcp:
            out = await call(mcp, "read_page_revision", page_id=7, revision_id=30)
        assert out["source_field"] == "html"
        assert out["content"] == "<h1>Setup</h1><p>{{@12}}</p>"
        assert "RENDERED" not in str(out)


async def test_read_defaults_to_the_servers_read_limit(
    make_server: MakeServer, fake_bookstack: FakeBookStack
) -> None:
    fake_bookstack.add("GET", "/api/pages/7", PAGE)
    fake_bookstack.add("GET", "/api/revisions", store(row(30, 2)))
    fake_bookstack.add("GET", "/api/revisions/30", revision(markdown="x" * 1500))
    async with Client(server(make_server, max_read_chars=1000)) as mcp:
        out = await call(mcp, "read_page_revision", page_id=7, revision_id=30)

    assert (out["returned_chars"], out["next_offset"], out["total_chars"]) == (1000, 1000, 1500)


async def test_read_offset_past_the_end_is_refused(
    make_server: MakeServer, fake_bookstack: FakeBookStack
) -> None:
    fake_bookstack.add("GET", "/api/pages/7", PAGE)
    fake_bookstack.add("GET", "/api/revisions", store(row(30, 2)))
    fake_bookstack.add("GET", "/api/revisions/30", revision())
    async with Client(server(make_server)) as mcp:
        text = await error(mcp, "read_page_revision", page_id=7, revision_id=30, offset=999)
    assert f"between 0 and {len(MARKDOWN)}" in text


async def test_read_never_reads_a_revision_of_another_page(
    make_server: MakeServer, fake_bookstack: FakeBookStack
) -> None:
    fake_bookstack.add("GET", "/api/pages/7", PAGE)
    fake_bookstack.add("GET", "/api/revisions", store(row(30, 2, page_id=9)))
    fake_bookstack.add("GET", "/api/revisions/30", revision(page_id=9))
    async with Client(server(make_server)) as mcp:
        other = await error(mcp, "read_page_revision", page_id=7, revision_id=30)
        fake_bookstack.add("GET", "/api/revisions", store())
        missing = await error(mcp, "read_page_revision", page_id=7, revision_id=30)

    assert other == missing
    assert "HTTP 404" in other
    assert "list_page_revisions" in other
    assert "Setup" not in other
    assert "{{@12}}" not in other
    assert dict(fake_bookstack.requests[1].url.params) == {
        "count": "1",
        "filter[id]": "30",
        "filter[page_id]": "7",
    }
    assert "/api/revisions/30" not in paths(fake_bookstack)


async def test_read_checks_the_page_of_the_revision_it_reads(
    make_server: MakeServer, fake_bookstack: FakeBookStack
) -> None:
    fake_bookstack.add("GET", "/api/pages/7", PAGE)
    fake_bookstack.add("GET", "/api/revisions", store(row(30, 2)))
    fake_bookstack.add("GET", "/api/revisions/30", revision(page_id=9))
    async with Client(server(make_server)) as mcp:
        text = await error(mcp, "read_page_revision", page_id=7, revision_id=30)

    assert "HTTP 404" in text
    assert "{{@12}}" not in text


async def test_read_of_a_revision_deleted_after_the_list_looks_missing(
    make_server: MakeServer, fake_bookstack: FakeBookStack
) -> None:
    fake_bookstack.add("GET", "/api/pages/7", PAGE)
    fake_bookstack.add("GET", "/api/revisions", store(row(30, 2)))
    fake_bookstack.add("GET", "/api/revisions/30", MODEL_NOT_FOUND, 404)
    async with Client(server(make_server)) as mcp:
        deleted = await error(mcp, "read_page_revision", page_id=7, revision_id=30)
        assert paths(fake_bookstack)[-1] == "/api/revisions/30"
        fake_bookstack.add("GET", "/api/revisions", store())
        missing = await error(mcp, "read_page_revision", page_id=7, revision_id=30)
    assert deleted == missing
    assert "Revision 30 is not a revision of page 7" in deleted


async def test_read_of_a_page_outside_the_scope_looks_missing(
    make_server: MakeServer, fake_bookstack: FakeBookStack
) -> None:
    fake_bookstack.add("GET", "/api/pages/7", {**PAGE, "book_id": 2})
    fake_bookstack.add("GET", "/api/pages/8", PAGE_NOT_FOUND, 404)
    fake_bookstack.add("GET", "/api/revisions/30", revision())
    async with Client(server(make_server, scope="book:1=read")) as mcp:
        outside = await error(mcp, "read_page_revision", page_id=7, revision_id=30)
        missing = await error(mcp, "read_page_revision", page_id=8, revision_id=30)

    assert outside == missing
    assert "Page not found." in outside
    assert paths(fake_bookstack) == ["/api/pages/7", "/api/pages/8"]


@pytest.mark.parametrize("forbidden", ["/api/revisions", "/api/revisions/30"])
async def test_read_forbidden_names_the_permission(
    make_server: MakeServer, fake_bookstack: FakeBookStack, forbidden: str
) -> None:
    fake_bookstack.add("GET", "/api/pages/7", PAGE)
    fake_bookstack.add("GET", "/api/revisions", store(row(30, 2)))
    fake_bookstack.add("GET", forbidden, FORBIDDEN, 403)
    async with Client(server(make_server)) as mcp:
        text = await error(mcp, "read_page_revision", page_id=7, revision_id=30)

    assert "HTTP 403" in text
    assert PERMISSION_HINT in text
