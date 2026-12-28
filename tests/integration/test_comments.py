"""list_comments and add_comment against a real BookStack: threads, replies, archiving, anchors.

Expected refs come from BookStack's page view code (resources/js/components/pointer.ts and
resources/js/services/dom.ts), run on the same markup; see tests/unit/test_anchor.py.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from typing import Any

import httpx2
import pytest
from fastmcp import Client

from bookstack_mcp.client import BookStackClient
from bookstack_mcp.config import Settings
from bookstack_mcp.content.anchor import PageText, find_anchor, hash_text, resolve
from bookstack_mcp.server import build_server
from bookstack_mcp.tools import discover_tools

from .conftest import BookStackInstance, Credentials, _expect, api

pytestmark = pytest.mark.integration

STORED_REF = re.compile(r"^bkmrk-(.*?):\d+:(\d*-\d*)?$")
"""The pattern BookStack's `CommentRepo::create` stores refs for."""
SECRET = "Outside-only salary table"  # noqa: S105 - page text that must never leak
PAGE_HTML = (
    '<p id="bkmrk-intro">Hello world, this is the intro.</p>'
    '<p id="bkmrk-e">Emoji 😀 test and café crème</p>'
)


@asynccontextmanager
async def mcp_client(
    bookstack: BookStackInstance, *, scope: str | None = None, creds: Credentials | None = None
) -> AsyncIterator[Client[Any]]:
    creds = creds or bookstack.admin
    async with BookStackClient(bookstack.base_url, creds.token_id, creds.token_secret) as client:
        settings = Settings(
            url=bookstack.base_url,
            token_id=creds.token_id,
            token_secret=creds.token_secret,
            toolsets="core,collab",
            scope=scope,
            _env_file=None,
        )
        server = build_server(settings, client, await client.system(), tools=discover_tools())
        async with Client(server) as mcp:
            yield mcp


async def call(mcp: Client[Any], tool: str, **args: Any) -> dict[str, Any]:
    result = await mcp.call_tool(tool, args, raise_on_error=False)
    assert not result.is_error, result.content
    assert result.structured_content is not None
    return dict(result.structured_content)


def by_id(comments: list[dict[str, Any]]) -> dict[int, dict[str, Any]]:
    """Comments by id: BookStack orders threads by creation time, which can tie."""
    return {comment["id"]: comment for comment in comments}


async def error(mcp: Client[Any], tool: str, **args: Any) -> str:
    result = await mcp.call_tool(tool, args, raise_on_error=False)
    assert result.is_error, f"{tool} succeeded: {result.structured_content}"
    return str(result.content[0].text)  # type: ignore[union-attr]


def create_page(admin: httpx2.Client, book_id: int, **content: str) -> int:
    body = {"book_id": book_id, "name": f"Comments {uuid.uuid4().hex[:8]}", **content}
    return int(_expect(api(admin, "POST", "/pages", json=body), 200)["id"])


def post_comment(admin: httpx2.Client, page_id: int, html: str, **extra: Any) -> dict[str, Any]:
    body = {"page_id": page_id, "html": html, **extra}
    comment: dict[str, Any] = _expect(api(admin, "POST", "/comments", json=body), 200)
    return comment


def read_comment(admin: httpx2.Client, comment_id: int) -> dict[str, Any]:
    comment: dict[str, Any] = _expect(api(admin, "GET", f"/comments/{comment_id}"), 200)
    return comment


def page_comments(admin: httpx2.Client, page_id: int) -> dict[str, Any]:
    page = _expect(api(admin, "GET", f"/pages/{page_id}"), 200)
    comments: dict[str, Any] = page["comments"]
    return comments


# -- listing ---------------------------------------------------------------------------


async def test_list_comments_shows_a_thread(
    bookstack: BookStackInstance, admin_client: httpx2.Client, sandbox_book: int
) -> None:
    page_id = create_page(admin_client, sandbox_book, html=PAGE_HTML)
    first = post_comment(admin_client, page_id, "<p>First <strong>point</strong> &amp; more</p>")
    reply = post_comment(admin_client, page_id, "<p>A reply</p>", reply_to=first["local_id"])
    second = post_comment(admin_client, page_id, "<p>Second thread</p>")
    author = read_comment(admin_client, first["id"])["created_by"]["name"]

    async with mcp_client(bookstack) as mcp:
        out = await call(mcp, "list_comments", page_id=page_id)

    assert (out["page_id"], out["threads"], out["archived_threads"]) == (page_id, 2, 0)
    threads = by_id(out["comments"])
    assert set(threads) == {first["id"], second["id"]}
    thread, other = threads[first["id"]], threads[second["id"]]
    assert (thread["id"], thread["local_id"], thread["parent_id"]) == (
        first["id"],
        first["local_id"],
        None,
    )
    assert thread["text"] == "First point & more"
    assert thread["author"] == author
    assert (thread["quote"], thread["quote_status"], thread["archived"]) == (None, None, False)
    [answer] = thread["replies"]
    assert (answer["id"], answer["parent_id"], answer["text"]) == (
        reply["id"],
        first["local_id"],
        "A reply",
    )
    assert (other["id"], other["text"], other["replies"]) == (second["id"], "Second thread", [])


# -- commenting and replying -----------------------------------------------------------


async def test_add_comment_and_reply(
    bookstack: BookStackInstance, admin_client: httpx2.Client, sandbox_book: int
) -> None:
    page_id = create_page(admin_client, sandbox_book, html=PAGE_HTML)
    async with mcp_client(bookstack) as mcp:
        added = await call(
            mcp, "add_comment", page_id=page_id, text="Is <b>this</b> & that right?\nSecond line"
        )
        replied = await call(
            mcp, "add_comment", page_id=page_id, text="Yes.", reply_to=added["local_id"]
        )
        unknown = await error(mcp, "add_comment", page_id=page_id, text="x", reply_to=999)
        listed = await call(mcp, "list_comments", page_id=page_id)

    stored = read_comment(admin_client, added["id"])
    assert stored["html"].count("<p>") == 2
    assert "Is &lt;b&gt;this&lt;/b&gt; &amp; that right?" in stored["html"]
    assert [r["id"] for r in stored["replies"]] == [replied["id"]]
    assert stored["replies"][0]["parent_id"] == added["local_id"] == replied["parent_id"]
    assert unknown.startswith(f"Page {page_id} has no comment #999")
    [thread] = listed["comments"]
    assert thread["text"] == "Is <b>this</b> & that right?\nSecond line"
    assert [r["text"] for r in thread["replies"]] == ["Yes."]
    assert added["url"].endswith(f"/link/{page_id}#comment{added['local_id']}")


async def test_bookstack_drops_an_unknown_reply_to(
    admin_client: httpx2.Client, sandbox_book: int
) -> None:
    # Why add_comment checks reply_to itself: BookStack makes such a reply a new thread.
    page_id = create_page(admin_client, sandbox_book, html=PAGE_HTML)
    comment = post_comment(admin_client, page_id, "<p>Orphan</p>", reply_to=999)
    assert comment["parent_id"] is None


async def test_add_comment_needs_the_create_comments_permission(
    bookstack: BookStackInstance, admin_client: httpx2.Client, sandbox_book: int
) -> None:
    page_id = create_page(admin_client, sandbox_book, html=PAGE_HTML)
    async with mcp_client(bookstack, creds=bookstack.viewer) as mcp:
        message = await error(mcp, "add_comment", page_id=page_id, text="x")
        listed = await call(mcp, "list_comments", page_id=page_id)
    assert message.startswith("BookStack error (HTTP 403)")
    assert listed["comments"] == []
    assert page_comments(admin_client, page_id)["active"] == []


# -- archiving -------------------------------------------------------------------------


async def test_archive_and_unarchive_a_thread(
    bookstack: BookStackInstance, admin_client: httpx2.Client, sandbox_book: int
) -> None:
    page_id = create_page(admin_client, sandbox_book, html=PAGE_HTML)
    first = post_comment(admin_client, page_id, "<p>Thread</p>")
    reply = post_comment(admin_client, page_id, "<p>Reply</p>", reply_to=first["local_id"])

    async with mcp_client(bookstack) as mcp:
        archived = await call(
            mcp, "add_comment", page_id=page_id, archive_comment_id=first["id"], archived=True
        )
        active = await call(mcp, "list_comments", page_id=page_id)
        everything = await call(mcp, "list_comments", page_id=page_id, include_archived=True)
        refused = await error(
            mcp, "add_comment", page_id=page_id, archive_comment_id=reply["id"], archived=False
        )
        assert read_comment(admin_client, first["id"])["archived"] is True
        restored = await call(
            mcp, "add_comment", page_id=page_id, archive_comment_id=first["id"], archived=False
        )

    assert (archived["archived"], archived["written"]) == (True, True)
    assert (active["comments"], active["threads"], active["archived_threads"]) == ([], 0, 1)
    [thread] = everything["comments"]
    assert (thread["id"], thread["archived"]) == (first["id"], True)
    assert [r["id"] for r in thread["replies"]] == [reply["id"]]
    assert refused.startswith(f"Comment {reply['id']} is a reply")
    assert (restored["archived"], restored["written"]) == (False, True)
    assert read_comment(admin_client, first["id"])["archived"] is False
    assert read_comment(admin_client, reply["id"])["archived"] is False


# -- anchors ---------------------------------------------------------------------------


async def test_anchored_comment_is_stored_and_resolves(
    bookstack: BookStackInstance, admin_client: httpx2.Client, sandbox_book: int
) -> None:
    page_id = create_page(admin_client, sandbox_book, html=PAGE_HTML)
    async with mcp_client(bookstack) as mcp:
        intro = await call(mcp, "add_comment", page_id=page_id, text="Reword?", quote="the intro")
        emoji = await call(
            mcp, "add_comment", page_id=page_id, text="Accents", quote="test and café"
        )
        listed = await call(mcp, "list_comments", page_id=page_id)

        # Once the anchored paragraph changes, the anchor is outdated, as in the page view.
        changed = PAGE_HTML.replace("this is the intro", "this was the intro")
        _expect(api(admin_client, "PUT", f"/pages/{page_id}", json={"html": changed}), 200)
        after = await call(mcp, "list_comments", page_id=page_id)

    # The refs BookStack's page view makes for these selections.
    assert read_comment(admin_client, intro["id"])["content_ref"] == (
        "bkmrk-intro:2128300845090979:21-30"
    )
    assert read_comment(admin_client, emoji["id"])["content_ref"] == (
        "bkmrk-e:3008917372189702:9-22"
    )
    assert (intro["quote"], emoji["quote"]) == ("the intro", "test and café")
    threads = by_id(listed["comments"])
    assert (threads[intro["id"]]["quote"], threads[intro["id"]]["quote_status"]) == (
        "the intro",
        "resolved",
    )
    assert (threads[emoji["id"]]["quote"], threads[emoji["id"]]["quote_status"]) == (
        "test and café",
        "resolved",
    )
    threads = by_id(after["comments"])
    assert threads[intro["id"]]["quote_status"] == "outdated"
    assert threads[emoji["id"]]["quote_status"] == "resolved"


async def test_anchor_on_a_markdown_page(
    bookstack: BookStackInstance, admin_client: httpx2.Client, sandbox_book: int
) -> None:
    markdown = (
        "# Retention\n\nKeep logs for **six  months**, then delete them.\n\n- one\n- two\n\n"
        "```sh\nmake purge\n```\n"
    )
    page_id = create_page(admin_client, sandbox_book, markdown=markdown)
    async with mcp_client(bookstack) as mcp:
        added = await call(
            mcp, "add_comment", page_id=page_id, text="Too long?", quote="six months, then"
        )
        title = await call(mcp, "add_comment", page_id=page_id, text="Name", quote="Comments")
        code = await error(mcp, "add_comment", page_id=page_id, text="x", quote="make purge")
        listed = await call(mcp, "list_comments", page_id=page_id)

    ref = read_comment(admin_client, added["id"])["content_ref"]
    assert STORED_REF.match(ref), ref
    assert read_comment(admin_client, title["id"])["content_ref"].startswith("bkmrk-page-title:")
    # BookStack renders the fenced block as a <pre>, which its page view replaces.
    assert code.startswith("The quote is in a code block (<pre>)")
    threads = by_id(listed["comments"])
    assert (threads[added["id"]]["quote"], threads[added["id"]]["quote_status"]) == (
        "six months, then",
        "resolved",
    )
    assert (threads[title["id"]]["quote"], threads[title["id"]]["quote_status"]) == (
        "Comments",
        "resolved",
    )


# -- scope -----------------------------------------------------------------------------


@pytest.fixture
def scoped_books(admin_client: httpx2.Client) -> Iterator[tuple[int, int, int, int]]:
    """Books "read", "write" and "outside"; the outside book holds a page with SECRET.

    Returns the three book ids and the outside page's id.
    """
    word = uuid.uuid4().hex[:8]
    books: list[int] = []
    try:
        for kind in ("read", "write", "outside"):
            book = _expect(
                api(admin_client, "POST", "/books", json={"name": f"{kind} {word}"}), 200
            )
            books.append(int(book["id"]))
        outside_page = create_page(
            admin_client, books[2], html=f'<p id="bkmrk-salary">{SECRET} 4711</p>'
        )
        yield books[0], books[1], books[2], outside_page
    finally:
        for book_id in books:
            api(admin_client, "DELETE", f"/books/{book_id}")


async def test_comments_under_a_scope(
    bookstack: BookStackInstance,
    admin_client: httpx2.Client,
    scoped_books: tuple[int, int, int, int],
) -> None:
    read_book, write_book, _, outside_page = scoped_books
    scope = f"book:{read_book}=read,book:{write_book}=write"
    host_html = (
        '<p id="bkmrk-own">Our own text.</p>'
        f'<p id="bkmrk-inc">{{{{@{outside_page}}}}}</p>'
        '<p id="bkmrk-end">The end.</p>'
    )
    host = create_page(admin_client, write_book, html=host_html)
    read_page = create_page(admin_client, read_book, html=PAGE_HTML)
    page = _expect(api(admin_client, "GET", f"/pages/{host}"), 200)
    assert SECRET in page["html"]  # BookStack renders the include as the API user
    # A reader of the page view anchors a comment in the included text.
    included = find_anchor(PageText.parse(page["html"], title=page["name"]), SECRET)
    post_comment(admin_client, host, "<p>About the table</p>", content_ref=included.content_ref)

    async with mcp_client(bookstack, scope=scope) as mcp:
        listed = await call(mcp, "list_comments", page_id=host)
        secret_quote = await error(mcp, "add_comment", page_id=host, text="x", quote=SECRET)
        random_quote = await error(
            mcp, "add_comment", page_id=host, text="x", quote="Text that is nowhere"
        )
        below = await error(mcp, "add_comment", page_id=host, text="x", quote="The end.")
        own = await call(mcp, "add_comment", page_id=host, text="x", quote="own text")
        read_only = await error(mcp, "add_comment", page_id=read_page, text="x")
        outside = await error(mcp, "add_comment", page_id=outside_page, text="x")
        outside_list = await error(mcp, "list_comments", page_id=outside_page)
        missing = await error(mcp, "list_comments", page_id=999_999_999)

    [about] = listed["comments"]
    assert (about["quote"], about["quote_status"]) == (None, "missing")
    for out in (listed, secret_quote, random_quote, below, own, outside, outside_list):
        assert SECRET not in str(out)
    assert secret_quote == random_quote
    assert below.startswith("The quote is not above the page's first page include")
    assert own["quote"] == "own text"
    assert read_comment(admin_client, own["id"])["content_ref"].startswith("bkmrk-own:")
    assert read_only.startswith(f"Book {read_book} does not allow update on this server")
    assert outside == outside_list == missing
    assert page_comments(admin_client, read_page)["active"] == []
    assert page_comments(admin_client, outside_page)["active"] == []


async def test_template_includes_and_filtered_text_under_a_scope(
    bookstack: BookStackInstance,
    admin_client: httpx2.Client,
    scoped_books: tuple[int, int, int, int],
) -> None:
    read_book, write_book, _, outside_page = scoped_books
    scope = f"book:{read_book}=read,book:{write_book}=write"
    tag = f"{{{{@{outside_page}}}}}"
    template_page = create_page(
        admin_client,
        write_book,
        html=f'<p id="bkmrk-own">Our own text.</p><template>{tag}</template>'
        '<p id="bkmrk-end">The end.</p>',
    )
    button_page = create_page(
        admin_client,
        write_book,
        html='<p id="bkmrk-btn">Press <button>OK</button> to go on.</p>'
        f'<p id="bkmrk-inc">{tag}</p>',
    )
    # BookStack keeps the include tag inside the template, and resolves it when rendering.
    assert tag in _expect(api(admin_client, "GET", f"/pages/{template_page}"), 200)["raw_html"]
    shown = _expect(api(admin_client, "GET", f"/pages/{button_page}"), 200)
    assert "OK" not in shown["html"]  # the content filters removed the button

    async with mcp_client(bookstack, scope=scope) as mcp:
        below = await error(mcp, "add_comment", page_id=template_page, text="x", quote="The end.")
        own = await call(mcp, "add_comment", page_id=template_page, text="x", quote="own text")
        filtered = await error(mcp, "add_comment", page_id=button_page, text="x", quote="to go on")
    async with mcp_client(bookstack) as mcp:
        unscoped = await call(mcp, "add_comment", page_id=button_page, text="x", quote="to go on")

    assert below.startswith("The quote is not above the page's first page include")
    assert read_comment(admin_client, own["id"])["content_ref"].startswith("bkmrk-own:")
    assert "shows differently from its stored source" in filtered
    # Without a scope the page view's text is anchored to, as the page view hashes it.
    view = PageText.parse(shown["html"], title=shown["name"])
    element = view.by_id("bkmrk-btn")
    assert element is not None
    ref = read_comment(admin_client, unscoped["id"])["content_ref"]
    assert ref.startswith(f"bkmrk-btn:{hash_text(view.element_text(element))}:")


# Content BookStack's editors make, which its filters and HTMLPurifier show as stored.
ORDINARY_HTML = (
    '<h2 id="bkmrk-h">A <em>heading</em></h2>'
    '<p id="bkmrk-p">Some <strong>bold</strong>, <code>code</code> and '
    '<a href="https://example.com/x?a=1&amp;b=2" target="_blank">a link</a>.<br>Next line.</p>'
    '<ul id="bkmrk-ul">\n<li>One</li>\n<li>Two <a href="/books">here</a></li>\n</ul>'
    '<ol id="bkmrk-ol"><li><p>Step</p><ul><li>Nested</li></ul></li></ol>'
    '<table id="bkmrk-t">\n<colgroup><col width="50"></colgroup>\n<thead><tr><th>Head</th></tr>'
    "</thead>\n<tbody>\n<tr>\n<td>Cell <s>old</s></td>\n</tr>\n</tbody>\n</table>"
    '<blockquote id="bkmrk-q"><p>Quoted</p></blockquote>'
    '<pre id="bkmrk-pre"><code class="language-py">print(1)\n</code></pre>'
    '<ul id="bkmrk-tasks"><li><input type="checkbox" checked disabled> Task</li></ul>'
)
ORDINARY_QUOTES = {
    "A heading": "bkmrk-h",
    "bold, code and a link.Next": "bkmrk-p",
    "Two here": "bkmrk-ul",
    "Nested": "bkmrk-ol",
    "Cell old": "bkmrk-t",
    "Quoted": "bkmrk-q",
    "Task": "bkmrk-tasks",
}


async def test_under_a_scope_anchors_above_an_include_resolve_in_the_page_view(
    bookstack: BookStackInstance,
    admin_client: httpx2.Client,
    scoped_books: tuple[int, int, int, int],
) -> None:
    read_book, write_book, _, outside_page = scoped_books
    scope = f"book:{read_book}=read,book:{write_book}=write"
    host = create_page(
        admin_client, write_book, html=f"{ORDINARY_HTML}<p>{{{{@{outside_page}}}}}</p>"
    )
    async with mcp_client(bookstack, scope=scope) as mcp:
        made = {
            quote: await call(mcp, "add_comment", page_id=host, text="x", quote=quote)
            for quote in ORDINARY_QUOTES
        }

    # Anchored on the stored source, each ref leads to the same text in the page view.
    shown = _expect(api(admin_client, "GET", f"/pages/{host}"), 200)
    view = PageText.parse(shown["html"], title=shown["name"])
    for quote, element_id in ORDINARY_QUOTES.items():
        ref = read_comment(admin_client, made[quote]["id"])["content_ref"]
        assert ref.startswith(f"{element_id}:")
        assert (resolve(view, ref).status, resolve(view, ref).quote) == ("resolved", quote)


async def test_template_braces_do_not_limit_quotes_under_a_scope(
    bookstack: BookStackInstance,
    admin_client: httpx2.Client,
    scoped_books: tuple[int, int, int, int],
) -> None:
    read_book, write_book, _, _ = scoped_books
    scope = f"book:{read_book}=read,book:{write_book}=write"
    html = '<p id="bkmrk-greet">Hello {{ name }}, welcome aboard.</p><p id="bkmrk-end">Bye.</p>'
    host = create_page(admin_client, write_book, html=html)
    async with mcp_client(bookstack, scope=scope) as mcp:
        added = await call(mcp, "add_comment", page_id=host, text="x", quote="welcome aboard")
        listed = await call(mcp, "list_comments", page_id=host)

    assert added["quote"] == "welcome aboard"
    assert read_comment(admin_client, added["id"])["content_ref"].startswith("bkmrk-greet:")
    [comment] = listed["comments"]
    assert (comment["quote"], comment["quote_status"]) == ("welcome aboard", "resolved")


@pytest.mark.parametrize("holder", ["em", "section"])
async def test_under_a_scope_a_paragraph_holding_an_include_tells_nothing_about_it(
    bookstack: BookStackInstance,
    admin_client: httpx2.Client,
    scoped_books: tuple[int, int, int, int],
    holder: str,
) -> None:
    # The page's own text under the id the outside page's paragraph has, in a paragraph holding
    # the include: BookStack shows the outside paragraph first, under that id.
    read_book, write_book, _, outside_page = scoped_books
    scope = f"book:{read_book}=read,book:{write_book}=write"
    tag, pad = f"{{{{@{outside_page}}}}}", " pad" * 10
    answers = []
    for guess in (f"{SECRET} 4711", f"{SECRET} 4712"):
        own = (
            f'<p id="bkmrk-mv"><span id="bkmrk-salary">{guess}</span><em>{tag}</em>{pad}</p>'
            if holder == "em"
            else f'<p id="bkmrk-salary">{guess}<section>{tag}</section>{pad}</p>'
        )
        page_id = create_page(admin_client, write_book, html=f'<p id="bkmrk-a">Above it.</p>{own}')
        shown = _expect(api(admin_client, "GET", f"/pages/{page_id}"), 200)
        view = PageText.parse(shown["html"])
        element = view.by_id("bkmrk-salary")
        assert element is not None
        assert view.element_text(element) == f"{SECRET} 4711"
        async with mcp_client(bookstack, scope=scope) as mcp:
            answers.append(await error(mcp, "add_comment", page_id=page_id, text="x", quote=guess))
    assert answers[0] == answers[1]
    assert answers[0].startswith("The quote is not above the page's first page include")
