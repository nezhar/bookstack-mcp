"""HTML compared the way BookStack stores it."""

import pytest

from bookstack_mcp.editing._markup import markup


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("<P CLASS='a'  ID=\"bkmrk-x\">Hi</P>", '<p class="a">Hi</p>'),
        ('<p id="intro">Hi</p>', '<p id="intro">Hi</p>'),
        ("<br/>\n\n<hr />", "<br> <hr>"),
        ("a &lt; b &amp;&amp; c &gt; d", "a &lt; b &amp;&amp; c > d"),
        ("a < b & c", "a &lt; b &amp; c"),
        ("&#60;b&#x3e; &copy; &foo; &copy 2026", "&lt;b> © &amp;foo; &amp;copy 2026"),
        ('<input type=checkbox checked="checked">', '<input type="checkbox" checked="">'),
        ('<a href=" a%20b" name="x%20y">l</a>', '<a href="a b" name="x y">l</a>'),
        ('<p class="a" class="b">x</p>', '<p class="a">x</p>'),
        ('<p title="a > b &quot;c&quot;">x</p>', '<p title="a > b &quot;c&quot;">x</p>'),
        ("<!-- a  <b> --><!DOCTYPE html>", "<!-- a <b> --><!DOCTYPE html>"),
        ("<script>if (a<b && c) {}</script>", "<script>if (a<b && c) {}</script>"),
        ("<style>p > a { }", "<style>p > a { }"),
        ('class="a">Hi & bye', 'class="a">Hi &amp; bye'),
        ("Hi <a href='x' title=", 'Hi <a href="x" title='),
    ],
)
def test_markup_undoes_bookstacks_rewrites_only(text: str, expected: str) -> None:
    assert markup(text) == expected
