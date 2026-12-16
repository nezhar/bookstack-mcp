"""What BookStack changes in HTML when it saves a page, and what verification makes of it."""

from __future__ import annotations

import re
from collections.abc import Callable

import httpx2
import pytest

from bookstack_mcp.editing._markup import same_page
from bookstack_mcp.editing.replace import Edit, apply_edits
from bookstack_mcp.editing.verify import Checks, checks_for_edits, contains, verify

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


def test_named_references_are_read_as_the_instances_libxml2_stores_them(
    admin_client: httpx2.Client, sandbox_book: int, tinker: Callable[[str], str]
) -> None:
    output = tinker('echo "libxml=" . LIBXML_DOTTED_VERSION . PHP_EOL;')
    found = re.search(r"libxml=(\d+)\.(\d+)", output)
    assert found, output
    # Verification decodes the named references libxml2 knows up to 2.13: HTML 4's and
    # `&apos;`. libxml2 2.14 decodes HTML5's, so a write of `&check;` would read as lost.
    assert (int(found[1]), int(found[2])) < (2, 14), (
        f"libxml2 {found[0]}: update the named references in editing/_markup.py"
    )
    body = {"book_id": sandbox_book, "name": "References", "html": "<p>Hello world</p>"}
    page = _expect(api(admin_client, "POST", "/pages", json=body), 200)
    before = _expect(api(admin_client, "GET", f"/pages/{page['id']}"), 200)["raw_html"]
    new = 'A &AMP; b &check; &lang;x&rang; <a href="#x" title="&check; &lang;">c</a>'
    edits = [Edit("Hello world", new)]
    after = apply_edits(before, edits).text
    checks = checks_for_edits(before, after, edits, "html")
    _expect(api(admin_client, "PUT", f"/pages/{page['id']}", json={"html": after}), 200)
    stored = _expect(api(admin_client, "GET", f"/pages/{page['id']}"), 200)["raw_html"]

    # libxml2 keeps a named reference it does not know as text, and reads `&lang;` as
    # U+2329 (HTML5 has U+27E8).
    assert "&amp;AMP;" in stored and "&amp;check;" in stored
    assert "\u2329" in stored and "\u27e8" not in stored
    assert verify(stored, "html", checks).verified
    assert not verify(before, "html", checks).verified


def test_references_to_no_number_are_read_as_libxml2_stores_them(
    admin_client: httpx2.Client, sandbox_book: int
) -> None:
    # libxml2 up to 2.13 drops a `&#` or `&#x` that starts no number, and a `;` right after
    # it, and ends an attribute's value there.
    sent = '<p title="x&#;y">a&#;b, c&#a; d&#x;e &#</p>'
    body = {"book_id": sandbox_book, "name": "No number", "html": sent}
    page = _expect(api(admin_client, "POST", "/pages", json=body), 200)
    stored = _expect(api(admin_client, "GET", f"/pages/{page['id']}"), 200)["raw_html"]

    assert "&amp;#" not in stored
    assert same_page(stored, sent)


IDS = (
    "<p>Install</p>\n"
    '<h2 id="bkmrk-install">Install</h2>\n'
    "<h2>  Step 1:\tInstalling the   Server  </h2>\n"
    "<p>ÄBC&nbsp;d <b>bold</b> a~b+c</p>\n"
    '<div id="x"><p id="bkmrk-install">Again</p></div>\n'
    '<p><a href="#x">to x</a></p>'
)


def test_html_gets_the_ids_verification_expects(
    admin_client: httpx2.Client, sandbox_book: int
) -> None:
    body = {"book_id": sandbox_book, "name": "Stored ids", "html": IDS}
    page = _expect(api(admin_client, "POST", "/pages", json=body), 200)
    stored = _expect(api(admin_client, "GET", f"/pages/{page['id']}"), 200)["raw_html"]

    # The first paragraph takes the heading's id, so BookStack numbers the heading's; it
    # makes the others from the text, the div's before the paragraph's in it.
    assert re.findall(r'\sid="([^"]*)"', stored) == [
        "bkmrk-install",
        "bkmrk-install-1",
        "bkmrk-step-1%3A-installing-t",
        "bkmrk-%C3%84bc%C2%A0d-bold-a%7Eb%2Bc",
        "bkmrk-again",
        "bkmrk-again-1",
        "bkmrk-to-x",
    ]
    assert 'href="#bkmrk-again"' in stored
    assert same_page(stored, IDS)

    # BookStack keeps ids swapped between two headings; the page before is not the page sent.
    swapped = (
        stored.replace('"bkmrk-install"', '"swap"')
        .replace('"bkmrk-install-1"', '"bkmrk-install"')
        .replace('"swap"', '"bkmrk-install-1"')
    )
    _expect(api(admin_client, "PUT", f"/pages/{page['id']}", json={"html": swapped}), 200)
    restored = _expect(api(admin_client, "GET", f"/pages/{page['id']}"), 200)["raw_html"]
    assert re.findall(r'\sid="([^"]*)"', restored)[:2] == ["bkmrk-install-1", "bkmrk-install"]
    assert same_page(restored, swapped)
    assert not same_page(stored, swapped)
