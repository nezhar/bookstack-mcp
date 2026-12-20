"""add_comment through MCP: the requests it sends, its refusals, visibility and the scope.

BookStack is faked; what its API does with comments is proven in
tests/integration/test_comments.py.
"""

from __future__ import annotations

import importlib
import json
import threading
from typing import Any

import httpx2
import pytest
from fastmcp import Client

from bookstack_mcp.content.anchor import anchor_text
from bookstack_mcp.tools.add_comment import add_comment

from .conftest import FakeBookStack, MakeServer

PAGE_HTML = (
    '<h2 id="bkmrk-setup">Setup</h2>'
    '<p id="bkmrk-intro">Hello world, this is the intro.</p>'
    '<p id="bkmrk-more">Retention&nbsp; period\n  of 6 months</p>'
)
INTRO_REF = "bkmrk-intro:2128300845090979:21-30"
MISSING_PAGE = {"error": {"code": 404, "message": "Page not found."}}
SECRET = "Outside salary table"  # noqa: S105 - text of a page outside the scope


def thread(comment_id: int, local_id: int, parent: int | None, *replies: Any, **extra: Any) -> Any:
    body = {"id": comment_id, "local_id": local_id, "parent_id": parent, "html": "<p>x</p>"}
    body.update(extra)
    return {"comment": body, "depth": 0, "children": list(replies)}


def page(page_id: int = 5, book_id: int = 2, **fields: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "id": page_id,
        "name": "Guide",
        "book_id": book_id,
        "html": PAGE_HTML,
        "raw_html": PAGE_HTML,
        "comments": {
            "active": [thread(10, 1, None, thread(11, 2, 1)), thread(12, 3, None)],
            "archived": [thread(13, 4, None, archived=True)],
        },
    }
    body.update(fields)
    return body


def created(request: httpx2.Request) -> dict[str, Any]:
    """What BookStack answers to POST /api/comments: the stored comment."""
    sent = json.loads(request.content)
    return {
        "id": 50,
        "commentable_id": sent["page_id"],
        "commentable_type": "page",
        "local_id": 5,
        "parent_id": sent.get("reply_to"),
        "content_ref": sent.get("content_ref", ""),
        "archived": False,
        "created_by": 1,
    }


@pytest.fixture
def bookstack(fake_bookstack: FakeBookStack) -> FakeBookStack:
    fake_bookstack.add("GET", "/api/pages/5", page())
    fake_bookstack.add("POST", "/api/comments", created)
    return fake_bookstack


def writes(fake: FakeBookStack) -> list[tuple[str, str, Any]]:
    return [
        (r.method, r.url.path, json.loads(r.content))
        for r in fake.requests
        if r.method in ("POST", "PUT", "DELETE")
    ]


async def call(server: Any, **args: Any) -> Any:
    async with Client(server) as mcp:
        return await mcp.call_tool("add_comment", args, raise_on_error=False)


def server(make_server: MakeServer, **settings: Any) -> Any:
    return make_server(tools=[add_comment], toolsets="collab", **settings)


async def error(srv: Any, **args: Any) -> str:
    result = await call(srv, **args)
    assert result.is_error, result.structured_content
    return str(result.content[0].text)


# -- commenting ------------------------------------------------------------------------


async def test_comment_is_sent_as_escaped_paragraphs(
    make_server: MakeServer, bookstack: FakeBookStack
) -> None:
    result = await call(server(make_server), page_id=5, text="Is <b>this</b> & that right?\nYes")

    assert not result.is_error, result.content
    assert writes(bookstack) == [
        (
            "POST",
            "/api/comments",
            {
                "page_id": 5,
                "html": "<p>Is &lt;b&gt;this&lt;/b&gt; &amp; that right?</p><p>Yes</p>",
            },
        )
    ]
    assert result.structured_content == {
        "page_id": 5,
        "id": 50,
        "local_id": 5,
        "parent_id": None,
        "archived": False,
        "quote": None,
        "url": "https://docs.example.com/link/5#comment5",
        "written": True,
        "notes": [],
    }


async def test_reply_uses_the_local_id(make_server: MakeServer, bookstack: FakeBookStack) -> None:
    result = await call(server(make_server), page_id=5, text="Agreed.", reply_to=2)
    assert writes(bookstack)[0][2] == {"page_id": 5, "html": "<p>Agreed.</p>", "reply_to": 2}
    assert result.structured_content["parent_id"] == 2


async def test_reply_to_an_unknown_comment_is_refused(
    make_server: MakeServer, bookstack: FakeBookStack
) -> None:
    message = await error(server(make_server), page_id=5, text="Agreed.", reply_to=10)
    assert message.startswith("Page 5 has no comment #10. reply_to takes a comment's local_id")
    assert writes(bookstack) == []


async def test_quote_anchors_the_comment(make_server: MakeServer, bookstack: FakeBookStack) -> None:
    result = await call(server(make_server), page_id=5, text="Reword?", quote="the intro")
    assert writes(bookstack)[0][2]["content_ref"] == INTRO_REF
    assert result.structured_content["quote"] == "the intro"

    await call(server(make_server), page_id=5, text="Odd", quote="Retention period of")
    ref = writes(bookstack)[1][2]["content_ref"]
    assert ref.startswith("bkmrk-more:1352662167040077:")


@pytest.mark.parametrize(
    ("quote", "message"),
    [
        ("not on the page", "The quote does not appear in the page."),
        ("e", "The quote appears"),
        ("SetupHello", "The quote is not inside one paragraph"),
    ],
)
async def test_quotes_that_cannot_anchor_are_refused(
    make_server: MakeServer, bookstack: FakeBookStack, quote: str, message: str
) -> None:
    assert (await error(server(make_server), page_id=5, text="x", quote=quote)).startswith(message)
    assert writes(bookstack) == []


async def test_quotes_in_a_code_block_are_refused(
    make_server: MakeServer, bookstack: FakeBookStack
) -> None:
    html = PAGE_HTML + '<pre id="bkmrk-code"><code>make install</code></pre>'
    bookstack.add("GET", "/api/pages/5", page(html=html, raw_html=html))
    message = await error(server(make_server), page_id=5, text="x", quote="make install")
    assert message.startswith("The quote is in a code block (<pre>)")
    assert writes(bookstack) == []


async def test_a_dropped_anchor_is_reported(
    make_server: MakeServer, bookstack: FakeBookStack
) -> None:
    bookstack.add("POST", "/api/comments", lambda r: {**created(r), "content_ref": ""})
    result = await call(server(make_server), page_id=5, text="x", quote="the intro")
    assert result.structured_content["quote"] is None
    assert result.structured_content["notes"] == [
        "BookStack did not store the anchor: the comment was added without a quote."
    ]


async def test_a_dropped_reply_is_reported(
    make_server: MakeServer, bookstack: FakeBookStack
) -> None:
    bookstack.add("POST", "/api/comments", lambda r: {**created(r), "parent_id": None})
    result = await call(server(make_server), page_id=5, text="x", reply_to=2)
    assert result.structured_content["parent_id"] is None
    assert result.structured_content["notes"] == [
        "BookStack stored the comment as a new thread, not as a reply to #2."
    ]


async def test_permission_errors_are_mapped(
    make_server: MakeServer, bookstack: FakeBookStack
) -> None:
    denied = {"error": {"code": 403, "message": "You do not have permission to do that."}}
    bookstack.add("POST", "/api/comments", denied, status=403)
    message = await error(server(make_server), page_id=5, text="x")
    assert message.startswith("BookStack error (HTTP 403): You do not have permission")


def timed_out(request: httpx2.Request) -> Any:
    raise httpx2.ReadTimeout("no answer", request=request)


@pytest.mark.parametrize(
    ("status", "body", "start"),
    [
        (502, {"error": {"code": 502, "message": "Bad gateway"}}, "BookStack error (HTTP 502)"),
        (200, timed_out, "BookStack error: BookStack did not answer POST /api/comments in time"),
    ],
)
async def test_a_comment_that_may_have_been_stored_says_so(
    make_server: MakeServer, bookstack: FakeBookStack, status: int, body: Any, start: str
) -> None:
    bookstack.add("POST", "/api/comments", body, status=status)
    message = await error(server(make_server), page_id=5, text="x")
    assert message.startswith(start)
    assert "The comment may have been stored all the same: call list_comments with " in message
    assert "page_id=5 before trying again" in message
    assert len(writes(bookstack)) == 1  # a POST is never repeated


async def test_a_refused_comment_does_not_say_it_may_be_stored(
    make_server: MakeServer, bookstack: FakeBookStack
) -> None:
    invalid = {"error": {"code": 422, "message": "The given data was invalid."}}
    bookstack.add("POST", "/api/comments", invalid, status=422)
    message = await error(server(make_server), page_id=5, text="x")
    assert "may have been stored" not in message


@pytest.mark.parametrize(
    ("args", "message"),
    [
        ({}, "Give text to comment"),
        ({"text": " \n "}, "text is empty"),
        ({"text": "x", "archived": True}, "archived needs archive_comment_id"),
        ({"archive_comment_id": 10}, "Give archived with archive_comment_id"),
        ({"archive_comment_id": 10, "archived": True, "text": "x"}, "archive_comment_id archives"),
        ({"archive_comment_id": 10, "archived": True, "quote": "x"}, "archive_comment_id archives"),
    ],
)
async def test_argument_mistakes_are_refused_before_any_request(
    make_server: MakeServer, bookstack: FakeBookStack, args: dict[str, Any], message: str
) -> None:
    assert (await error(server(make_server), page_id=5, **args)).startswith(message)
    assert bookstack.requests == []


# -- archiving -------------------------------------------------------------------------


async def test_archive_and_unarchive_a_thread(
    make_server: MakeServer, bookstack: FakeBookStack
) -> None:
    bookstack.add("PUT", "/api/comments/10", {"id": 10, "local_id": 1, "archived": True})
    bookstack.add("PUT", "/api/comments/13", {"id": 13, "local_id": 4, "archived": False})
    archived = await call(server(make_server), page_id=5, archive_comment_id=10, archived=True)
    restored = await call(server(make_server), page_id=5, archive_comment_id=13, archived=False)

    assert writes(bookstack) == [
        ("PUT", "/api/comments/10", {"archived": True}),
        ("PUT", "/api/comments/13", {"archived": False}),
    ]
    assert archived.structured_content["archived"] is True
    assert archived.structured_content["written"] is True
    assert archived.structured_content["url"] == "https://docs.example.com/link/5#comment1"
    assert restored.structured_content["archived"] is False


async def test_archiving_a_thread_in_that_state_writes_nothing(
    make_server: MakeServer, bookstack: FakeBookStack
) -> None:
    result = await call(server(make_server), page_id=5, archive_comment_id=13, archived=True)
    assert writes(bookstack) == []
    assert result.structured_content["written"] is False
    assert result.structured_content["notes"] == ["The thread already was archived."]


async def test_replies_and_unknown_comments_cannot_be_archived(
    make_server: MakeServer, bookstack: FakeBookStack
) -> None:
    reply = await error(server(make_server), page_id=5, archive_comment_id=11, archived=True)
    unknown = await error(server(make_server), page_id=5, archive_comment_id=2, archived=True)
    assert reply == (
        "Comment 11 is a reply; only the first comment of a thread can be archived or "
        "unarchived. Its thread starts with comment 10."
    )
    assert unknown.startswith("Page 5 has no comment with id 2")
    assert writes(bookstack) == []


# -- visibility ------------------------------------------------------------------------


async def names(srv: Any) -> set[str]:
    async with Client(srv) as mcp:
        return {t.name for t in await mcp.list_tools()}


async def test_hidden_in_read_only_mode_and_without_collab(make_server: MakeServer) -> None:
    assert "add_comment" in await names(server(make_server))
    assert "add_comment" not in await names(server(make_server, read_only=True))
    assert "add_comment" not in await names(make_server(tools=[add_comment]))


async def test_hidden_when_no_scope_entry_allows_writing(make_server: MakeServer) -> None:
    assert "add_comment" not in await names(server(make_server, scope="book:1=read"))
    assert "add_comment" in await names(server(make_server, scope="book:1=read,book:2=write"))


# -- scope -----------------------------------------------------------------------------

SCOPE = "book:1=read,book:2=write"


async def test_read_only_book_refuses_before_writing(
    make_server: MakeServer, bookstack: FakeBookStack
) -> None:
    bookstack.add("GET", "/api/pages/6", page(6, book_id=1))
    srv = server(make_server, scope=SCOPE)
    messages = [
        await error(srv, page_id=6, text="x"),
        await error(srv, page_id=6, text="x", quote="the intro"),
        await error(srv, page_id=6, archive_comment_id=10, archived=True),
    ]
    for message in messages:
        assert message.startswith("Book 1 does not allow update on this server")
    assert writes(bookstack) == []


async def test_page_outside_the_scope_looks_missing(
    make_server: MakeServer, bookstack: FakeBookStack
) -> None:
    bookstack.add("GET", "/api/pages/90", page(90, book_id=9))
    bookstack.add("GET", "/api/pages/99", MISSING_PAGE, status=404)
    srv = server(make_server, scope=SCOPE)
    missing = await error(srv, page_id=99, text="x")
    assert await error(srv, page_id=90, text="x") == missing
    assert await error(srv, page_id=90, archive_comment_id=10, archived=True) == missing
    assert writes(bookstack) == []


async def test_quotes_never_match_includes_outside_the_scope(
    make_server: MakeServer, bookstack: FakeBookStack
) -> None:
    # Page 5 includes page 90 (outside the scope): its rendered html holds page 90's text.
    stored = (
        '<p id="bkmrk-intro">Hello world, this is the intro.</p>'
        '<p id="bkmrk-inc">{{@90}}</p><p id="bkmrk-end">The end.</p>'
    )
    rendered = (
        '<p id="bkmrk-intro">Hello world, this is the intro.</p>'
        f'<p id="bkmrk-secret">{SECRET}</p><p id="bkmrk-end">The end.</p>'
    )
    bookstack.add("GET", "/api/pages/5", page(html=rendered, raw_html=stored))
    srv = server(make_server, scope=SCOPE)

    secret = await error(srv, page_id=5, text="x", quote=SECRET)
    assert secret == await error(srv, page_id=5, text="x", quote="Not on any page at all")
    for quote in ("salary", "e"):  # neither ambiguity nor a match counts included text
        assert SECRET not in await error(srv, page_id=5, text="x", quote=quote)
    below = await error(srv, page_id=5, text="x", quote="The end.")
    assert below.startswith("The quote is not above the page's first page include")
    assert writes(bookstack) == []

    result = await call(srv, page_id=5, text="x", quote="the intro")
    assert writes(bookstack)[0][2]["content_ref"] == INTRO_REF
    assert result.structured_content["quote"] == "the intro"

    # Without a scope the page view's text, includes and all, is what a quote matches.
    unscoped = await call(server(make_server), page_id=5, text="x", quote=SECRET)
    assert writes(bookstack)[1][2]["content_ref"].startswith("bkmrk-secret:")
    assert unscoped.structured_content["quote"] == SECRET


async def test_quotes_never_match_includes_inside_a_template(
    make_server: MakeServer, bookstack: FakeBookStack
) -> None:
    # BookStack resolves includes inside a <template>; with APP_CONTENT_FILTERING=jfa,
    # HTMLPurifier drops the template but keeps the included paragraphs.
    stored = (
        '<p id="bkmrk-intro">Hello world, this is the intro.</p>'
        '<template id="bkmrk-%7B%7B%4090%7D%7D%7B%7B%4090%7D%7D">{{@90}}{{@90}}</template>'
    )
    rendered = (
        '<p id="bkmrk-intro">Hello world, this is the intro.</p>'
        f'<p id="bkmrk-secret">{SECRET}</p><p id="bkmrk-outside-salary-table">{SECRET}</p>'
    )
    bookstack.add("GET", "/api/pages/5", page(html=rendered, raw_html=stored))
    srv = server(make_server, scope=SCOPE)
    hit = await error(srv, page_id=5, text="x", quote="salary table")
    assert hit == await error(srv, page_id=5, text="x", quote="salary tablet")
    assert hit.startswith("The quote does not appear in the page.")
    assert writes(bookstack) == []


async def test_quotes_in_text_bookstack_filters_out_are_refused(
    make_server: MakeServer, bookstack: FakeBookStack
) -> None:
    # Under a scope a page with includes is anchored by its stored source; the page view hashes
    # the rendered text, from which BookStack removed the button.
    stored = '<p id="bkmrk-a">Press <button>OK</button> to go on.</p><p id="bkmrk-inc">{{@90}}</p>'
    rendered = f'<p id="bkmrk-a">Press  to go on.</p><p id="bkmrk-secret">{SECRET}</p>'
    bookstack.add("GET", "/api/pages/5", page(html=rendered, raw_html=stored))
    message = await error(server(make_server, scope=SCOPE), page_id=5, text="x", quote="to go on")
    assert "shows differently from its stored source" in message
    assert writes(bookstack) == []


TITLE_ONLY = "While this server has a grant, only the title of this page can be quoted"
# libxml2 2.9 (Debian bookworm, Ubuntu 24.04) switches to the charset a <meta> names when
# BookStack renders a page, while 2.13 ignores it and saves such a page as written. In UTF-7,
# "+AHsAewBA-90+AH0AfQ-" is "{{@90}}".
UTF7_INCLUDES = [
    '<meta charset="utf-7"><p id="bkmrk-inc">+AHsAewBA-90+AH0AfQ-</p>',
    '<p id="bkmrk-x">x</p><p id="bkmrk-inc"><meta charset="UTF-7">+AHsAewBA-90+AH0AfQ- tail</p>',
    '<meta http-equiv="Content-Type" content="text/html; charset=utf-7">'
    '<p id="bkmrk-inc">+AHsAewBA-90+AH0AfQ-</p>',
]


@pytest.mark.parametrize("form", UTF7_INCLUDES)
async def test_quotes_never_match_includes_in_another_charset(
    make_server: MakeServer, bookstack: FakeBookStack, form: str
) -> None:
    intro = '<p id="bkmrk-intro">Hello world, this is the intro.</p>'
    rendered = f'{intro}<p id="bkmrk-secret">{SECRET}</p>'
    bookstack.add("GET", "/api/pages/5", page(html=rendered, raw_html=intro + form))
    srv = server(make_server, scope=SCOPE)

    secret = await error(srv, page_id=5, text="x", quote=SECRET)
    assert secret == await error(srv, page_id=5, text="x", quote="Not on any page at all")
    assert (await error(srv, page_id=5, text="x", quote="the intro")).startswith(TITLE_ONLY)
    assert writes(bookstack) == []
    titled = await call(srv, page_id=5, text="x", quote="Guide")
    assert writes(bookstack)[0][2]["content_ref"].startswith("bkmrk-page-title:")
    assert titled.structured_content["quote"] == "Guide"

    # Without a scope nothing changes: the page view's text is what a quote matches.
    unscoped = await call(server(make_server), page_id=5, text="x", quote=SECRET)
    assert writes(bookstack)[1][2]["content_ref"].startswith("bkmrk-secret:")
    assert unscoped.structured_content["quote"] == SECRET


async def test_a_page_showing_template_braces_is_quoted_under_a_scope(
    make_server: MakeServer, bookstack: FakeBookStack
) -> None:
    # Braces without an @ after them cannot start an include tag: the page view's text is used.
    html = (
        '<p id="bkmrk-intro">Hello world, this is the intro.</p>'
        '<p id="bkmrk-tpl">Hello {{ name }}, {{name}} and {<b>x</b>{</p>'
    )
    bookstack.add("GET", "/api/pages/5", page(html=html, raw_html=html))
    srv = server(make_server, scope=SCOPE)
    intro = await call(srv, page_id=5, text="x", quote="the intro")
    assert writes(bookstack)[0][2]["content_ref"] == INTRO_REF
    assert intro.structured_content["quote"] == "the intro"
    await call(srv, page_id=5, text="x", quote="Hello {{ name }}")
    assert writes(bookstack)[1][2]["content_ref"].startswith("bkmrk-tpl:")


@pytest.mark.parametrize("form", ["{{&#0;@90}}", "{&#0;{@90}}", "{{\x01@90}}"])
async def test_a_page_with_an_include_tag_the_parse_cannot_place_is_quoted_by_its_title_only(
    make_server: MakeServer, bookstack: FakeBookStack, form: str
) -> None:
    # libxml2 drops what lies between the braces and the @, and resolves the tag.
    intro = '<p id="bkmrk-intro">Hello world, this is the intro.</p>'
    rendered = f'{intro}<p id="bkmrk-secret">{SECRET}</p>'
    bookstack.add("GET", "/api/pages/5", page(html=rendered, raw_html=f"{intro}<p>{form}</p>"))
    srv = server(make_server, scope=SCOPE)
    assert (await error(srv, page_id=5, text="x", quote="the intro")).startswith(TITLE_ONLY)
    assert writes(bookstack) == []
    await call(srv, page_id=5, text="x", quote="Guide")
    assert writes(bookstack)[0][2]["content_ref"].startswith("bkmrk-page-title:")

    unscoped = await call(server(make_server), page_id=5, text="x", quote="the intro")
    assert writes(bookstack)[1][2]["content_ref"] == INTRO_REF
    assert unscoped.structured_content["quote"] == "the intro"


GUESSES = ["Alice earns 85000", "Alice earns 70000"]  # page 90 (outside the scope) has the first


def shared_id_page(guess: str, holder: str) -> dict[str, Any]:
    """Page 5 as BookStack 26.09 stores and renders it, with the guess under the id bkmrk-salary
    that page 90's '<p id="bkmrk-salary">Alice earns 85000</p>' has, in a paragraph holding the
    include in `holder`: nested in an inline element, or in a <section>, which libxml2 keeps
    inside the paragraph. Either way page 90 comes first in the rendered html, and the guess's
    element is renamed."""
    pad = " pad" * 10
    if holder == "em":
        own = f'<p id="bkmrk-own"><span id="bkmrk-salary">{guess}</span><em>{{{{@90}}}}</em>'
        own += f"{pad}</p>"
        shown = f'<p id="bkmrk-own"><span id="bkmrk-renamed">{guess}</span>{pad}</p>'
    else:
        own = f'<p id="bkmrk-salary">{guess}<section>{{{{@90}}}}</section>{pad}</p>'
        shown = f'<p id="bkmrk-renamed">{guess}{pad}</p>'
    intro = '<p id="bkmrk-intro">Hello world, this is the intro.</p>'
    return page(
        raw_html=intro + own, html=intro + '<p id="bkmrk-salary">Alice earns 85000</p>' + shown
    )


@pytest.mark.parametrize("holder", ["em", "section"])
async def test_quotes_near_a_moved_include_tell_nothing_about_it(
    make_server: MakeServer, bookstack: FakeBookStack, holder: str
) -> None:
    srv = server(make_server, scope=SCOPE)
    for guess in GUESSES:
        bookstack.add("GET", "/api/pages/5", shared_id_page(guess, holder))
        message = await error(srv, page_id=5, text="x", quote=guess)
        assert message.startswith("The quote is not above the page's first page include")
    assert writes(bookstack) == []


async def test_quotes_are_anchored_off_the_event_loop(
    make_server: MakeServer, bookstack: FakeBookStack, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = importlib.import_module("bookstack_mcp.tools.add_comment")
    threads: list[threading.Thread] = []

    def spy(*args: Any, **kwargs: Any) -> Any:
        threads.append(threading.current_thread())
        return anchor_text(*args, **kwargs)

    monkeypatch.setattr(module, "anchor_text", spy)
    await call(server(make_server), page_id=5, text="x", quote="the intro")
    assert len(threads) == 1
    assert threads[0] is not threading.current_thread()
