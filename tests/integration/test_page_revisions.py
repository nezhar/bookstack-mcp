"""list_page_revisions and read_page_revision against a real BookStack.

BookStack 26.12 added the revision API (`GET /api/revisions`, `GET /api/revisions/{id}`); on
older versions the tools are hidden.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from typing import Any

import httpx2
import pytest
from fastmcp import Client

from bookstack_mcp.client import BookStackClient
from bookstack_mcp.config import Settings
from bookstack_mcp.server import build_server
from bookstack_mcp.tools import discover_tools
from bookstack_mcp.tools.page_revisions import PERMISSION_HINT

from .conftest import ADMIN_EMAIL, BookStackInstance, Credentials, _expect, api
from .test_create_page import INITIAL_REVISION, _version
from .test_update_page import UPDATER_EMAIL, updater  # noqa: F401 - a fixture used below

pytestmark = pytest.mark.integration

NAMES = {"list_page_revisions", "read_page_revision"}
SECRET = "Outside-only revision text"  # noqa: S105 - page text that must never leak
MISSING = 999_999_999


@asynccontextmanager
async def _mcp(
    bookstack: BookStackInstance, creds: Credentials, scope: str | None = None
) -> AsyncIterator[Client[Any]]:
    async with BookStackClient(bookstack.base_url, creds.token_id, creds.token_secret) as client:
        settings = Settings(
            url=bookstack.base_url,
            token_id=creds.token_id,
            token_secret=creds.token_secret,
            scope=scope,
            _env_file=None,
        )
        server = build_server(settings, client, await client.system(), tools=discover_tools())
        async with Client(server) as mcp_client:
            yield mcp_client


def _require_revisions(admin_client: httpx2.Client) -> None:
    if _version(admin_client) < (26, 12, 0):
        pytest.skip("the revision API needs BookStack 26.12")


async def call(mcp: Client[Any], tool: str, **args: Any) -> dict[str, Any]:
    result = await mcp.call_tool(tool, args)
    assert result.structured_content is not None
    return dict(result.structured_content)


async def error(mcp: Client[Any], tool: str, **args: Any) -> str:
    result = await mcp.call_tool(tool, args, raise_on_error=False)
    assert result.is_error, f"{tool} succeeded"
    return str(result.content[0].text)  # type: ignore[union-attr]


async def read_all(mcp: Client[Any], page_id: int, revision_id: int) -> dict[str, Any]:
    """read_page_revision in chunks of 16 characters, with the chunks joined as `content`."""
    chunks: list[str] = []
    offset: int | None = 0
    while offset is not None:
        out = await call(
            mcp,
            "read_page_revision",
            page_id=page_id,
            revision_id=revision_id,
            offset=offset,
            max_chars=16,
        )
        chunks.append(out["content"])
        offset = out["next_offset"]
    return {**out, "content": "".join(chunks)}


def _create(admin: httpx2.Client, path: str, **body: Any) -> dict[str, Any]:
    created: dict[str, Any] = _expect(api(admin, "POST", path, json=body), 200)
    return created


def _save(admin: httpx2.Client, page_id: int, **body: Any) -> tuple[str, str]:
    """Update the page, then give its stored source as (field, text), as read back."""
    _expect(api(admin, "PUT", f"/pages/{page_id}", json=body), 200)
    return _source(admin, page_id)


def _source(admin: httpx2.Client, page_id: int) -> tuple[str, str]:
    page = _expect(api(admin, "GET", f"/pages/{page_id}"), 200)
    return ("markdown", page["markdown"]) if page["markdown"] else ("html", page["raw_html"])


def _revision_ids(admin: httpx2.Client, page_id: int) -> list[int]:
    params = {"filter[page_id]": page_id, "sort": "-id"}
    listed = _expect(api(admin, "GET", "/revisions", params=params), 200)
    return [row["id"] for row in listed["data"]]


def _user(admin: httpx2.Client, email: str) -> dict[str, Any]:
    users = _expect(api(admin, "GET", "/users", params={"filter[email]": email}), 200)
    user: dict[str, Any] = users["data"][0]
    return user


@pytest.fixture
def admin_user(admin_client: httpx2.Client) -> dict[str, Any]:
    return _user(admin_client, ADMIN_EMAIL)


@pytest.fixture
def outside_book(admin_client: httpx2.Client) -> Iterator[int]:
    """A second book, for a scope that holds only `sandbox_book`."""
    book = _create(admin_client, "/books", name=f"it-outside-{uuid.uuid4().hex}")
    yield int(book["id"])
    api(admin_client, "DELETE", f"/books/{book['id']}")


async def test_listed_only_from_26_12(
    bookstack: BookStackInstance, admin_client: httpx2.Client
) -> None:
    async with _mcp(bookstack, bookstack.admin) as mcp:
        names = {t.name for t in await mcp.list_tools()}
    # A client of its own: before 26.12 the web routes' fallback answers, with a session
    # cookie, and BookStack then serves that client's API calls as the session's guest.
    with bookstack.client(bookstack.admin) as probe:
        status = api(probe, "GET", "/revisions", params={"count": 1}).status_code

    if _version(admin_client) >= (26, 12, 0):
        assert names >= NAMES
        assert status == 200
    else:
        assert not names & NAMES
        assert status == 404


async def test_a_page_saved_three_times_lists_and_reads_each_revision(
    bookstack: BookStackInstance,
    admin_client: httpx2.Client,
    sandbox_book: int,
    admin_user: dict[str, Any],
) -> None:
    _require_revisions(admin_client)
    included = _create(
        admin_client, "/pages", book_id=sandbox_book, name="Included", html=f"<p>{SECRET}</p>"
    )
    page = _create(
        admin_client, "/pages", book_id=sandbox_book, name="History v1", markdown="First text."
    )
    sources = [_source(admin_client, page["id"])]
    sources.append(
        _save(
            admin_client,
            page["id"],
            name="History v2",
            markdown=f"Second text.\n\n{{{{@{included['id']}}}}}",
            changelog="Second save",
        )
    )
    sources.append(
        _save(
            admin_client,
            page["id"],
            name="History v3",
            html="<h2>Third</h2><p>Third text.</p>",
            changelog="Third save",
        )
    )

    async with _mcp(bookstack, bookstack.admin) as mcp:
        listed = await call(mcp, "list_page_revisions", page_id=page["id"])
        first = await call(mcp, "list_page_revisions", page_id=page["id"], count=2)
        rest = await call(
            mcp, "list_page_revisions", page_id=page["id"], count=2, offset=first["next_offset"]
        )
        reads = [await read_all(mcp, page["id"], r["id"]) for r in listed["revisions"]]

    revisions = listed["revisions"]
    assert (listed["total"], listed["next_offset"], listed["notes"]) == (3, None, [])
    assert [r["revision_number"] for r in revisions] == [3, 2, 1]
    assert [r["name"] for r in revisions] == ["History v3", "History v2", "History v1"]
    assert [r["changelog"] for r in revisions] == ["Third save", "Second save", INITIAL_REVISION]
    assert {(r["author"], r["author_id"]) for r in revisions} == {
        (admin_user["name"], admin_user["id"])
    }
    assert [r["id"] for r in revisions] == _revision_ids(admin_client, page["id"])
    assert first["next_offset"] == 2
    assert first["revisions"] + rest["revisions"] == revisions
    assert rest["next_offset"] is None

    newest_first = list(reversed(sources))
    for listed_row, read, (field, text) in zip(revisions, reads, newest_first, strict=True):
        assert read["revision_id"] == listed_row["id"]
        assert read["revision_number"] == listed_row["revision_number"]
        assert read["name"] == listed_row["name"]
        assert read["changelog"] == listed_row["changelog"]
        assert (read["author"], read["author_id"]) == (admin_user["name"], admin_user["id"])
        assert (read["source_field"], read["content"]) == (field, text)
        assert read["total_chars"] == len(text)
        assert SECRET not in read["content"]
    assert [read["source_field"] for read in reads] == ["html", "markdown", "markdown"]
    # The include stays as written; BookStack's rendering would show the included text.
    assert f"{{{{@{included['id']}}}}}" in reads[1]["content"]


async def test_an_author_the_page_does_not_name_is_named_from_their_revision(
    bookstack: BookStackInstance,
    admin_client: httpx2.Client,
    sandbox_book: int,
    admin_user: dict[str, Any],
    updater: Credentials,  # noqa: F811 - the fixture imported above
) -> None:
    _require_revisions(admin_client)
    page = _create(admin_client, "/pages", book_id=sandbox_book, name="Shared", markdown="Admin.")
    with bookstack.client(updater) as as_updater:
        body = {"markdown": "Updater."}
        _expect(api(as_updater, "PUT", f"/pages/{page['id']}", json=body), 200)
    updater_source = _source(admin_client, page["id"])
    _save(admin_client, page["id"], markdown="Admin again.")
    stored = _expect(api(admin_client, "GET", f"/pages/{page['id']}"), 200)
    updater_user = _user(admin_client, UPDATER_EMAIL)
    # The page names only the admin, as its creator, owner and last updater.
    page_users = {stored[key]["id"] for key in ("created_by", "updated_by", "owned_by")}
    assert page_users == {admin_user["id"]}

    async with _mcp(bookstack, bookstack.admin) as mcp:
        listed = await call(mcp, "list_page_revisions", page_id=page["id"])
        middle = listed["revisions"][1]
        read = await call(mcp, "read_page_revision", page_id=page["id"], revision_id=middle["id"])

    admin = (admin_user["name"], admin_user["id"])
    by_updater = (updater_user["name"], updater_user["id"])
    assert [(r["author"], r["author_id"]) for r in listed["revisions"]] == [
        admin,
        by_updater,
        admin,
    ]
    assert listed["notes"] == []
    assert (read["author"], read["author_id"]) == by_updater
    assert (read["source_field"], read["content"]) == updater_source


async def test_a_revision_of_another_page_is_refused(
    bookstack: BookStackInstance, admin_client: httpx2.Client, sandbox_book: int
) -> None:
    _require_revisions(admin_client)
    page = _create(admin_client, "/pages", book_id=sandbox_book, name="Mine", markdown="Mine.")
    other = _create(
        admin_client, "/pages", book_id=sandbox_book, name="Other", markdown=f"{SECRET}."
    )
    [other_revision] = _revision_ids(admin_client, other["id"])

    async with _mcp(bookstack, bookstack.admin) as mcp:
        refused = await error(
            mcp, "read_page_revision", page_id=page["id"], revision_id=other_revision
        )
        missing = await error(mcp, "read_page_revision", page_id=page["id"], revision_id=MISSING)
        own = await call(mcp, "read_page_revision", page_id=other["id"], revision_id=other_revision)

    assert own["content"] == f"{SECRET}."
    assert SECRET not in refused
    assert "Other" not in refused
    assert refused == missing.replace(str(MISSING), str(other_revision))
    assert "HTTP 404" in refused


async def test_a_page_outside_the_scope_looks_missing(
    bookstack: BookStackInstance,
    admin_client: httpx2.Client,
    sandbox_book: int,
    outside_book: int,
) -> None:
    _require_revisions(admin_client)
    outside = _create(
        admin_client, "/pages", book_id=outside_book, name=SECRET, html=f"<p>{SECRET}</p>"
    )
    include = f"Inside text.\n\n{{{{@{outside['id']}}}}}"
    inside = _create(admin_client, "/pages", book_id=sandbox_book, name="Inside", markdown=include)
    [outside_revision] = _revision_ids(admin_client, outside["id"])
    [inside_revision] = _revision_ids(admin_client, inside["id"])

    async with _mcp(bookstack, bookstack.admin, scope=f"book:{sandbox_book}=read") as mcp:
        listed = await call(mcp, "list_page_revisions", page_id=inside["id"])
        read = await call(
            mcp, "read_page_revision", page_id=inside["id"], revision_id=inside_revision
        )
        list_outside = await error(mcp, "list_page_revisions", page_id=outside["id"])
        list_missing = await error(mcp, "list_page_revisions", page_id=MISSING)
        read_outside = await error(
            mcp, "read_page_revision", page_id=outside["id"], revision_id=outside_revision
        )
        read_missing = await error(
            mcp, "read_page_revision", page_id=MISSING, revision_id=outside_revision
        )
        through_inside = await error(
            mcp, "read_page_revision", page_id=inside["id"], revision_id=outside_revision
        )

    assert [r["id"] for r in listed["revisions"]] == [inside_revision]
    # BookStack's rendered HTML of this revision holds the outside page; the source does not.
    assert read["content"] == include
    assert list_outside == list_missing
    assert read_outside == read_missing
    assert "Page not found." in list_outside
    assert "HTTP 404" in through_inside
    for text in (str(listed), list_outside, read_outside, through_inside):
        assert SECRET not in text


async def test_a_role_that_may_not_view_revisions_is_told_so(
    bookstack: BookStackInstance, admin_client: httpx2.Client, sandbox_book: int
) -> None:
    _require_revisions(admin_client)
    # The fixture creates the viewer's role with its own permissions, `revision-view-all` not
    # among them (BookStack 26.05 gave it only to the roles that existed then).
    page = _create(admin_client, "/pages", book_id=sandbox_book, name="Viewed", markdown="Text.")
    [revision_id] = _revision_ids(admin_client, page["id"])

    async with _mcp(bookstack, bookstack.viewer) as mcp:
        listed = await error(mcp, "list_page_revisions", page_id=page["id"])
        read = await error(mcp, "read_page_revision", page_id=page["id"], revision_id=revision_id)

    for text in (listed, read):
        assert "HTTP 403" in text
        assert PERMISSION_HINT in text
