"""list_comments through MCP: the thread shape, quotes, visibility and the scope.

BookStack is faked; what its API returns is proven in tests/integration/test_comments.py.
"""

from __future__ import annotations

import importlib
import threading
from typing import Any

import pytest
from fastmcp import Client

from bookstack_mcp.content.anchor import anchor_text, hash_text
from bookstack_mcp.tools.list_comments import list_comments

from .conftest import FakeBookStack, MakeServer

# The page view's ref for "the intro" in PAGE_HTML (see tests/unit/test_anchor.py).
INTRO_REF = "bkmrk-intro:2128300845090979:21-30"
MISSING_PAGE = {"error": {"code": 404, "message": "Page not found."}}
PAGE_HTML = '<p id="bkmrk-intro">Hello world, this is the intro.</p>'
SECRET = "Outside salary table"  # noqa: S105 - text of a page outside the scope


def comment(comment_id: int, local_id: int, parent: int | None, html: str, **extra: Any) -> Any:
    body = {
        "id": comment_id,
        "local_id": local_id,
        "parent_id": parent,
        "html": html,
        "created_by": {"id": 1, "name": "Admin", "slug": "admin"},
        "created_at": "2026-10-01T10:00:00.000000Z",
        "updated_at": "2026-10-02T10:00:00.000000Z",
        "content_ref": "",
        "archived": False,
    }
    body.update(extra)
    return body


def node(body: Any, *children: Any) -> Any:
    return {"comment": body, "depth": 0, "children": list(children)}


def page(page_id: int = 5, book_id: int = 1, **fields: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "id": page_id,
        "name": "Guide",
        "book_id": book_id,
        "html": PAGE_HTML,
        "raw_html": PAGE_HTML,
        "markdown": "",
        "comments": {
            "active": [
                node(
                    comment(10, 1, None, "<p>Is <strong>this</strong> right?</p>",
                            content_ref=INTRO_REF),
                    node(comment(11, 2, 1, "<p>Yes.</p>", created_by=None)),
                ),
                node(comment(12, 3, None, "<p>Typo</p>", content_ref="bkmrk-intro:1:0-5")),
                node(comment(13, 4, None, "<p>Gone</p>", content_ref="bkmrk-gone:1:0-5")),
            ],
            "archived": [node(comment(14, 5, None, "<p>Old</p>", archived=True))],
        },
    }  # fmt: skip
    body.update(fields)
    return body


async def call(server: Any, **args: Any) -> Any:
    async with Client(server) as mcp:
        return await mcp.call_tool("list_comments", args, raise_on_error=False)


async def test_lists_threads_with_replies_and_quotes(
    make_server: MakeServer, fake_bookstack: FakeBookStack
) -> None:
    fake_bookstack.add("GET", "/api/pages/5", page())
    result = await call(make_server(tools=[list_comments], toolsets="collab"), page_id=5)

    assert not result.is_error, result.content
    data = result.structured_content
    assert (data["page_id"], data["name"], data["threads"], data["archived_threads"]) == (
        5,
        "Guide",
        3,
        1,
    )
    assert data["url"] == "https://docs.example.com/link/5"
    first, typo, gone = data["comments"]
    assert first == {
        "id": 10,
        "local_id": 1,
        "parent_id": None,
        "author": "Admin",
        "created_at": "2026-10-01T10:00:00.000000Z",
        "updated_at": "2026-10-02T10:00:00.000000Z",
        "archived": False,
        "text": "Is this right?",
        "quote": "the intro",
        "quote_status": "resolved",
        "replies": [
            {
                "id": 11,
                "local_id": 2,
                "parent_id": 1,
                "author": None,
                "created_at": "2026-10-01T10:00:00.000000Z",
                "updated_at": "2026-10-02T10:00:00.000000Z",
                "archived": False,
                "text": "Yes.",
                "quote": None,
                "quote_status": None,
                "replies": [],
            }
        ],
    }
    assert (typo["quote"], typo["quote_status"]) == (None, "outdated")
    assert (gone["quote"], gone["quote_status"]) == (None, "missing")


async def test_include_archived_adds_archived_threads(
    make_server: MakeServer, fake_bookstack: FakeBookStack
) -> None:
    fake_bookstack.add("GET", "/api/pages/5", page())
    server = make_server(tools=[list_comments], toolsets="collab")
    data = (await call(server, page_id=5, include_archived=True)).structured_content
    assert [c["id"] for c in data["comments"]] == [10, 12, 13, 14]
    assert data["comments"][-1]["archived"] is True


async def test_a_page_without_comments(
    make_server: MakeServer, fake_bookstack: FakeBookStack
) -> None:
    fake_bookstack.add("GET", "/api/pages/5", page(comments={"active": [], "archived": []}))
    data = (
        await call(make_server(tools=[list_comments], toolsets="collab"), page_id=5)
    ).structured_content
    assert (data["comments"], data["threads"], data["archived_threads"]) == ([], 0, 0)


async def test_missing_page_error(make_server: MakeServer, fake_bookstack: FakeBookStack) -> None:
    fake_bookstack.add("GET", "/api/pages/99", MISSING_PAGE, status=404)
    result = await call(make_server(tools=[list_comments], toolsets="collab"), page_id=99)
    assert result.is_error
    assert result.content[0].text.startswith("BookStack error (HTTP 404): Page not found.")


async def test_listed_only_with_the_collab_toolset(make_server: MakeServer) -> None:
    async def names(server: Any) -> set[str]:
        async with Client(server) as mcp:
            return {t.name for t in await mcp.list_tools()}

    assert "list_comments" not in await names(make_server(tools=[list_comments]))
    assert "list_comments" in await names(make_server(tools=[list_comments], toolsets="collab"))
    assert "list_comments" in await names(
        make_server(tools=[list_comments], toolsets="collab", read_only=True)
    )
    old = make_server(tools=[list_comments], toolsets="collab", version="v25.07.3")
    assert "list_comments" not in await names(old)


# -- scope -----------------------------------------------------------------------------


async def test_page_outside_the_scope_looks_missing(
    make_server: MakeServer, fake_bookstack: FakeBookStack
) -> None:
    fake_bookstack.add("GET", "/api/pages/90", page(90, book_id=9))
    fake_bookstack.add("GET", "/api/pages/99", MISSING_PAGE, status=404)
    server = make_server(tools=[list_comments], toolsets="collab", scope="book:1=read")
    outside, missing = await call(server, page_id=90), await call(server, page_id=99)
    assert outside.is_error and missing.is_error
    assert outside.content[0].text == missing.content[0].text
    assert "Guide" not in outside.content[0].text


def including_page() -> dict[str, Any]:
    """Page 5 includes page 90 (outside the scope); a comment is anchored in the included text.

    The rendered html holds page 90's text; the stored source holds the include tag.
    """
    stored = '<p id="bkmrk-intro">Hello world, this is the intro.</p><p id="bkmrk-inc">{{@90}}</p>'
    rendered = (
        f'<p id="bkmrk-intro">Hello world, this is the intro.</p><p id="bkmrk-secret">{SECRET}</p>'
    )
    included_ref = "bkmrk-secret:4832552591416417:0-20"
    return page(
        html=rendered,
        raw_html=stored,
        comments={
            "active": [
                node(comment(10, 1, None, "<p>Intro</p>", content_ref=INTRO_REF)),
                node(comment(11, 2, None, "<p>Salary</p>", content_ref=included_ref)),
            ],
            "archived": [],
        },
    )


async def test_quotes_never_come_from_includes_outside_the_scope(
    make_server: MakeServer, fake_bookstack: FakeBookStack
) -> None:
    fake_bookstack.add("GET", "/api/pages/5", including_page())

    plain = await call(make_server(tools=[list_comments], toolsets="collab"), page_id=5)
    scoped = await call(
        make_server(tools=[list_comments], toolsets="collab", scope="book:1=read"), page_id=5
    )

    # Without a scope the rendered page, includes and all, is what the page view shows.
    assert [c["quote"] for c in plain.structured_content["comments"]] == ["the intro", SECRET]
    intro, salary = scoped.structured_content["comments"]
    assert (intro["quote"], intro["quote_status"]) == ("the intro", "resolved")
    assert (salary["quote"], salary["quote_status"]) == (None, "missing")
    assert SECRET not in str(scoped.structured_content)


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
async def test_quotes_never_come_from_includes_in_another_charset(
    make_server: MakeServer, fake_bookstack: FakeBookStack, form: str
) -> None:
    intro = '<p id="bkmrk-intro">Hello world, this is the intro.</p>'
    fake_bookstack.add("GET", "/api/pages/5", {**including_page(), "raw_html": intro + form})

    plain = await call(make_server(tools=[list_comments], toolsets="collab"), page_id=5)
    scoped = await call(
        make_server(tools=[list_comments], toolsets="collab", scope="book:1=read"), page_id=5
    )

    assert [c["quote"] for c in plain.structured_content["comments"]] == ["the intro", SECRET]
    intro_comment, salary = scoped.structured_content["comments"]
    assert (intro_comment["quote"], intro_comment["quote_status"]) == ("the intro", "resolved")
    assert (salary["quote"], salary["quote_status"]) == (None, "missing")
    assert SECRET not in str(scoped.structured_content)


async def test_an_include_inside_a_template_is_not_read(
    make_server: MakeServer, fake_bookstack: FakeBookStack
) -> None:
    # BookStack resolves {{@90}} inside a <template>; with APP_CONTENT_FILTERING=jfa,
    # HTMLPurifier drops the template but keeps page 90's paragraph in the rendered html.
    included_ref = f"bkmrk-salary:{hash_text(SECRET)}:0-20"
    fake_bookstack.add(
        "GET",
        "/api/pages/5",
        page(
            raw_html='<p id="bkmrk-intro">Hello world, this is the intro.</p>'
            '<template id="bkmrk-%7B%7B%4090%7D%7D">{{@90}}</template>',
            html=f'{PAGE_HTML}<p id="bkmrk-salary">{SECRET}</p>',
            comments={
                "active": [node(comment(10, 1, None, "<p>?</p>", content_ref=included_ref))],
                "archived": [],
            },
        ),
    )
    plain = await call(make_server(tools=[list_comments], toolsets="collab"), page_id=5)
    assert plain.structured_content["comments"][0]["quote"] == SECRET
    scoped = await call(
        make_server(tools=[list_comments], toolsets="collab", scope="book:1=read"), page_id=5
    )
    [salary] = scoped.structured_content["comments"]
    assert (salary["quote"], salary["quote_status"]) == (None, "missing")
    assert SECRET not in str(scoped.structured_content)


def shared_id_page(guess: str, holder: str) -> dict[str, Any]:
    """Page 5 as BookStack 26.09 stores and renders it, with the guess under the id bkmrk-salary
    that page 90's '<p id="bkmrk-salary">Alice earns 85000</p>' has, in a paragraph holding the
    include, nested in an inline element or in a <section> (which libxml2 keeps inside the
    paragraph): page 90 comes first in the rendered html, and the guess's element is renamed."""
    pad = " pad" * 10
    if holder == "em":
        own = f'<p id="bkmrk-own"><span id="bkmrk-salary">{guess}</span><em>{{{{@90}}}}</em>'
        own += f"{pad}</p>"
        shown = f'<p id="bkmrk-own"><span id="bkmrk-renamed">{guess}</span>{pad}</p>'
    else:
        own = f'<p id="bkmrk-salary">{guess}<section>{{{{@90}}}}</section>{pad}</p>'
        shown = f'<p id="bkmrk-renamed">{guess}{pad}</p>'
    return page(
        raw_html=PAGE_HTML + own,
        html=PAGE_HTML + '<p id="bkmrk-salary">Alice earns 85000</p>' + shown,
    )


@pytest.mark.parametrize("holder", ["em", "section"])
async def test_anchors_near_a_moved_include_tell_nothing_about_it(
    make_server: MakeServer, fake_bookstack: FakeBookStack, holder: str
) -> None:
    # Page 5's own text under the id that page 90 (outside the scope) has too, in a paragraph
    # holding the include: BookStack puts page 90 first, ids and all. Under a scope only page 5's
    # stored source is read, so the answer is the same whatever page 90 holds.
    server = make_server(tools=[list_comments], toolsets="collab", scope="book:1=read")
    answers = []
    for guess in ("Alice earns 85000", "Alice earns 70000"):
        ref = f"bkmrk-salary:{hash_text(guess)}:0-17"
        body = shared_id_page(guess, holder)
        body["comments"] = {
            "active": [node(comment(10, 1, None, "<p>?</p>", content_ref=ref))],
            "archived": [],
        }
        fake_bookstack.add("GET", "/api/pages/5", body)
        [listed] = (await call(server, page_id=5)).structured_content["comments"]
        answers.append((listed["quote"] == guess, listed["quote_status"]))
    assert answers[0] == answers[1]


async def test_under_a_scope_changed_and_gone_anchors_look_alike(
    make_server: MakeServer, fake_bookstack: FakeBookStack
) -> None:
    # A comment made in the page view on text page 5 once included from page 90. Someone who
    # can edit page 5 gives an element of its own that id, then lists the comments.
    included_ref = f"bkmrk-salary:{hash_text(SECRET)}:0-20"
    comments = {
        "active": [node(comment(10, 1, None, "<p>?</p>", content_ref=included_ref))],
        "archived": [],
    }
    plain = make_server(tools=[list_comments], toolsets="collab")
    scoped = make_server(tools=[list_comments], toolsets="collab", scope="book:1=write")
    statuses: dict[str, list[str]] = {}
    for html in ('<p id="bkmrk-other">Guess</p>', '<p id="bkmrk-salary">Guess</p>'):
        fake_bookstack.add("GET", "/api/pages/5", page(html=html, raw_html=html, comments=comments))
        statuses[html] = [
            (await call(srv, page_id=5)).structured_content["comments"][0]["quote_status"]
            for srv in (plain, scoped)
        ]
    assert statuses == {
        '<p id="bkmrk-other">Guess</p>': ["missing", "missing"],
        '<p id="bkmrk-salary">Guess</p>': ["outdated", "missing"],
    }


async def test_anchors_are_resolved_off_the_event_loop(
    make_server: MakeServer, fake_bookstack: FakeBookStack, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = importlib.import_module("bookstack_mcp.tools.list_comments")
    threads: list[threading.Thread] = []

    def spy(*args: Any, **kwargs: Any) -> Any:
        threads.append(threading.current_thread())
        return anchor_text(*args, **kwargs)

    monkeypatch.setattr(module, "anchor_text", spy)
    fake_bookstack.add("GET", "/api/pages/5", page())
    result = await call(make_server(tools=[list_comments], toolsets="collab"), page_id=5)
    assert not result.is_error
    assert threads == [threads[0]]
    assert threads[0] is not threading.current_thread()
