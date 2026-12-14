"""create_page against a real BookStack, through the MCP protocol."""

from __future__ import annotations

import secrets
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from typing import Any

import httpx2
import pytest
from fastmcp import Client

from bookstack_mcp.client import BookStackClient, parse_version
from bookstack_mcp.config import Settings
from bookstack_mcp.server import build_server
from bookstack_mcp.tools.create_page import DEFAULT_CHANGELOG, NAME_MAX_CHARS, create_page

from .conftest import BookStackInstance, Credentials, _expect, _provision_token, api

pytestmark = pytest.mark.integration

# A role that may create pages but not change the page editor ("editor-change").
AUTHOR = Credentials("bsmcp-it-author-000000000000000", "bsmcp-it-author-secret-00000000")
AUTHOR_EMAIL = "author@example.test"
AUTHOR_ROLE = "MCP Author without editor-change"
AUTHOR_PERMISSIONS = [
    "access-api",
    "bookshelf-view-all",
    "book-view-all",
    "chapter-view-all",
    "page-view-all",
    "page-create-all",
]
INITIAL_REVISION = "Initial publish"
"""BookStack's own revision note for a new page (`entities.pages_initial_revision`)."""


@asynccontextmanager
async def _mcp(bookstack: BookStackInstance, credentials: Credentials) -> AsyncIterator[Client]:
    async with BookStackClient(
        bookstack.base_url, credentials.token_id, credentials.token_secret
    ) as client:
        settings = Settings(
            url=bookstack.base_url,
            token_id=credentials.token_id,
            token_secret=credentials.token_secret,
            _env_file=None,
        )
        server = build_server(settings, client, await client.system(), tools=[create_page])
        async with Client(server) as mcp:
            yield mcp


@pytest.fixture
async def admin_mcp(bookstack: BookStackInstance) -> AsyncIterator[Client]:
    async with _mcp(bookstack, bookstack.admin) as mcp:
        yield mcp


@pytest.fixture(scope="module")
def author(admin_client: httpx2.Client) -> Credentials:
    """A user whose role lacks "editor-change", with an API token."""
    roles = api(admin_client, "GET", "/roles", params={"filter[display_name]": AUTHOR_ROLE})
    found = _expect(roles, 200)["data"]
    if found:
        role_id = found[0]["id"]
    else:
        body = {"display_name": AUTHOR_ROLE, "permissions": AUTHOR_PERMISSIONS}
        role_id = _expect(api(admin_client, "POST", "/roles", json=body), 200)["id"]
    users = api(admin_client, "GET", "/users", params={"filter[email]": AUTHOR_EMAIL})
    if not _expect(users, 200)["data"]:
        body = {
            "name": "MCP Author",
            "email": AUTHOR_EMAIL,
            "password": secrets.token_urlsafe(18),
            "roles": [role_id],
        }
        _expect(api(admin_client, "POST", "/users", json=body), 200)
    _provision_token(AUTHOR_EMAIL, AUTHOR)
    return AUTHOR


def _version(admin_client: httpx2.Client) -> tuple[int, int, int]:
    return parse_version(api(admin_client, "GET", "/system").json()["version"])


def _has_changelog(admin_client: httpx2.Client) -> bool:
    return _version(admin_client) >= (26, 9, 0)


def _revision_summary(tinker: Callable[[str], str], page_id: int) -> str:
    """The note of the page's latest revision. BookStack 26.12 renamed the column `summary` to
    `changelog` and moved update drafts out of `page_revisions`, dropping its `type`
    (migrations 2026_11_26_093045_rename_summary_to_changelog and
    2026_11_01_111505_split_page_drafts_from_revisions)."""
    output = tinker(
        "$has = fn ($column) => \\Illuminate\\Support\\Facades\\Schema::hasColumn("
        '"page_revisions", $column);'
        "$query = \\BookStack\\Entities\\Models\\PageRevision::query()"
        f'->where("page_id", {page_id});'
        'if ($has("type")) { $query->where("type", "version"); }'
        'echo $query->orderByDesc("id")->value($has("changelog") ? "changelog" : "summary");'
    )
    return output.strip().splitlines()[-1]


def _system_editor(tinker: Callable[[str], str]) -> str:
    """The instance's default editor: its "app-editor" setting, as BookStack reads it. From 26.12
    a fresh install sets it to the new WYSIWYG editor
    (migration 2026_11_03_122945_set_default_editor_for_new_instances); an upgraded one keeps
    its setting."""
    output = tinker("echo \\BookStack\\Entities\\Tools\\PageEditorType::getSystemDefault()->value;")
    return output.strip().splitlines()[-1]


async def _create(mcp: Client, **args: Any) -> dict[str, Any]:
    result = await mcp.call_tool("create_page", args)
    content: dict[str, Any] = result.structured_content
    return content


def _read(admin_client: httpx2.Client, page_id: int) -> dict[str, Any]:
    response = api(admin_client, "GET", f"/pages/{page_id}")
    assert response.status_code == 200, response.text
    page: dict[str, Any] = response.json()
    return page


async def test_markdown_page_in_book(
    admin_mcp: Client, admin_client: httpx2.Client, sandbox_book: int
) -> None:
    created = await _create(admin_mcp, name="Markdown page", book_id=sandbox_book, markdown="# Hi")
    assert created["source_field"] == "markdown"
    assert created["book_id"] == sandbox_book
    assert created["chapter_id"] is None
    assert created["url"].endswith(f"/link/{created['page_id']}")

    page = _read(admin_client, created["page_id"])
    assert page["markdown"] == "# Hi"
    assert page["editor"] == created["editor"]
    assert page["updated_at"] == created["updated_at"]


async def test_html_page_in_chapter(
    admin_mcp: Client, admin_client: httpx2.Client, sandbox_book: int
) -> None:
    chapter = api(admin_client, "POST", "/chapters", json={"book_id": sandbox_book, "name": "Ch"})
    assert chapter.status_code == 200, chapter.text
    chapter_id = chapter.json()["id"]

    created = await _create(
        admin_mcp, name="HTML page", chapter_id=chapter_id, html="<p>Hello there</p>"
    )
    assert created["source_field"] == "html"
    assert created["chapter_id"] == chapter_id
    assert created["book_id"] == sandbox_book

    page = _read(admin_client, created["page_id"])
    assert page["markdown"] == ""
    assert "Hello there" in page["raw_html"]


async def test_page_from_template_copies_stored_content(
    admin_mcp: Client, admin_client: httpx2.Client, sandbox_book: int
) -> None:
    template = await _create(
        admin_mcp, name="Template", book_id=sandbox_book, markdown="## Steps\n\n1. One"
    )
    created = await _create(
        admin_mcp, name="From template", book_id=sandbox_book, template_page_id=template["page_id"]
    )
    assert created["source_field"] == "markdown"
    assert _read(admin_client, created["page_id"])["markdown"] == "## Steps\n\n1. One"


async def test_tags_round_trip(
    admin_mcp: Client, admin_client: httpx2.Client, sandbox_book: int
) -> None:
    tags = [{"name": "team", "value": "ops"}, {"name": "reviewed", "value": ""}]
    created = await _create(admin_mcp, name="Tagged", book_id=sandbox_book, markdown="x", tags=tags)
    page = _read(admin_client, created["page_id"])
    assert sorted((t["name"], t["value"]) for t in page["tags"]) == [
        ("reviewed", ""),
        ("team", "ops"),
    ]


async def test_changelog_is_the_revision_summary(
    admin_mcp: Client,
    admin_client: httpx2.Client,
    sandbox_book: int,
    tinker: Callable[[str], str],
) -> None:
    created = await _create(
        admin_mcp, name="Noted", book_id=sandbox_book, markdown="x", changelog="First draft"
    )
    summary = _revision_summary(tinker, created["page_id"])
    if _has_changelog(admin_client):
        assert created["notes"] == []
        assert summary == "First draft"
    else:
        # BookStack 26.05 has no changelog field: the page is created, and the result says
        # the note was not saved.
        [note] = created["notes"]
        assert "26.09" in note
        assert summary == INITIAL_REVISION
    assert _read(admin_client, created["page_id"])["markdown"] == "x"


async def test_default_revision_note(
    admin_mcp: Client,
    admin_client: httpx2.Client,
    sandbox_book: int,
    tinker: Callable[[str], str],
) -> None:
    created = await _create(admin_mcp, name="Unnoted", book_id=sandbox_book, markdown="x")
    assert created["notes"] == []
    expected = DEFAULT_CHANGELOG if _has_changelog(admin_client) else INITIAL_REVISION
    assert _revision_summary(tinker, created["page_id"]) == expected


async def test_markdown_without_editor_change_permission_is_noted(
    bookstack: BookStackInstance,
    admin_mcp: Client,
    admin_client: httpx2.Client,
    sandbox_book: int,
    author: Credentials,
    tinker: Callable[[str], str],
) -> None:
    async with _mcp(bookstack, author) as mcp:
        created = await _create(mcp, name="Author page", book_id=sandbox_book, markdown="# Hi")
    page = _read(admin_client, created["page_id"])
    # BookStack stores the markdown but keeps its default editor for this role.
    assert page["markdown"] == "# Hi"
    assert created["editor"] == page["editor"] == _system_editor(tinker)
    assert created["source_field"] == "markdown"
    [note] = created["notes"]
    assert "editor-change" in note
    assert "WYSIWYG" in note

    admins = await _create(admin_mcp, name="Admin page", book_id=sandbox_book, markdown="# Hi")
    assert admins["editor"] == "markdown"
    assert admins["notes"] == []


async def test_viewer_gets_a_permission_error(
    bookstack: BookStackInstance, sandbox_book: int
) -> None:
    async with _mcp(bookstack, bookstack.viewer) as mcp:
        result = await mcp.call_tool(
            "create_page",
            {"name": "Nope", "book_id": sandbox_book, "markdown": "x"},
            raise_on_error=False,
        )
    assert result.is_error
    assert "HTTP 403" in result.content[0].text


async def test_blank_name_returns_bookstack_field_error(
    admin_mcp: Client, sandbox_book: int
) -> None:
    # The schema requires a non-empty name; BookStack trims it and reports the field error.
    result = await admin_mcp.call_tool(
        "create_page",
        {"name": "   ", "book_id": sandbox_book, "markdown": "x"},
        raise_on_error=False,
    )
    assert result.is_error
    assert "Field errors: name:" in result.content[0].text


def test_bookstack_cuts_long_names_and_drops_blank_tags(
    admin_client: httpx2.Client, sandbox_book: int
) -> None:
    # Why create_page refuses these: BookStack accepts them and silently stores something else.
    body = {
        "book_id": sandbox_book,
        "name": "n" * 200,
        "markdown": "x",
        "tags": [
            {"name": "t" * 200, "value": "v" * 200},
            {"name": "   ", "value": "blank"},
            {"name": "0", "value": "zero"},
        ],
    }
    response = api(admin_client, "POST", "/pages", json=body)
    assert response.status_code == 200, response.text
    page = _read(admin_client, response.json()["id"])
    assert page["name"] == "n" * NAME_MAX_CHARS
    assert [(t["name"], t["value"]) for t in page["tags"]] == [
        ("t" * NAME_MAX_CHARS, "v" * NAME_MAX_CHARS)
    ]


async def test_longest_names_are_kept_whole(
    admin_mcp: Client, admin_client: httpx2.Client, sandbox_book: int
) -> None:
    tags = [{"name": "t" * NAME_MAX_CHARS, "value": "v" * NAME_MAX_CHARS}]
    created = await _create(
        admin_mcp, name="n" * NAME_MAX_CHARS, book_id=sandbox_book, markdown="x", tags=tags
    )
    page = _read(admin_client, created["page_id"])
    assert page["name"] == created["name"] == "n" * NAME_MAX_CHARS
    assert [{"name": t["name"], "value": t["value"]} for t in page["tags"]] == tags


async def test_names_count_once_bookstack_trims_them(
    admin_mcp: Client, admin_client: httpx2.Client, sandbox_book: int
) -> None:
    # BookStack trims Unicode whitespace and invisible characters from both ends before it
    # stores or drops anything, but keeps U+001C to U+001F.
    longest = {"name": "t" * NAME_MAX_CHARS, "value": "v" * NAME_MAX_CHARS}
    body = {
        "book_id": sandbox_book,
        "name": "\u3000 " + "n" * NAME_MAX_CHARS + "\u200b",
        "markdown": "x",
        "tags": [
            {"name": "\u2003" + longest["name"], "value": longest["value"] + "\ufeff "},
            {"name": "\u200b", "value": "zero width"},
            {"name": "\ufeff\u00ad", "value": "invisible"},
            {"name": "\x1c", "value": "kept"},
        ],
    }
    response = api(admin_client, "POST", "/pages", json=body)
    assert response.status_code == 200, response.text
    page = _read(admin_client, response.json()["id"])
    assert page["name"] == "n" * NAME_MAX_CHARS
    assert sorted((t["name"], t["value"]) for t in page["tags"]) == sorted(
        [(longest["name"], longest["value"]), ("\x1c", "kept")]
    )

    padded = [body["tags"][0], body["tags"][3]]
    created = await _create(
        admin_mcp, name=body["name"], book_id=sandbox_book, markdown="x", tags=padded
    )
    stored = _read(admin_client, created["page_id"])
    assert stored["name"] == "n" * NAME_MAX_CHARS
    assert sorted((t["name"], t["value"]) for t in stored["tags"]) == sorted(
        [(longest["name"], longest["value"]), ("\x1c", "kept")]
    )
    refused = await admin_mcp.call_tool(
        "create_page",
        {"name": "Blank tag", "book_id": sandbox_book, "markdown": "x", "tags": [body["tags"][1]]},
        raise_on_error=False,
    )
    assert refused.is_error
