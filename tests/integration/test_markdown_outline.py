"""The markdown outline against the headings BookStack renders from the same markdown."""

from __future__ import annotations

import html
import re

import httpx2
import pytest

from bookstack_mcp.client import Features
from bookstack_mcp.editing.outline import build_outline

from .conftest import _expect, api

pytestmark = pytest.mark.integration

_HEADING = re.compile(r"<h([1-6])\b[^>]*>(.*?)</h\1>", re.DOTALL)
_TAG = re.compile(r"<[^>]*>")


def rendered_headings(
    admin_client: httpx2.Client, book_id: int, markdown: str
) -> list[tuple[int, str]]:
    body = {"book_id": book_id, "name": "Outline", "markdown": markdown}
    page = _expect(api(admin_client, "POST", "/pages", json=body), 200)
    stored = _expect(api(admin_client, "GET", f"/pages/{page['id']}"), 200)
    return [
        (int(level), " ".join(html.unescape(_TAG.sub("", text)).split()))
        for level, text in _HEADING.findall(stored["html"])
    ]


@pytest.mark.parametrize(
    "markdown",
    [
        # No setext heading after a lazy list continuation, a table row or an HTML block.
        "- item\nlazy line\n---\n# After",
        "| a | b |\n| - | - |\n| 1 | 2 |\n---\n# After",
        "<div>\nText\n</div>\n---\n\n# After",
        # A setext heading takes every line of its paragraph, whatever they start with.
        "Line one\nLine two\n---",
        "#1 priority\n---",
        # HTML blocks indented by up to three spaces, and after a lone tag line.
        "  <!--\n<div>old</div>\n  -->\n## Next",
        "  <!--\n# Old\n-->\n# New",
        '<img src="a.png">\n<pre>\n$ make\n\n# Install\n</pre>',
        # A bare carriage return ends a line.
        "<div>\r\r\n# H",
        # An HTML block starts before a table can: `# Next` stays inside it.
        "<p>Name</p> | Value\n---|---\nx | y\n# Next",
        # Before BookStack 26.12 a table takes every following line with a pipe, a heading
        # line or a fence included; from 26.12 a line that starts a block ends it.
        "x | y\n--- | ---\na | b\n# B | C",
        "x | y\n--- | ---\na | b\n# B",
        "x | y\n--- | ---\n```a | b\n# Hidden\n```\n# After",
        # Before 26.09.3 a line out of the table's list item is a row; from 26.09.3 it is not.
        "- x | y\n  --- | ---\n  a | b\nTitle\n---",
        "- x | y\n  --- | ---\n<span>\n# Hidden",  # from 26.09.3 the tag opens an HTML block
        "# Intro\n\n> | a | b |\n> |---|---|\nNotes\n---\nbody",  # and the quote ends it
        # From 26.12 an item numbered "01." interrupts a paragraph, as "1." does.
        "Para\n01. item\n---",
        # Link reference definitions are no heading text, and a tab in a list item counts
        # from its column.
        "[docs]: https://example.com\n---\n# After",
        "- a\n  \t# T",
        "-\tt\n  ===",
        # Before 26.09.3 one character after the marker puts the item's content at column 2.
        "-  x\n  ===",
        # Before 26.09 a header may have fewer cells than the delimiter row, with a pipe.
        "Item | Cost\n---|---|---\nTea | 2\n---",
        # From 26.09.3 a title in parentheses holds no "("; from 26.12 text after the
        # destination voids a definition, and definitions keep "2." from interrupting them.
        "[a]: /u (t(x)\n===",
        "[a]: /u [b]: /v\n===",
        "[a]: /u\n2. x\n===",
        # Not a fence (backtick in the info string); not a closing fence (no-break space).
        "```a`b\n# Heading\n```",
        "```\ncode\n```\u00a0\n# Inside\n```\n# After",
        # Before 26.12 PHP gives up on a long title or destination in angle brackets, and the
        # definition ends there.
        pytest.param('[a]: /u "' + "x" * 6143 + '"\n---', id="title-6143"),
        pytest.param('[a]: /u "' + "x" * 6144 + '"\n---', id="title-6144"),
        pytest.param("[a]: /u\n'" + "é" * 3072 + "'\nText\n---", id="title-6144-bytes"),
        pytest.param("[a]: <" + "x" * 8191 + ">\nIntro\n---", id="destination-8191"),
        pytest.param("[a]: <" + "x" * 8192 + ">\nIntro\n---", id="destination-8192"),
    ],
)
def test_outline_lists_the_headings_bookstack_renders(
    admin_client: httpx2.Client, sandbox_book: int, markdown: str
) -> None:
    version = _expect(api(admin_client, "GET", "/system"), 200)["version"]
    rules = Features.from_version(version).markdown
    outline = [(h.level, h.text) for h in build_outline(markdown, "markdown", rules=rules)]
    assert outline == rendered_headings(admin_client, sandbox_book, markdown)
