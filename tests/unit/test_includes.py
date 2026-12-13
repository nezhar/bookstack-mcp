"""find_includes: the pages a stored page's HTML can include, and text that could join into a tag.

The cases mirror what BookStack's include parser (26.05 and 26.09) does with them.
"""

from __future__ import annotations

import pytest

from bookstack_mcp.content.includes import Includes, find_includes


@pytest.mark.parametrize(
    ("stored", "ids"),
    [
        ("<p>No includes here.</p>", set()),
        ("", set()),
        ("<p>See {{@12}} and {{@7#bkmrk-setup}}.</p>", {12, 7}),
        ("<p>{{@ 5}}</p><p>{{@\t6}}</p>", {5, 6}),
        ("<p>{{@005}}</p>", {5}),
        # The id is the digits after {{@, whatever follows them.
        ("<p>{{@5abc}}</p>", {5}),
        # A tag without }} counts too: text joined to it later may close it.
        ("<p>{{@5 and later</p>", {5}),
        # Entities are decoded and control characters dropped before BookStack matches.
        ("<p>&#123;&#123;@5&#125;&#125;</p>", {5}),
        ("<p>&#x7b;{&#64;6}}</p>", {6}),
        ("<p>{{\x01@7}}</p>", {7}),
        ("<p>{{&#1;@8}}</p>", {8}),
        # Code blocks and attributes are read too (BookStack resolves tags in code blocks).
        ("<pre><code>{{@9}}</code></pre>", {9}),
        ('<p title="{{@10}}">x</p>', {10}),
        # Not a tag: no digit right after {{@ and one optional whitespace character.
        ("<p>{{@x}} {{@  5}} {@5}} {{5}}</p>", set()),
        ("<p>{{@99999999999999999999}}</p>", {99999999999999999999}),
    ],
)
def test_page_ids(stored: str, ids: set[int]) -> None:
    assert find_includes(stored).page_ids == ids


@pytest.mark.parametrize(
    "stored",
    [
        "<p>See {{@12}} and {{@7#bkmrk-setup}}.</p>",
        "<p>{{@5}}</p><p>{{@6}}</p>",
        "<p>{{@5}}{{@6}}</p>",
        "<pre><code>function f() {\n  return {a: 1};\n}\n</code></pre>",
        "<p>Mail me@example.com or {{@5}}.</p><p>x</p>",
        "<p>{{@5}}</p>",
        "",
    ],
)
def test_ordinary_text_does_not_join(stored: str) -> None:
    assert find_includes(stored).joinable is False


@pytest.mark.parametrize(
    "stored",
    [
        # Right before a tag: what replaces the tag completes the start.
        "<p>{{@{{@7#s}}}}</p>",
        "<p>{{{{@7#s}}@5}}</p>",
        "<p>{{{@7}}</p>",
        "<p>{{@ {{@7#s}}5}}</p>",
        "<p>{{@5{{@7#s}}}}</p>",
        "<p>&#123;{{@7#s}}</p>",
        "<p>{\x01{{@7#s}}</p>",
        # At the end of a run of text: as included content, it joins the text after its tag.
        '<p id="s">x{{@</p>',
        '<p id="s">x{</p>',
        '<p id="s">x{{@5</p>',
        '<p id="s">x{{@ </p>',
        "x{{@",
        "<p>a {</p>",
    ],
)
def test_text_that_could_join_into_a_tag(stored: str) -> None:
    assert find_includes(stored).joinable is True


def test_result_type() -> None:
    assert find_includes("<p>{{@1}}</p>") == Includes(frozenset({1}), joinable=False)
