"""Page comments: the comment tree of `GET /api/pages/{id}`, and comment text to and from HTML.

The page's `comments` field holds `active` and `archived` lists of thread nodes, each
`{"comment": {...}, "depth": n, "children": [...]}` (BookStack's `CommentTree`). A comment has a
page-wide `id` and a `local_id` numbering it on its page; `parent_id` is the parent's
`local_id`. Its `created_by` is the author `{id, name, slug}`, or null once the user is gone.
"""

from __future__ import annotations

import html
import re
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from html.parser import HTMLParser
from typing import Any

__all__ = [
    "CommentNode",
    "comment_html",
    "comment_text",
    "comment_tree",
    "walk",
]


@dataclass(frozen=True)
class CommentNode:
    """One comment and its replies."""

    id: int
    local_id: int
    parent_id: int | None
    html: str
    author: str | None
    created_at: str
    updated_at: str
    archived: bool
    content_ref: str
    replies: tuple[CommentNode, ...]


def _int(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _node(raw: Any) -> CommentNode | None:
    if not isinstance(raw, Mapping) or not isinstance(raw.get("comment"), Mapping):
        return None
    comment = raw["comment"]
    comment_id, local_id = _int(comment.get("id")), _int(comment.get("local_id"))
    if comment_id is None or local_id is None:
        return None
    author = comment.get("created_by")
    children = raw.get("children")
    return CommentNode(
        id=comment_id,
        local_id=local_id,
        parent_id=_int(comment.get("parent_id")),
        html=str(comment.get("html") or ""),
        author=str(author["name"]) if isinstance(author, Mapping) and author.get("name") else None,
        created_at=str(comment.get("created_at") or ""),
        updated_at=str(comment.get("updated_at") or ""),
        archived=bool(comment.get("archived")),
        content_ref=str(comment.get("content_ref") or ""),
        replies=_nodes(children),
    )


def _nodes(raw: Any) -> tuple[CommentNode, ...]:
    if not isinstance(raw, list):
        return ()
    return tuple(node for node in map(_node, raw) if node is not None)


def comment_tree(
    page: Mapping[str, Any],
) -> tuple[tuple[CommentNode, ...], tuple[CommentNode, ...]]:
    """The page's active and archived threads, in BookStack's order."""
    comments = page.get("comments")
    if not isinstance(comments, Mapping):
        return (), ()
    return _nodes(comments.get("active")), _nodes(comments.get("archived"))


def walk(threads: Sequence[CommentNode]) -> Iterator[tuple[CommentNode, CommentNode]]:
    """Every comment in `threads` with the first comment of its thread, depth first."""

    def visit(node: CommentNode, root: CommentNode) -> Iterator[tuple[CommentNode, CommentNode]]:
        yield node, root
        for reply in node.replies:
            yield from visit(reply, root)

    for thread in threads:
        yield from visit(thread, thread)


class _TextBuilder(HTMLParser):
    """Comment HTML (paragraphs, lists, links, emphasis, code) as plain text."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "br":
            self.parts.append("\n")
        elif tag == "li":
            self.parts.append("\n- ")

    def handle_endtag(self, tag: str) -> None:
        if tag in ("p", "li", "ul", "ol"):
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        self.parts.append(data)


_SPACES = re.compile(r"[^\S\n]+")
_BLANK_LINES = re.compile(r"\n[^\S\n]*(?:\n[^\S\n]*)+")


def comment_text(comment_html: str) -> str:
    """The text of a comment's HTML: tags stripped, entities decoded, one line per paragraph."""
    builder = _TextBuilder()
    builder.feed(comment_html)
    builder.close()
    text = _SPACES.sub(" ", "".join(builder.parts))
    lines = [line.strip() for line in text.split("\n")]
    return _BLANK_LINES.sub("\n", "\n".join(lines)).strip()


def comment_html(text: str) -> str:
    """Plain text as comment HTML: each non-empty line becomes a `<p>`, with `&`, `<` and `>`
    escaped. Empty when the text has no visible characters."""
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    return "".join(
        f"<p>{html.escape(line.strip(), quote=False)}</p>" for line in lines if line.strip()
    )
