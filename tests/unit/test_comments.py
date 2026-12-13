"""Comment trees from the pages API, and comment text to and from HTML."""

from __future__ import annotations

from typing import Any

from bookstack_mcp.content.comments import comment_html, comment_text, comment_tree, walk


def node(comment_id: int, local_id: int, parent: int | None = None, *children: Any) -> Any:
    return {
        "comment": {
            "id": comment_id,
            "local_id": local_id,
            "parent_id": parent,
            "html": f"<p>Comment {local_id}</p>",
            "created_by": {"id": 1, "name": "Admin", "slug": "admin"},
            "created_at": "2026-10-01T10:00:00.000000Z",
            "updated_at": "2026-10-01T10:00:00.000000Z",
            "content_ref": "",
            "archived": False,
        },
        "depth": 0,
        "children": list(children),
    }


def test_comment_tree_reads_active_and_archived_threads() -> None:
    archived = node(30, 3)
    archived["comment"].update(archived=True, created_by=None, content_ref="bkmrk-a:1:0-2")
    page = {
        "comments": {
            "active": [node(10, 1, None, node(20, 2, 1, node(25, 4, 2))), "junk", {"x": 1}],
            "archived": [archived],
        }
    }
    active, old = comment_tree(page)
    assert [n.id for n in active] == [10]
    reply = active[0].replies[0]
    assert (reply.id, reply.local_id, reply.parent_id, reply.author) == (20, 2, 1, "Admin")
    assert reply.replies[0].local_id == 4
    assert [(n.id, n.archived, n.author, n.content_ref) for n in old] == [
        (30, True, None, "bkmrk-a:1:0-2")
    ]
    assert [(n.local_id, root.local_id) for n, root in walk([*active, *old])] == [
        (1, 1),
        (2, 1),
        (4, 1),
        (3, 3),
    ]


def test_comment_tree_without_comments() -> None:
    assert comment_tree({}) == ((), ())
    assert comment_tree({"comments": {"active": None}}) == ((), ())


def test_comment_text_strips_tags() -> None:
    html = (
        "<p>First &amp; <strong>bold</strong>, <a href='/user/x' data-mention-user-id='3'>"
        "@Ann</a></p>\n<p>Second<br>line</p><ul><li>one</li><li>two</li></ul><p></p>"
    )
    assert comment_text(html) == "First & bold, @Ann\nSecond\nline\n- one\n- two"
    assert comment_text("") == ""


def test_comment_html_escapes_and_splits_lines() -> None:
    text = "Check <b>this</b> & that\r\n\n  second line  \n"
    assert comment_html(text) == "<p>Check &lt;b&gt;this&lt;/b&gt; &amp; that</p><p>second line</p>"
    assert comment_html(" \n\t") == ""
    assert comment_text(comment_html(text)) == "Check <b>this</b> & that\nsecond line"
