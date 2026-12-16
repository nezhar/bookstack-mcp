"""HTML compared the way BookStack stores it."""

import time
from collections.abc import Callable

import pytest

from bookstack_mcp.editing._markup import (
    _page,
    ids_around,
    markup,
    pieces_around,
    same_page,
    start_tags,
    well_nested,
)
from bookstack_mcp.editing.verify import Checks, verify

from .growth import assert_linear


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("<P CLASS='a'  ID=\"bkmrk-x\">Hi</P>", '<p class="a">Hi</p>'),
        ('<p id="intro">Hi</p>', '<p id="intro">Hi</p>'),
        ("<br/>\n\n<hr />", "<br> <hr>"),
        ("a &lt; b &amp;&amp; c &gt; d", "a &lt; b &amp;&amp; c > d"),
        ("a < b & c", "a &lt; b &amp; c"),
        ("&#60;b&#x3e; &copy; &foo; &copy 2026", "&lt;b> © &amp;foo; &amp;copy 2026"),
        # libxml2 knows HTML 4's named references: no others, and `&lang;` as U+2329.
        ("&AMP; &check; &lang; &apos;", "&amp;AMP; &amp;check; \u2329 '"),
        ('<p title="&AMP; &lang;">x</p>', '<p title="&amp;AMP; \u2329">x</p>'),
        # A numeric one as the character it numbers, 128 to 159 too, or nothing where XML
        # does not allow that character.
        (
            "&#128;&#x9F; &#0;&#00;&#x0;&#1;&#12;&#xD800;&#xFFFE;&#x110000;&#99999999;x",
            "\x80\x9f x",
        ),
        (
            '<p title="&#150;&#x7F;&#xFDD0;&#x10FFFF;">x</p>',
            '<p title="\x96\x7f\ufdd0\U0010ffff">x</p>',
        ),
        ('<input type=checkbox checked="checked">', '<input type="checkbox" checked="">'),
        ('<a href=" a b" name="x y">l</a>', '<a href="a%20b" name="x%20y">l</a>'),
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


def test_page_with_a_reference_from_128_to_159_is_the_page_bookstack_stores() -> None:
    sent = '<h2>X&#128;Y</h2><p><a href="#bkmrk-h" title="t&#128;">to</a></p>'
    stored = (
        '<h2 id="bkmrk-x%C2%80y">X\x80Y</h2>'
        '<p id="bkmrk-to"><a href="#bkmrk-h" title="t\x80">to</a></p>'
    )
    assert same_page(stored, sent)


@pytest.mark.parametrize(
    ("stored", "sent"),
    [
        ('<p id="bkmrk-a">a</p>\n<p id="bkmrk-b">b</p>', "<p>a</p>\n<p>b</p>"),
        ('<p id="bkmrk-a">a</p>', "\n\n<p>a</p>\r\n"),
        ('<pre id="bkmrk-a-b">a\nb</pre>', "<pre>a\r\nb</pre>"),
        ('<p id="bkmrk-xy">x<br>y</p>', "<p>x<br/>y</p>"),
        ('<p id="bkmrk-xy">x<br>y</p>', "<p>x<br></br>y</p>"),
        ('<div id="bkmrk-"></div>', "<div/>"),
        ('<p id="bkmrk-a%C2%A0b">a&nbsp;b</p>', "<p>a\xa0b</p>"),
        ('<p id="bkmrk-1-%3C-2">1 &lt; 2</p>', "<p>1 < 2</p>"),
        ('<script id="bkmrk-a%3Cb">a<b</script>', "<script>a<b</script>"),
        ('<p id="bkmrk-x">x</p><!-- note -->', "<p>x</p><!-- note -->"),
        (
            '<h2 id="bkmrk-a">A</h2><p id="bkmrk-to-a"><a href="#bkmrk-a">to A</a></p>',
            '<h2 id="a">A</h2><p><a href="#a">to A</a></p>',
        ),
        (
            '<p id="bkmrk-x"><a href="#elsewhere">x</a></p>',
            '<p><a href="#elsewhere">x</a></p>',
        ),
        # A link directly in the body keeps its target: BookStack only points the links
        # nested in an element at new ids.
        (
            '<h2 id="bkmrk-a">A</h2><a href="#a" id="bkmrk-to-a">to A</a>',
            '<h2 id="a">A</h2><a href="#a">to A</a>',
        ),
        # Of elements given the same id, a link follows the last.
        (
            '<h2 id="bkmrk-a">A</h2><h2 id="bkmrk-b">B</h2>'
            '<p id="bkmrk-x"><a href="#bkmrk-b">x</a></p>',
            '<h2 id="a">A</h2><h2 id="a">B</h2><p><a href="#a">x</a></p>',
        ),
        # "#" and "" name no id, as an element without one has: a nested link with either
        # follows the last element BookStack gave an id to in place of none.
        (
            '<p id="bkmrk-one">one</p><p id="bkmrk-two-top-e">'
            'two <a href="#bkmrk-two-top-e">top</a> <a href="#bkmrk-two-top-e">e</a></p>',
            '<p>one</p><p>two <a href="#">top</a> <a href="">e</a></p>',
        ),
        # Only an id that PHP takes for true ("0" is not) makes a nested element take one.
        (
            '<div id="bkmrk-zl">z<p><a href="#bkmrk-zl">l</a></p></div>',
            '<div id="0">z<p><a href="#0">l</a></p></div>',
        ),
        (
            '<p id="bkmrk-nl"><span id="0">n</span><a href="#0">l</a></p>',
            '<p><span id="0">n</span><a href="#0">l</a></p>',
        ),
        (
            '<p id="bkmrk-"><img src="/uploads/images/gallery/2026-12/a.png" alt="a"></p>',
            '<p><img alt="a" src="data:image/png;base64,AAAA"></p>',
        ),
        # libxml2 up to 2.13 drops a `&#` or `&#x` that starts no number, and a `;` right
        # after it; an attribute's value ends at it, as at a reference to no character.
        (
            '<p id="bkmrk-ab%7Cab%7Caa%3Bb%7Ca-65%3Bb%7Cag">ab|ab|aa;b|a 65;b|ag;b|a</p>',
            "<p>a&#;b|a&#X;b|a&#a;b|a&# 65;b|a&#xg;b|a&#</p>",
        ),
        (
            '<p title="a" class="k" lang="x" id="bkmrk-5">5</p>',
            '<p title="a&#;b" class="k&#xg;z" lang="x&#0;y">5</p>',
        ),
    ],
)
def test_same_page_allows_for_bookstacks_rewrites(stored: str, sent: str) -> None:
    assert same_page(stored, sent)


@pytest.mark.parametrize(
    ("stored", "sent"),
    [
        ('<p id="bkmrk-a-b">a b</p>', "<p>a  b</p>"),
        ('<p id="bkmrk-a%C2%A0b">a b</p>', "<p>a&nbsp;b</p>"),
        ('<p id="bkmrk-%3Cb%3Eb%3C%2Fb%3E"><b>b</b></p>', "<p>&lt;b&gt;b&lt;/b&gt;</p>"),
        ('<p id="bkmrk-a">a</p>', "<p>a</p><p>b</p>"),
        ('<p id="bkmrk-a" class="x">a</p>', "<p>a</p>"),
        ('<p id="bkmrk-a">a</p>', "<div>a</div>"),
        ('<script id="bkmrk-a%3Cb">a&lt;b</script>', "<script>a<b</script>"),
        # BookStack points no link directly in the body at a new id.
        (
            '<h2 id="bkmrk-a">A</h2><a href="#bkmrk-a" id="bkmrk-to-a">to A</a>',
            '<h2 id="a">A</h2><a href="#a">to A</a>',
        ),
        (
            '<h2 id="bkmrk-a">A</h2><h2 id="bkmrk-b">B</h2>'
            '<p id="bkmrk-x"><a href="#bkmrk-b">x</a></p>',
            '<h2 id="a">A</h2><h2 id="b">B</h2><p><a href="#a">x</a></p>',
        ),
        (
            '<h2 id="bkmrk-a">A</h2><h2 id="bkmrk-b">B</h2>'
            '<p id="bkmrk-x"><a href="#bkmrk-a">x</a></p>',
            '<h2 id="a">A</h2><h2 id="a">B</h2><p><a href="#a">x</a></p>',
        ),
        (
            '<p id="bkmrk-one">one</p><p id="bkmrk-two-top">two <a href="#">top</a></p>',
            '<p>one</p><p>two <a href="#">top</a></p>',
        ),
        ('<p id="bkmrk-"><img src="x.png" alt="b"></p>', '<p><img src="data:x" alt="a"></p>'),
        ('<p id="bkmrk-"><img src="x.png"></p>', '<p><img src="y.png"></p>'),
        # BookStack empties the source of an image it could not upload.
        (
            '<p id="bkmrk-"><img src="" alt="a"></p>',
            '<p><img src="data:image/png;base64,AA" alt="a"></p>',
        ),
        # Ids BookStack keeps, or makes from the text, that the page does not have.
        (
            '<h2 id="bkmrk-setup">Setup</h2><h2 id="bkmrk-install">Install</h2>',
            '<h2 id="bkmrk-install">Setup</h2><h2 id="bkmrk-setup">Install</h2>',
        ),
        ('<h2 id="bkmrk-start">Install</h2>', "<h2>Install</h2>"),
    ],
)
def test_same_page_keeps_real_differences(stored: str, sent: str) -> None:
    assert not same_page(stored, sent)


@pytest.mark.parametrize(
    ("stored", "sent"),
    [
        # A `bkmrk` id an element before took, and any other id, is made from the text:
        # numbered when taken, the first 20 characters, trimmed, each run of whitespace a
        # `-`, ASCII letters in lower case and the rest URL-encoded.
        (
            '<p id="bkmrk-install">Install</p><h2 id="bkmrk-install-1">Install</h2>'
            '<p id="bkmrk-install-2">Install</p>',
            '<p>Install</p><h2 id="bkmrk-install">Install</h2><p>Install</p>',
        ),
        (
            '<h2 id="bkmrk-step-1%3A-installing-t">  Step 1:\tInstalling the   Server  </h2>'
            '<p id="bkmrk-%C3%84bc%C2%A0d">ÄBC&nbsp;d</p>',
            "<h2>  Step 1:\tInstalling the   Server  </h2><p>ÄBC&nbsp;d</p>",
        ),
        # Script text is text; a comment is not.
        (
            '<div id="bkmrk-a-s%28%29b">\n  <p>a <!-- c --><script>s()</script>b</p></div>'
            '<p id="bkmrk-a%7Eb%2Bc">a~b+c</p>',
            '<div id="x">\n  <p>a <!-- c --><script>s()</script>b</p></div><p>a~b+c</p>',
        ),
    ],
)
def test_same_page_wants_the_ids_bookstack_gives(stored: str, sent: str) -> None:
    assert same_page(stored, sent)
    assert not same_page(stored.replace('id="bkmrk-', 'id="bkmrk-z', 1), sent)


@pytest.mark.parametrize(
    ("stored", "sent"),
    [
        ('<p id="bkmrk-x"><a href="/a%2Fb">x</a></p>', '<p><a href="/a/b">x</a></p>'),
        (
            '<p id="bkmrk-x"><a href="https://h/p%3Fq=1">x</a></p>',
            '<p><a href="https://h/p?q=1">x</a></p>',
        ),
        ('<p id="bkmrk-x"><a href="/?q=a%26b">x</a></p>', '<p><a href="/?q=a&amp;b">x</a></p>'),
        ('<p id="bkmrk-x"><a href="/a%23b">x</a></p>', '<p><a href="/a#b">x</a></p>'),
    ],
)
def test_escaped_url_characters_stay_distinct(stored: str, sent: str) -> None:
    assert not same_page(stored, sent)
    assert markup(stored) != markup(sent)


@pytest.mark.parametrize(
    "stored",
    [
        # libxml2 2.9 escapes all but a few reserved characters, 2.13 and 2.14 only space,
        # control and non-ASCII characters; 2.15 keeps the leading whitespace.
        '<p id="bkmrk-x"><a href="/a%20b/%C3%BC%5B1%5D?x=1&amp;y=%26">x</a></p>',
        '<p id="bkmrk-x"><a href="/a%20b/%C3%BC[1]?x=1&amp;y=%26">x</a></p>',
        '<p id="bkmrk-x"><a href=" /a%20b/%C3%BC[1]?x=1&amp;y=%26">x</a></p>',
    ],
)
def test_url_escaping_of_any_libxml2_version_is_undone(stored: str) -> None:
    sent = '<p><a href=" /a b/ü[1]?x=1&amp;y=%26">x</a></p>'
    assert same_page(stored, sent)
    assert markup('<a href="/a b/ü[1]?x=1&amp;y=%26">') in markup(stored)


@pytest.mark.parametrize(
    ("stored", "sent"),
    [
        (
            '<p id="bkmrk-see-setup.">See <a href="#bkmrk-step-1%3A-setup">setup</a>.</p>\n'
            '<h2 id="bkmrk-step-1%3A-setup">Step 1: Setup</h2>',
            '<p>See <a href="#setup">setup</a>.</p>\n<h2 id="setup">Step 1: Setup</h2>',
        ),
        (
            '<p id="bkmrk-see-caf%C3%A9.">See <a href="#bkmrk-caf%C3%A9">café</a>.</p>\n'
            '<h2 id="bkmrk-caf%C3%A9">Café</h2>',
            '<p>See <a href="#café">café</a>.</p>\n<h2 id="café">Café</h2>',
        ),
    ],
)
def test_links_to_ids_bookstack_escaped_keep_their_target(stored: str, sent: str) -> None:
    assert same_page(stored, sent)


_KEPT = '<h2 id="bkmrk-intro">Intro</h2><p id="bkmrk-x"><a href="{}">x</a></p>'


@pytest.mark.parametrize(
    ("stored", "sent"),
    [
        # Only `#` and the id link to an element BookStack keeps: `bkmrk-intro` is a relative
        # URL, and BookStack does not touch it or `##bkmrk-intro`.
        ("#bkmrk-intro", "bkmrk-intro"),
        ("bkmrk-intro", "#bkmrk-intro"),
        ("#bkmrk-intro", "##bkmrk-intro"),
        ("##bkmrk-intro", "#bkmrk-intro"),
    ],
)
def test_only_a_fragment_links_to_an_id_bookstack_keeps(stored: str, sent: str) -> None:
    assert not same_page(_KEPT.format(stored), _KEPT.format(sent))
    assert not verify(
        _KEPT.format(stored), "html", Checks([], [], must_equal=_KEPT.format(sent))
    ).verified


@pytest.mark.parametrize("sent", ["#intro", "intro", "##intro"])
def test_any_link_to_an_id_bookstack_replaces_follows_it(sent: str) -> None:
    # BookStack points a link at a replaced id whatever `#` come before it (PageContent's
    # updateLinks trims them all).
    stored = '<h2 id="bkmrk-intro">Intro</h2><p id="bkmrk-x"><a href="#bkmrk-intro">x</a></p>'
    assert same_page(stored, f'<h2 id="intro">Intro</h2><p><a href="{sent}">x</a></p>')


@pytest.mark.parametrize(
    "text",
    [
        "x<b " * 10_000,  # tags that never close
        "<a" * 10_000,
        '<a title="' * 10_000,  # quoted values that never close
        "<!x " * 10_000,  # declarations that never close
        "<p>" + "<a href='x' " * 10_000,
    ],
)
def test_html_is_tokenized_in_linear_time(text: str) -> None:
    started = time.perf_counter()
    markup(text + "!")
    same_page(text, text + "!")
    elapsed = time.perf_counter() - started
    # Retrying the tag pattern at every `<` took over 20 s per input here.
    assert elapsed < 1


@pytest.mark.parametrize(
    "page",
    [
        lambda n: "<b>" * n + "</i>" * n,  # end tags of no open element, deep down
        lambda n: "<p>" + '<b id="x"><a href="#x">x</a>' * n,  # links BookStack follows
        lambda n: "<p>x</p>" * n,  # ids BookStack numbers
        # ids made from text after much whitespace
        lambda n: '<b id="a"> ' * n + "\n" * n + "x" + " " * n + "y",
    ],
)
def test_pages_are_compared_in_linear_time(page: Callable[[int], str]) -> None:
    def compare(text: str) -> bool:
        _page.cache_clear()
        return same_page(text, text)

    assert_linear(page, compare, size=100, max_size=100_000, base_seconds=0.02)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        # A tag left open at the end is text, from its `<` on.
        ("<p>a</p><b class='x", "<p>a</p><b class='x"),
        ('<p>a</p><a title="x <b>y</b>', '<p>a</p><a title="x <b>y</b>'),
        ("<p>a</p><!DOCTYPE", "<p>a</p><!DOCTYPE"),
        ("<p>a</p><!-- open", "<p>a</p><!-- open"),
        # A quote inside an unquoted value or a name is a character, not a quoted value.
        ("<p title=it's>x</p>", '<p title="it\'s">x</p>'),
    ],
)
def test_unclosed_markup_at_the_end_is_text(text: str, expected: str) -> None:
    assert markup(text) == expected


@pytest.mark.parametrize(
    ("text", "start", "end", "pieces"),
    [
        # The text pieces that reach into the span or touch it, and the start tags in it.
        ("<p>a</p><p>x &lt;y&gt;  &amp; z</p>", 11, 12, [("x &lt;y> &amp; z", True)]),
        ("<p>a</p><p>b</p>", 4, 4, [("a", True)]),
        ("<p>a</p><p>b</p>", 8, 8, [("<p>", False)]),
        ('<p id="bkmrk-x" class="c">a</p>', 0, 30, [('<p class="c">', False), ("a", True)]),
        ("<style>p {}</style><p>a</p>", 0, 22, [("<style>", False), ("<p>", False), ("a", True)]),
        # Start tags without what BookStack may change: ids and in-page links' targets.
        ("<p class=c>a<br/></p>", 0, 17, [('<p class="c">', False), ("a", True), ("<br>", False)]),
        # A link with the target BookStack stores: the new id of an element it renamed, if
        # the link is nested and points at one, else as written.
        (
            '<p id="mine">a</p><a href="#mine">b</a>',
            0,
            39,
            [("<p>", False), ("a", True), ('<a href="#mine">', False), ("b", True)],
        ),
        (
            '<p id="mine">a</p><p><a href="#mine">b</a></p>',
            0,
            46,
            [
                ("<p>", False),
                ("a", True),
                ("<p>", False),
                ('<a href="#bkmrk-a">', False),
                ("b", True),
            ],
        ),
        # Not embedded images, whose source BookStack replaces, nor tags or text libxml2 may
        # read otherwise.
        ('<img src="data:image/png;base64,AA" alt="x">', 0, 44, []),
        ("<p title=it's>a</p>", 0, 19, [("a", True)]),
        ('<p a="b"c>a</p>', 0, 15, [("a", True)]),
        ("<p>b </ c</p>", 3, 9, []),
        ("<p>  </p>", 3, 5, []),
    ],
)
def test_pieces_around_a_change(
    text: str, start: int, end: int, pieces: list[tuple[str, bool]]
) -> None:
    assert pieces_around(text, start, end) == pieces


@pytest.mark.parametrize(
    ("text", "nested"),
    [
        ("<p>a <b>b</b></p><ul><li>c</li></ul><table><tr><td><p>d</p></td></tr></table>", True),
        ('<div><h2>a</h2><p>b <a href="#x">c</a></p></div><p>d', True),  # one left open
        # Elements libxml2 closes where one starts that cannot be in them, read so.
        ('<p id="x">a<ul><li>b</li></ul>c</p>', True),
        ("<h2>a<table><tr><td>b</td></tr></table></h2>", True),
        ('<p><a href="#x">a <a href="#y">b</a></a></p>', True),
        ("<ul><li>a<li><li>b</li></ul>", True),  # as libxml2 stores an empty list item
        ("<dl><dt>a<dd>b<dt>c</dl><select><option>d<option>e</select>", True),
        ("<table><tr><td>a<td>b<tr><th>c</table><p>d<div>e</div>", True),
        ("<ul><li>a</ul><p><b>b</p>", True),  # end tags that close the elements left open
        ("<div><table><tr><td>a</div>", False),  # libxml2 leaves out the end tag of the div
        ("<ul><ol><li>a</li></ol></ul>", False),  # libxml2 2.9 closes the first list
        # Tags of the page's structure, which libxml2 drops or ends the body at.
        ("<p>a</p><body><p>b</p>", False),
        ("<p>a</p></html><p>b</p>", False),
        # Content libxml2 2.14 reads as text, or 2.13 ends at a `</`.
        ("<textarea><b>a</b></textarea>", False),
        ("<xmp>a &amp; b</xmp>", False),
        ("<textarea>a b</textarea><iframe src='/x'></iframe>", True),
        ("<div><style>a</div>b</style></div>", False),
        # What follows a void element libxml2 before 2.15 does not know as such is in it.
        ("<p>a<wbr>b</p>", False),
        ("<video><source src='/a'></video><p>a<wbr></p>", True),
        ("<p>a<embed src='/x'></embed>b</p>", True),
        ("<p>a<embed src='/x'></track>b</p>", False),  # only its own end tag closes it
    ],
)
def test_pages_libxml2_builds_as_written_are_well_nested(text: str, nested: bool) -> None:
    assert well_nested(text) is nested


@pytest.mark.parametrize("end", [9, 40])
def test_ids_around_places_past_what_their_reads_may_take_are_read_with_the_whole_text(
    end: int,
) -> None:
    # Read from its `<`, the tag around the first place runs on over the second: read so
    # again, it would take the text twice. The second place and the third are read as the
    # whole text reads, as the tag around the first one and a paragraph.
    tag = "<div x <i y " + "x " * 500 + ">"
    text = tag + '<p id="bkmrk-a">a</p>'
    places = [(0, 1, 2), (7, 8, end), (len(tag), len(tag) + 1, len(tag) + 2)]
    assert ids_around(text, places) == {"bkmrk-a"}
    assert ids_around(text, places[2:]) == {"bkmrk-a"}


def test_start_tags_of_pages_libxml2_builds_otherwise_can_count_in_page_links_loosely() -> None:
    sent = '<div id="x"><table><tr><td>a</div><a href="#x">d</a></td></tr></table><p>e</p>'
    # libxml2 leaves out the end tag of the division in the cell: the link is in the cell,
    # and BookStack points it at the division's new id, though written after the division.
    stored = (
        '<div id="bkmrk-ade"><table><tr><td>a<a href="#bkmrk-ade">d</a></td></tr></table>'
        "<p>e</p></div>"
    )
    assert start_tags(sent) != start_tags(stored)
    assert start_tags(sent, True) == start_tags(stored, True)


def test_start_tags_are_counted_as_bookstack_stores_them_without_ids() -> None:
    sent = (
        '<p id="bkmrk-a">x</p><P ID="mine">y</P><p class=\'c\'>z <a href="#mine">m</a> '
        '<a href="mine">n</a> <a href="#bkmrk-a">o</a> <a href="#nowhere">p</a></p>'
        '<a href=" #top" title=t>a</a><img src="/i.png" alt="x"/>'
    )
    # BookStack points the nested links to "mine" at its new id; it keeps the others.
    stored = (
        '<p id="bkmrk-a">x</p><p id="bkmrk-y">y</p><p class="c" id="bkmrk-z-m-n-o-p">z '
        '<a href="#bkmrk-y">m</a> <a href="#bkmrk-y">n</a> <a href="#bkmrk-a">o</a> '
        '<a href="#nowhere">p</a></p><a href="#top" title="t" id="bkmrk-a-1">a</a>'
        '<img src="/i.png" alt="x" id="bkmrk-">'
    )
    assert (
        start_tags(sent)
        == start_tags(stored)
        == {
            "<p>": 2,
            '<p class="c">': 1,
            '<a href="#bkmrk-y">': 2,
            '<a href="#bkmrk-a">': 1,
            '<a href="#nowhere">': 1,
            '<a href="#top" title="t">': 1,
            '<img src="/i.png" alt="x">': 1,
        }
    )
