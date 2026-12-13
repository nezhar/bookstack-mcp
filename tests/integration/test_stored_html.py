"""What BookStack changes in HTML when it saves a page, and what verification makes of it."""

from __future__ import annotations

import re

import httpx2
import pytest

from bookstack_mcp.editing._markup import same_page
from bookstack_mcp.editing.verify import Checks, contains, verify

from .conftest import _expect, api

pytestmark = pytest.mark.integration

SENT = (
    "<h2 id=\"intro\" class='lead'>Intro</h2>\n"
    "<p>Line<br/>break &amp; caf&eacute;, 10&nbsp;EUR, 1 &lt; 2, <b>bold</b> and "
    "&lt;b&gt;escaped&lt;/b&gt;.</p>\n"
    '<p><a href="#intro">Back to the intro</a>, <a href="/files/a%2Fb?q=a%26b">file</a>, '
    '<a href="intro">again</a>, <a href="##intro">once more</a>, '
    '<a href="bkmrk-list">list</a></p>\n'
    '<ul id="bkmrk-list"><li><input type="checkbox" checked="checked" disabled> Done</li></ul>\n'
    "<pre>def f():\n    return  1</pre>\n\n"
    '<p><img src="a b.png" alt=""/></p>'
)


def test_html_is_stored_with_only_the_rewrites_verification_undoes(
    admin_client: httpx2.Client, sandbox_book: int
) -> None:
    body = {"book_id": sandbox_book, "name": "Stored HTML", "html": SENT}
    page = _expect(api(admin_client, "POST", "/pages", json=body), 200)
    stored = _expect(api(admin_client, "GET", f"/pages/{page['id']}"), 200)["raw_html"]

    # BookStack's rewrites: ids on every top-level element, its own id for "intro" with the
    # link pointed at it, no `/>`, double quotes, and `checked` kept as an attribute.
    top_level = re.findall(r"(?:^|\n)<(\w+)([^>]*)>", stored)
    assert [tag for tag, _ in top_level] == ["h2", "p", "p", "ul", "pre", "p"]
    assert all(re.search(r'\sid="bkmrk-', attributes) for _, attributes in top_level)
    assert 'id="intro"' not in stored
    # Every link to the replaced id follows it, whatever `#` come before; a link to an id
    # BookStack keeps is only one that starts with a single `#`.
    assert stored.count('href="#bkmrk-intro"') == 3
    assert 'id="bkmrk-list"' in stored
    assert 'href="bkmrk-list"' in stored
    assert "/>" not in stored
    assert 'class="lead"' in stored
    assert re.search(r"<input[^>]*\schecked\b", stored)
    # What it keeps: whitespace, escaped text apart from tags, and no-break spaces.
    assert "def f():\n    return  1</pre>\n\n<p" in stored
    assert "<b>bold</b>" in stored
    assert "&lt;b&gt;escaped&lt;/b&gt;" in stored
    assert "10&nbsp;EUR" in stored

    assert same_page(stored, SENT)
    assert verify(stored, "html", Checks([], [], must_equal=SENT)).verified
    assert contains(stored, "<br/>break &amp; caf&eacute;", "html")
    assert contains(stored, "<input type='checkbox' checked disabled>", "html")
    assert not contains(stored, "<b>escaped</b>", "html")
    assert not same_page(stored, SENT.replace("return  1", "return 1"))
    assert not same_page(stored, SENT.replace("10&nbsp;EUR", "10 EUR"))
    # Escaped reserved characters in a URL stay escaped.
    assert 'href="/files/a%2Fb?q=a%26b"' in stored
    assert not same_page(stored, SENT.replace("a%2Fb?q=a%26b", "a/b?q=a&amp;b"))
    assert not same_page(stored, SENT.replace('href="bkmrk-list"', 'href="#bkmrk-list"'))
