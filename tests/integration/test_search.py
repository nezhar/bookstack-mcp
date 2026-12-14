"""The `search` tool against a real BookStack."""

from __future__ import annotations

import asyncio
import functools
import re
import uuid
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass
from typing import Any

import httpx2
import pytest
from fastmcp import Client

from bookstack_mcp.__main__ import fallback_system, late_system
from bookstack_mcp.client import BookStackClient
from bookstack_mcp.config import Settings
from bookstack_mcp.server import build_server
from bookstack_mcp.tools.search import search

from .conftest import ADMIN_EMAIL, BookStackInstance, Credentials, _expect, api

pytestmark = pytest.mark.integration

ADMIN_PASSWORD = "password"  # noqa: S105 - the test instance's default admin password
MISSING = 999_999_999


@asynccontextmanager
async def _mcp(
    bookstack: BookStackInstance, credentials: Credentials
) -> AsyncIterator[Client[Any]]:
    async with BookStackClient(
        bookstack.base_url, credentials.token_id, credentials.token_secret
    ) as client:
        settings = Settings(
            url=bookstack.base_url,
            token_id=credentials.token_id,
            token_secret=credentials.token_secret,
            _env_file=None,
        )
        server = build_server(settings, client, await client.system(), tools=[search])
        async with Client(server) as mcp:
            yield mcp


@dataclass(frozen=True)
class Corpus:
    book_id: int
    word: str
    draft_id: int
    plain_id: int
    scoped_search: bool


def _create_page(admin: httpx2.Client, book_id: int, name: str, **extra: Any) -> int:
    response = api(admin, "POST", "/pages", json={"book_id": book_id, "name": name, **extra})
    assert response.status_code == 200, response.text
    return int(response.json()["id"])


@pytest.fixture
def corpus(admin_client: httpx2.Client, sandbox_book: int) -> Corpus:
    """Two pages sharing a unique word, one tagged status=draft."""
    word = f"zq{uuid.uuid4().hex[:12]}"
    draft_id = _create_page(
        admin_client,
        sandbox_book,
        f"Draft {word}",
        markdown=f"The {word} draft page.",
        tags=[{"name": "status", "value": "draft"}],
    )
    plain_id = _create_page(
        admin_client, sandbox_book, f"Plain {word}", markdown=f"The {word} plain page."
    )
    version = api(admin_client, "GET", "/system").json()["version"]
    major, minor = (int(p) for p in version.lstrip("v").split(".")[:2])
    return Corpus(sandbox_book, word, draft_id, plain_id, (major, minor) >= (26, 9))


async def _search(mcp: Client[Any], **args: Any) -> dict[str, Any]:
    result = await mcp.call_tool("search", args)
    assert result.structured_content is not None
    return dict(result.structured_content)


async def test_tag_filter_finds_the_tagged_page(
    bookstack: BookStackInstance, corpus: Corpus
) -> None:
    async with _mcp(bookstack, bookstack.admin) as mcp:
        data = await _search(mcp, query=f"{corpus.word} [status=draft]")
    assert [r["id"] for r in data["results"]] == [corpus.draft_id]
    [hit] = data["results"]
    assert hit["type"] == "page"
    assert {"name": "status", "value": "draft"} in hit["tags"]
    assert hit["book"]["id"] == corpus.book_id
    assert hit["url"]
    assert "<" not in hit["preview"]


async def test_like_tag_operator_needs_no_spaces(
    bookstack: BookStackInstance, corpus: Corpus
) -> None:
    # The description's advice: BookStack keeps spaces around the operator as part of the
    # tag name and value, so the spaced form may not match.
    async with _mcp(bookstack, bookstack.admin) as mcp:
        spaceless = await _search(mcp, query=f"{corpus.word} [statuslikedra%]")
        spaced = await _search(mcp, query=f"{corpus.word} [status like dra%]")
        # A space only before the operator stays at the end of the name, which MySQL's
        # PAD SPACE comparison ignores: this one still matches.
        trailing = await _search(mcp, query=f"{corpus.word} [status =draft]")
    assert [r["id"] for r in spaceless["results"]] == [corpus.draft_id]
    assert spaced["results"] == []
    assert [r["id"] for r in trailing["results"]] == [corpus.draft_id]


async def test_punctuated_word_must_appear(bookstack: BookStackInstance, corpus: Corpus) -> None:
    async with _mcp(bookstack, bookstack.admin) as mcp:
        either = await _search(mcp, query=f"{corpus.word} nosuchword")
        punctuated = await _search(mcp, query=f"{corpus.word} no:such")
    assert {corpus.draft_id, corpus.plain_id} <= {r["id"] for r in either["results"]}
    assert punctuated["results"] == []


async def test_phrases_past_the_fourth_are_ignored(
    bookstack: BookStackInstance, corpus: Corpus
) -> None:
    async with _mcp(bookstack, bookstack.admin) as mcp:
        three = await _search(mcp, query=f'"{corpus.word}" "draft" "nosuchphrase"')
        five = await _search(mcp, query=f'"{corpus.word}" "draft" "page" "The" "nosuchphrase"')
    assert three["results"] == []
    assert [r["id"] for r in five["results"]] == [corpus.draft_id]


async def test_type_filter_and_word(bookstack: BookStackInstance, corpus: Corpus) -> None:
    async with _mcp(bookstack, bookstack.admin) as mcp:
        # Plain words are OR'ed in BookStack and can't be negated; a phrase can.
        data = await _search(mcp, query=f'{{type:page}} {corpus.word} -"draft"')
    assert [r["id"] for r in data["results"]] == [corpus.plain_id]
    assert data["total"] == 1
    assert data["has_more"] is False


async def test_book_scope(
    bookstack: BookStackInstance, admin_client: httpx2.Client, corpus: Corpus
) -> None:
    other = api(admin_client, "POST", "/books", json={"name": f"it-{uuid.uuid4().hex}"}).json()
    try:
        outside = _create_page(
            admin_client, other["id"], f"Outside {corpus.word}", markdown=corpus.word
        )
        async with _mcp(bookstack, bookstack.admin) as mcp:
            if not corpus.scoped_search:
                result = await mcp.call_tool(
                    "search",
                    {"query": corpus.word, "book_id": corpus.book_id},
                    raise_on_error=False,
                )
                assert result.is_error
                assert "26.09" in result.content[0].text  # type: ignore[union-attr]
                return
            everywhere = await _search(mcp, query=corpus.word)
            scoped = await _search(mcp, query=corpus.word, book_id=corpus.book_id)
        assert outside in {r["id"] for r in everywhere["results"]}
        ids = {r["id"] for r in scoped["results"]}
        assert {corpus.draft_id, corpus.plain_id} <= ids
        assert outside not in ids
    finally:
        api(admin_client, "DELETE", f"/books/{other['id']}")


async def test_book_scope_follows_a_version_read_after_startup(
    bookstack: BookStackInstance, corpus: Corpus
) -> None:
    # The server started without BookStack's version, as when /api/system did not answer in
    # time, and asks for it again in the background.
    creds = bookstack.admin
    async with BookStackClient(bookstack.base_url, creds.token_id, creds.token_secret) as client:
        settings = Settings(
            url=bookstack.base_url,
            token_id=creds.token_id,
            token_secret=creds.token_secret,
            _env_file=None,
        )
        server = build_server(
            settings,
            client,
            fallback_system(settings),
            tools=[search],
            late_system=functools.partial(late_system, settings, client),
        )
        args = {"query": corpus.word, "book_id": corpus.book_id}
        async with asyncio.timeout(60), Client(server) as mcp:
            while True:
                result = await mcp.call_tool("search", args, raise_on_error=False)
                text = result.content[0].text if result.is_error else ""
                if "could not tell BookStack's version" not in text:
                    break
                await asyncio.sleep(0.1)
    if corpus.scoped_search:
        assert not result.is_error
        assert result.structured_content is not None
        ids = {r["id"] for r in result.structured_content["results"]}
        assert {corpus.draft_id, corpus.plain_id} <= ids
    else:
        assert "this instance runs v26.05" in text


async def test_viewer_gets_results(bookstack: BookStackInstance, corpus: Corpus) -> None:
    async with _mcp(bookstack, bookstack.viewer) as mcp:
        data = await _search(mcp, query=corpus.word)
    assert {corpus.draft_id, corpus.plain_id} <= {r["id"] for r in data["results"]}


async def _error(mcp: Client[Any], **args: Any) -> str:
    result = await mcp.call_tool("search", args, raise_on_error=False)
    assert result.is_error, args
    return str(result.content[0].text)  # type: ignore[union-attr]


@contextmanager
def _web_session(bookstack: BookStackInstance) -> Iterator[httpx2.Client]:
    """BookStack's web UI, logged in as the admin, to open the links the tools return."""
    with httpx2.Client(base_url=bookstack.base_url, follow_redirects=True, timeout=30.0) as web:
        form = web.get("/login")
        token = re.search(r'name="_token"\s+value="([^"]+)"', form.text)
        assert token is not None, form.text[:500]
        fields = {"_token": token.group(1), "email": ADMIN_EMAIL, "password": ADMIN_PASSWORD}
        landed = web.post("/login", data=fields)
        assert landed.status_code == 200, landed.text[:500]
        assert landed.url.path != "/login", "the admin could not log in"
        yield web


async def test_hit_url_opens_the_page(bookstack: BookStackInstance, corpus: Corpus) -> None:
    async with _mcp(bookstack, bookstack.admin) as mcp:
        data = await _search(mcp, query=f"{corpus.word} {{type:page}} [status=draft]")
    [hit] = data["results"]
    assert hit["url"].startswith(f"{bookstack.base_url}/")
    with _web_session(bookstack) as web:
        page = web.get(hit["url"])
    assert page.status_code == 200
    assert str(page.url) == hit["url"]
    assert f"Draft {corpus.word}" in page.text


async def test_chapter_scope(
    bookstack: BookStackInstance, admin_client: httpx2.Client, corpus: Corpus
) -> None:
    chapter = _expect(
        api(
            admin_client,
            "POST",
            "/chapters",
            json={"book_id": corpus.book_id, "name": f"Chapter {corpus.word}"},
        ),
        200,
    )
    page = {"chapter_id": chapter["id"], "name": f"Chaptered {corpus.word}", "markdown": "x"}
    inside = _expect(api(admin_client, "POST", "/pages", json=page), 200)["id"]
    async with _mcp(bookstack, bookstack.admin) as mcp:
        if not corpus.scoped_search:
            message = await _error(mcp, query=corpus.word, chapter_id=chapter["id"])
            assert "26.09" in message
            return
        data = await _search(mcp, query=corpus.word, chapter_id=chapter["id"])
    # A chapter holds pages only: the book's other pages and the chapter itself stay out.
    assert [(r["type"], r["id"]) for r in data["results"]] == [("page", inside)]
    assert (data["total"], data["has_more"]) == (1, False)
    assert data["results"][0]["chapter"]["id"] == chapter["id"]


async def test_missing_or_hidden_book_or_chapter_fails(
    bookstack: BookStackInstance, admin_client: httpx2.Client, corpus: Corpus
) -> None:
    if not corpus.scoped_search:
        pytest.skip("searching inside a book or chapter needs BookStack 26.09")
    hidden = _expect(
        api(admin_client, "POST", "/books", json={"name": f"it-{uuid.uuid4().hex}"}), 200
    )["id"]
    try:
        _create_page(admin_client, hidden, f"Hidden {corpus.word}", markdown=corpus.word)
        # Nobody but admins may see the book.
        denied = dict.fromkeys(("inheriting", "view", "create", "update", "delete"), False)
        restricted = api(
            admin_client,
            "PUT",
            f"/content-permissions/book/{hidden}",
            json={"fallback_permissions": denied},
        )
        assert restricted.status_code == 200, restricted.text

        # BookStack itself does not look the book or chapter up: it finds nothing.
        with bookstack.client(bookstack.viewer) as viewer:
            for path in (f"/search/book/{MISSING}", f"/search/chapter/{MISSING}"):
                raw = _expect(api(viewer, "GET", path, params={"query": corpus.word}), 200)
                assert (raw["data"], raw["total"]) == ([], 0)
            raw = _expect(
                api(viewer, "GET", f"/search/book/{hidden}", params={"query": corpus.word}), 200
            )
            assert raw["total"] == 0

        async with _mcp(bookstack, bookstack.viewer) as mcp:
            missing_book = await _error(mcp, query=corpus.word, book_id=MISSING)
            missing_chapter = await _error(mcp, query=corpus.word, chapter_id=MISSING)
            hidden_book = await _error(mcp, query=corpus.word, book_id=hidden)
            none_found = await _search(mcp, query=f"nothing{corpus.word}", book_id=corpus.book_id)
        async with _mcp(bookstack, bookstack.admin) as mcp:
            found = await _search(mcp, query=corpus.word, book_id=hidden)
    finally:
        api(admin_client, "DELETE", f"/books/{hidden}")

    assert missing_book.startswith("BookStack error (HTTP 404): ")
    assert hidden_book == missing_book == missing_chapter
    assert (none_found["results"], none_found["total"]) == ([], 0)
    assert found["total"] == 1
