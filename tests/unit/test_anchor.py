"""Comment anchors: cyrb53, the hash normalisation, HTML text spans, finding and resolving refs."""

from __future__ import annotations

import random
import re
import time

import pytest

from bookstack_mcp.content import anchor as anchor_module
from bookstack_mcp.content.anchor import (
    JS_WHITESPACE,
    MAX_REF_LENGTH,
    TITLE_ID,
    AnchorError,
    PageText,
    anchor_text,
    cyrb53,
    find_anchor,
    hash_text,
    resolve,
    utf16_len,
)

from .growth import assert_linear

STORED_REF = re.compile(r"^bkmrk-(.*?):\d+:(\d*-\d*)?$")
"""The pattern BookStack's `CommentRepo::create` stores refs for."""


# -- cyrb53 and the normalisation ------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        # Computed with BookStack's cyrb53 (resources/js/services/util.ts) in Node 22.
        ("", "3338908027751811"),
        ("Hello world", "3494146707865688"),
        ("Café crème brûlée", "3674747906351994"),
        ("Emoji 😀 test", "6537772987787460"),
        ("Retentionperiodof 6 months", "1352662167040077"),
    ],
)
def test_cyrb53_matches_bookstack(text: str, expected: str) -> None:
    assert cyrb53(text) == expected


def test_hash_deletes_whitespace_runs_before_hashing() -> None:
    assert hash_text("Retention  period\n  of 6 months") == "1352662167040077"
    assert hash_text("Retention  period\n  of 6 months") == cyrb53("Retentionperiodof 6 months")


@pytest.mark.parametrize(
    ("text", "normalised"),
    [
        ("a b", "a b"),  # a single whitespace character stays
        ("a  b", "ab"),
        ("a\u00a0\u00a0b", "ab"),  # no-break space is whitespace to JavaScript
        ("a\ufeff\ufeffb", "ab"),  # and so is the byte order mark
        ("a\x1c\x1cb", "a\x1c\x1cb"),  # Python's \s matches these, JavaScript's does not
        ("a\x85\x85b", "a\x85\x85b"),
    ],
)
def test_hash_uses_javascript_whitespace(text: str, normalised: str) -> None:
    assert hash_text(text) == cyrb53(normalised)


def test_utf16_len_counts_code_units() -> None:
    assert utf16_len("") == 0
    assert utf16_len("café") == 4
    assert utf16_len("😀") == 2
    assert utf16_len("a\U00020000b") == 4


# -- parsing ---------------------------------------------------------------------------


def spans(page: PageText) -> dict[str, str]:
    return {e.id: page.element_text(e) for e in page.elements}


def test_parse_starts_with_the_page_title() -> None:
    page = PageText.parse('<p id="bkmrk-a">Body</p>', title="Café & <Page>")
    assert page.text == "Café & <Page>\nBody"
    assert page.elements[0].id == TITLE_ID
    assert spans(page) == {TITLE_ID: "Café & <Page>", "bkmrk-a": "Body"}
    assert page.content_start == len("Café & <Page>\n")


def test_parse_collects_text_content_like_a_browser() -> None:
    html = (
        '<p id="a">Fish &amp; chips<br>&lt;b&gt;<!-- note --><template>hidden</template></p>'
        '<pre id="b">\nfirst\nsecond</pre>'
        '<p id="c">before<div id="d">inside</div>after</p>'
        '<ul id="e"><li id="f">one<li id="g">two</ul>'
        '<h1 id="h">One<h2 id="i">Two</h2></h1>'
        '<p id="j">x\r\ny\rz<img id="k" src="x.png"></p>'
    )
    assert spans(PageText.parse(html)) == {
        TITLE_ID: "",
        "a": "Fish & chips<b>",
        "b": "first\nsecond",  # the newline right after <pre> is dropped
        "c": "before",  # a <div> closes the open <p>
        "d": "inside",
        "e": "onetwo",
        "f": "one",  # an <li> closes the open <li>
        "g": "two",
        "h": "One",  # a heading closes an open heading
        "i": "Two",
        "j": "x\ny\nz",
        "k": "",
    }


def test_parse_keeps_script_text_and_ignores_stray_end_tags() -> None:
    page = PageText.parse('<p id="a">A<script>var x = "</p>";</script></span>B</p>')
    assert spans(page)["a"] == 'Avar x = "</p>";B'


def test_a_start_tag_closes_an_open_element_only_within_its_scope() -> None:
    html = (
        '<ul><li id="a">one<ul><li id="b">two<li id="c">three</ul>four</ul>'
        '<p id="p">five<button><div id="d">six</div></button>seven</p>'
        '<dl><dt id="t">term<div><dd id="e">def</div></dl>'
    )
    assert spans(PageText.parse(html)) == {
        TITLE_ID: "",
        "a": "onetwothreefour",  # an <li> in a nested list leaves the outer <li> open
        "b": "two",
        "c": "three",
        "p": "fivesixseven",  # a <div> inside a <button> leaves the <p> around it open
        "d": "six",
        "t": "term",  # a <dd> closes the open <dt>, through a <div>
        "e": "def",
    }


@pytest.mark.parametrize(
    "inner",
    [
        "<hr>",  # closes an open <p>, if there is one before a <button> or <table>
        "</p>",  # closes nothing: no <p> is open
        "<li>x",  # closes an open <li> and an open <p>
        "<dd>x",
    ],
)
def test_parsing_deeply_nested_html_takes_linear_time(inner: str) -> None:
    # Looking for the element a tag closes walked the open elements: 4,000 of these inside
    # 4,000 <div> elements took about a second, 4.8 MB of <hr> inside 255 of them 37 s.
    def page(count: int) -> str:
        return "<div>" * count + inner * count + "</div>" * count

    assert spans(PageText.parse('<div id="a">' + page(3) + "</div>")) == {
        TITLE_ID: "",
        "a": "xxx" if "x" in inner else "",
    }
    assert_linear(page, PageText.parse, size=500, max_size=50_000, base_seconds=0.01)


def test_by_id_finds_the_first_element_with_an_id() -> None:
    page = PageText.parse('<p id="bkmrk-x">first</p><p id="bkmrk-x">second</p>')
    found = page.by_id("bkmrk-x")
    assert found is not None
    assert page.element_text(found) == "first"
    assert page.by_id("bkmrk-none") is None


# -- finding anchors -------------------------------------------------------------------

# Refs that BookStack's page view makes for these selections: computed with the code of
# resources/js/components/pointer.ts and resources/js/services/dom.ts (v26.05.5 and v26.09.2
# agree) in jsdom, on the page view's markup (pages/parts/page-display.blade.php).
BROWSER_REFS = [
    (
        '<p id="bkmrk-intro">Hello world, this is the intro.</p>',
        "this is the",
        "bkmrk-intro:2128300845090979:13-24",
    ),
    (
        '<p id="bkmrk-a">Some <strong>bold <em>and</em> text</strong> here.</p>',
        "bold and text",
        "bkmrk-a:8719585497159432:5-18",
    ),
    (
        '<p id="bkmrk-e">Emoji 😀 test and café crème</p>',
        "test and café",
        "bkmrk-e:3008917372189702:9-22",
    ),
    (
        '<p id="bkmrk-n">Retention&nbsp; period\n  of 6 months</p>',
        "of 6",
        "bkmrk-n:1352662167040077:20-24",
    ),
    (
        '<ul id="bkmrk-l">\n<li>First item</li>\n<li>Second item</li>\n</ul>',
        "Second",
        "bkmrk-l:6699496062112414:12-18",
    ),
    (
        '<ul id="bkmrk-l">\n<li id="bkmrk-l1">First item</li>\n'
        '<li id="bkmrk-l2">Second item</li>\n</ul>',
        "Second it",
        "bkmrk-l2:5573592966772476:0-9",
    ),
    (
        '<table id="bkmrk-t"><tbody><tr><td>A1</td><td>Cell B1 text</td></tr></tbody></table>',
        "B1 text",
        "bkmrk-t:7386792389911320:7-14",
    ),
    (
        '<p id="bkmrk-p">before<div id="bkmrk-d">inside div</div>after</p><p id="bkmrk-q">tail</p>',
        "inside",
        "bkmrk-d:2768223633526256:0-6",
    ),
    (
        '<p id="bkmrk-p">before text<div id="bkmrk-d">inside div</div>after</p>',
        "before t",
        "bkmrk-p:2179817545053256:0-8",
    ),
    (
        '<h2 id="bkmrk-h">Heading two</h2><p id="bkmrk-p">Para</p>',
        "ing tw",
        "bkmrk-h:4843617975158813:4-10",
    ),
    (
        '<p id="bkmrk-b">line a<br>line b</p>',
        "line b",
        "bkmrk-b:8921381807348886:6-12",
    ),
    (
        '<p id="bkmrk-x">Fish &amp; chips &lt;b&gt; tag &#169; 2026</p>',
        "& chips <b>",
        "bkmrk-x:1346164822443175:5-16",
    ),
    (
        '<blockquote id="bkmrk-bq"><p>Quoted para one</p><p>Quoted two</p></blockquote>',
        "para one",
        "bkmrk-bq:927972785554257:7-15",
    ),
    (
        '<div id="bkmrk-wrap"><p id="bkmrk-1">End one.</p><p id="bkmrk-2">Start two</p></div>',
        "one.Start",
        "bkmrk-wrap:2133854437258618:4-13",
    ),
    (
        '<details id="bkmrk-det"><summary>Sum</summary><p>Hidden body text</p></details>',
        "body",
        "bkmrk-det:2469309901916669:10-14",
    ),
    (
        '<p id="bkmrk-c">one\r\ntwo\rthree</p>',
        "three",
        "bkmrk-c:8344091189696291:8-13",
    ),
    (
        '<ul id="bkmrk-u"><li id="bkmrk-i1">alpha<li id="bkmrk-i2">beta</ul>',
        "beta",
        "bkmrk-i2:1695867074782562:0-4",
    ),
    (
        '<p id="bkmrk-cjk">漢字\U0001f600あ target \U00020000 end</p>',
        "target \U00020000 e",
        "bkmrk-cjk:5536892990189993:6-17",
    ),
    (
        '<div id="bkmrk-outer"><p id="bkmrk-inner">The inner text</p> and outer</div>',
        "inner text",
        "bkmrk-inner:5205921257471630:4-14",
    ),
    (
        '<h1 id="bkmrk-h1">One<h2 id="bkmrk-h2">Two</h2></h1>',
        "Two",
        "bkmrk-h2:4447529558494899:0-3",
    ),
    (
        '<p id="bkmrk-t">A<template>hidden</template>B</p>',
        "AB",
        "bkmrk-t:5111820762625256:0-2",
    ),
]


@pytest.mark.parametrize(("html", "quote", "expected"), BROWSER_REFS)
def test_find_anchor_matches_the_page_view(html: str, quote: str, expected: str) -> None:
    anchor = find_anchor(PageText.parse(html, title="Page"), quote)
    assert anchor.content_ref == expected
    assert STORED_REF.match(anchor.content_ref)
    assert anchor.element_id == expected.split(":")[0]


def test_find_anchor_in_the_page_title() -> None:
    page = PageText.parse('<p id="bkmrk-x">Body</p>', title="My Café & <Page>")
    anchor = find_anchor(page, "Café & <Pa")
    assert anchor.content_ref == "bkmrk-page-title:5073732794685481:3-13"


def test_whitespace_in_the_quote_matches_any_whitespace() -> None:
    page = PageText.parse('<p id="bkmrk-n">Keep: Retention&nbsp; period\n  of 6 months.</p>')
    anchor = find_anchor(page, "  Retention period of 6 ")
    # The page view's ref for selecting that text, no-break space included.
    assert anchor.content_ref == "bkmrk-n:3306554785534821:6-30"
    assert anchor.text == "Retention\u00a0 period\n  of 6"


def test_quote_must_be_on_the_page() -> None:
    page = PageText.parse('<p id="bkmrk-a">Hello world</p>')
    with pytest.raises(AnchorError, match="does not appear"):
        find_anchor(page, "Goodbye")
    with pytest.raises(AnchorError, match="does not appear"):
        find_anchor(page, "Hello  World")  # case matters
    with pytest.raises(AnchorError, match="empty"):
        find_anchor(page, " \u00a0\n")


def test_quote_must_appear_once() -> None:
    page = PageText.parse('<p id="bkmrk-a">to be or not to be</p><p id="bkmrk-b">aaa</p>')
    with pytest.raises(AnchorError, match="appears 2 times"):
        find_anchor(page, "to be")
    with pytest.raises(AnchorError, match="appears 2 times"):
        find_anchor(page, "aa")  # overlapping matches count
    assert find_anchor(page, "or not to be").content_ref.startswith("bkmrk-a:")


def test_quote_needs_an_element_a_ref_can_lead_to() -> None:
    page = PageText.parse(
        '<div>No id here</div><p id="custom">Custom id</p><p id="bkmrk-a:b">Colon id</p>'
        '<p id="bkmrk-dup">First</p><p id="bkmrk-dup">Shadowed</p>'
        '<hr id="bkmrk-v"><p id="bkmrk-v">Behind a rule</p>'
    )
    for quote in ("No id", "Custom", "Colon", "Shadowed", "Behind"):
        with pytest.raises(AnchorError, match="not inside one paragraph"):
            find_anchor(page, quote)


def test_shadowed_element_falls_back_to_its_anchorable_parent() -> None:
    page = PageText.parse(
        '<p id="bkmrk-p">x</p><div id="bkmrk-wrap"><p id="bkmrk-p">The text</p></div>'
    )
    anchor = find_anchor(page, "The text")
    assert anchor.element_id == "bkmrk-wrap"
    assert anchor.content_ref.endswith(":0-8")


CODE_PAGE = (
    '<p id="bkmrk-run">Run this:</p>'
    '<pre id="bkmrk-make"><code class="language-sh">make install</code></pre>'
    '<pre><code id="bkmrk-code">make check</code></pre>'
    '<div id="bkmrk-box"><p>Then this:</p><pre>make clean</pre></div>'
    '<div id="bkmrk-tip"><p id="bkmrk-tip-text">Tip: one target</p><pre>make all</pre></div>'
)


@pytest.mark.parametrize("scoped", [False, True])
@pytest.mark.parametrize("quote", ["make install", "make check", "Then this", "make clean"])
def test_a_quote_in_or_around_a_code_block_is_refused(scoped: bool, quote: str) -> None:
    # BookStack's page view replaces each <pre> with a code viewer once it has loaded: the
    # elements inside are gone, and the text of those around it changes.
    raw_html = CODE_PAGE + ("<p>{{@90}}</p>" if scoped else "")
    page = anchor_text({"name": "P", "raw_html": raw_html, "html": CODE_PAGE}, scoped=scoped)
    with pytest.raises(AnchorError, match=r"code block \(<pre>\)"):
        find_anchor(page, quote)


@pytest.mark.parametrize("scoped", [False, True])
def test_a_quote_beside_a_code_block_is_anchored(scoped: bool) -> None:
    raw_html = CODE_PAGE + ("<p>{{@90}}</p>" if scoped else "")
    page = anchor_text({"name": "P", "raw_html": raw_html, "html": CODE_PAGE}, scoped=scoped)
    assert find_anchor(page, "Run this").element_id == "bkmrk-run"
    assert find_anchor(page, "one target").element_id == "bkmrk-tip-text"


def test_a_code_block_in_a_template_does_not_count() -> None:
    page = PageText.parse('<div id="bkmrk-tpl">Not code<template><pre>make</pre></template></div>')
    assert find_anchor(page, "Not code").element_id == "bkmrk-tpl"  # a template is not shown


@pytest.mark.parametrize(
    ("html", "ref", "quote"),
    [
        # Refs the page view made (as for test_find_anchor_matches_the_page_view) before
        # its code viewer replaced the <pre>.
        (
            '<pre id="bkmrk-code">\n\nline one\nline two</pre>',
            "bkmrk-code:7629841439716578:10-18",
            "line two",
        ),
        (
            '<pre id="bkmrk-code"><code class="language-py">\nx = 1\ny = 2</code></pre>',
            "bkmrk-code:6534406992853026:7-12",
            "y = 2",
        ),
    ],
)
def test_an_anchor_in_a_code_block_still_resolves(html: str, ref: str, quote: str) -> None:
    resolved = resolve(PageText.parse(html, title="Page"), ref)
    assert (resolved.status, resolved.quote) == ("resolved", quote)


def test_refs_longer_than_bookstack_stores_are_refused() -> None:
    long_id = "bkmrk-" + "x" * MAX_REF_LENGTH
    page = PageText.parse(f'<p id="{long_id}">Some text</p>')
    with pytest.raises(AnchorError, match="too long"):
        find_anchor(page, "Some text")


def test_limit_refuses_quotes_past_it() -> None:
    html = '<p id="bkmrk-a">Above</p><p id="bkmrk-b">Tag {{@5}} here</p><p id="bkmrk-c">Below</p>'
    page = anchor_text({"name": "P", "html": "", "raw_html": html}, scoped=True)
    assert find_anchor(page, "Above").element_id == "bkmrk-a"
    for quote in ("Tag", "{{@5}}", "Below"):
        with pytest.raises(AnchorError, match="first page include"):
            find_anchor(page, quote)


# -- which text, with and without a scope ----------------------------------------------

SECRET = "Outside secret"  # noqa: S105 - text of an included page outside the scope


def included_page() -> dict[str, str]:
    """A page whose rendered html holds an included page's text."""
    return {
        "name": "Host",
        "raw_html": (
            '<p id="bkmrk-a">Own text</p><p id="bkmrk-b">{{@90}}</p><p id="bkmrk-c">More</p>'
        ),
        "html": f'<p id="bkmrk-a">Own text</p><p id="bkmrk-x">{SECRET}</p><p id="bkmrk-c">More</p>',
    }


def test_without_a_scope_the_rendered_html_is_used() -> None:
    page = anchor_text(included_page(), scoped=False)
    assert SECRET in page.text
    assert page.limit is None
    assert find_anchor(page, SECRET).element_id == "bkmrk-x"


def test_with_a_scope_includes_are_never_read() -> None:
    page = anchor_text(included_page(), scoped=True)
    assert SECRET not in page.text
    assert "{{@90}}" in page.text
    with pytest.raises(AnchorError, match="does not appear"):
        find_anchor(page, SECRET)
    assert find_anchor(page, "Own text").element_id == "bkmrk-a"


def test_with_a_scope_a_page_without_includes_uses_the_rendered_html() -> None:
    page = {
        "name": "P",
        "raw_html": '<p id="bkmrk-a">Text</p>',
        "html": '<p id="bkmrk-a">Shown</p>',
    }
    text = anchor_text(page, scoped=True)
    assert "Shown" in text.text
    assert text.limit is None


def test_rendered_html_is_parsed_without_the_stored_source_checks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # What BookStack may show differently from a stored source only matters there, and
    # tracking it made parsing rendered html 15 to 45 % slower.
    def checked(*args: object) -> bool:
        raise AssertionError("a stored-source check ran on rendered html")

    monkeypatch.setattr(anchor_module._Builder, "_valid", checked)
    monkeypatch.setattr(anchor_module._Builder, "_spoil", checked)
    rendered = '<p id="bkmrk-a">Shown <b>text</b><!-- note --><button>x</button></p><br>'
    page = {"name": "P", "raw_html": "<p>Text</p>", "html": rendered}
    for scoped in (False, True):
        text = anchor_text(page, scoped=scoped)
        assert text.limit is None
        assert find_anchor(text, "Shown text").element_id == "bkmrk-a"


def test_with_a_scope_a_page_without_stored_html_has_only_its_title() -> None:
    text = anchor_text({"name": "Title", "html": f"<p id='bkmrk-a'>{SECRET}</p>"}, scoped=True)
    assert text.text == "Title\n"
    assert find_anchor(text, "Title").element_id == TITLE_ID


# Page 5 as BookStack 26.09 stores and renders it with APP_CONTENT_FILTERING=jfa, where page 90
# (outside the scope) is '<p id="bkmrk-salary">Alice earns 85000</p>'. BookStack resolves
# includes inside a <template>, and HTMLPurifier then drops the template but keeps its content.
TEMPLATE_PAGE = {
    "name": "Guide",
    "raw_html": (
        '<p id="bkmrk-own">Own text here.</p>'
        '<template id="bkmrk-%7B%7B%4090%7D%7D%7B%7B%4090%7D%7D">{{@90}}{{@90}}</template>'
        '<p id="bkmrk-after">After it.</p>'
    ),
    "html": (
        '<p id="bkmrk-own">Own text here.</p><p id="bkmrk-salary">Alice earns 85000</p>'
        '<p id="bkmrk-alice-earns-85000">Alice earns 85000</p><p id="bkmrk-after">After it.</p>'
    ),
}


def test_an_include_inside_a_template_counts() -> None:
    raw = TEMPLATE_PAGE["raw_html"]
    parsed = PageText.parse(raw, title="Guide")
    assert "{{@" not in parsed.text  # a template's content is not text...
    assert parsed.first_include == parsed.text.index("After")  # ...but its include is placed

    page = anchor_text(TEMPLATE_PAGE, scoped=True)
    assert "Alice" not in page.text
    assert page.limit == parsed.first_include
    for quote in ("earns 85", "earns 86"):
        with pytest.raises(AnchorError, match="does not appear"):
            find_anchor(page, quote)
    with pytest.raises(AnchorError, match="first page include"):
        find_anchor(page, "After it")
    assert find_anchor(page, "Own text").element_id == "bkmrk-own"
    assert resolve(page, f"bkmrk-salary:{hash_text('Alice earns 85000')}:0-17").quote is None


def test_elements_holding_or_after_the_first_include_do_not_count_as_above_it() -> None:
    html = (
        '<p id="bkmrk-a">Hi</p><input id="bkmrk-x" type="checkbox">'
        '<div id="bkmrk-d">Text<template>{{@90}}</template></div>'
        '<ul><li id="bkmrk-li"><input id="bkmrk-b" type="checkbox"></li></ul>'
    )
    parsed = PageText.parse(html)
    before = {e.id: e.before_include for e in parsed.elements}
    assert before == {
        TITLE_ID: True,
        "bkmrk-a": True,
        "bkmrk-x": True,
        "bkmrk-d": False,  # holds the template, though no text of it follows the include
        "bkmrk-li": False,
        "bkmrk-b": False,  # empty, at the include's offset, but after it
    }
    page = anchor_text({"name": "P", "raw_html": html, "html": html}, scoped=True)
    assert find_anchor(page, "Hi").element_id == "bkmrk-a"
    with pytest.raises(AnchorError, match="first page include"):
        find_anchor(page, "Text")


@pytest.mark.parametrize(
    ("raw_html", "markdown"),
    [
        ('<p id="bkmrk-a">Own text</p><p>{{&#64;90}}</p>', None),
        ('<p id="bkmrk-a">Own text</p><p>{&lbrace;&commat;90}}</p>', None),
        ('<p id="bkmrk-a">Own text</p><!-- {{@90}} -->', None),
        ('<p id="bkmrk-a" title="{{@90}}">Own text</p>', None),
        ('<p id="bkmrk-a">Own text</p>', "Own text\n\n{{@90}}"),
        # BookStack may read an include in these: in UTF-7, "+AHsAewBA-" is "{{@"
        ('<meta charset="utf-7"><p id="bkmrk-a">Own text</p><p>+AHsAewBA-90+AH0AfQ-</p>', None),
        # libxml2 drops what lies between the braces and the @
        ('<p id="bkmrk-a">Own text</p><p>{{&#0;@90}}</p>', None),
        ('<p id="bkmrk-a">Own text</p><p>{\x01{@90}}</p>', None),
        ('<p id="bkmrk-a">Own text</p>', "Own text\n\n{&#xD800;{@90}}"),
        # libxml2 up to 2.13 drops `</` and `<?` when no name follows them; 2.9 saves the
        # comment as written, and 2.13 ends it at `<!--->`, so the tag is read there.
        ('<p id="bkmrk-a">Own text</p><p>{{</@90}}</p>', None),
        ('<p id="bkmrk-a">Own text</p><p><!--->{{</@90}}--></p>', None),
        ('<p id="bkmrk-a">Own text</p><p><!--->{<?{@90}}--></p>', None),
        # A real end tag beside a lone `</` or `<?` stays markup.
        ('<p id="bkmrk-a">Own text</p><p><!--->{</b></{@90}}--></p>', None),
        ('<p id="bkmrk-a">Own text</p><p>{<?{</b>@90}}</p>', None),
    ],
)
def test_include_tags_are_found_in_the_whole_stored_source(
    raw_html: str, markdown: str | None
) -> None:
    page = {"name": "P", "raw_html": raw_html, "markdown": markdown, "html": f"<p>{SECRET}</p>"}
    text = anchor_text(page, scoped=True)
    assert SECRET not in text.text
    assert text.limit is not None
    if text.first_include is None:  # not placed: only the title can be quoted
        assert text.limit == text.content_start
        with pytest.raises(AnchorError, match="only the title of this page can be quoted"):
            find_anchor(text, "Own text")


@pytest.mark.parametrize(
    ("raw_html", "markdown"),
    [
        ('<p id="bkmrk-a">Hello {{ name }}</p>', None),
        ('<p id="bkmrk-a">Hello {{name}} and {<b>x</b>{</p>', None),
        ('<pre><code>{{ "@" }}</code></pre><p id="bkmrk-a">Hello</p>', None),
        ('<p id="bkmrk-a">Hello</p>', "Hello {{ name }}"),
    ],
)
def test_braces_no_include_tag_can_start_with_do_not_count(
    raw_html: str, markdown: str | None
) -> None:
    # Every include tag starts with {{@: without an @ after the braces, BookStack resolves
    # nothing, and the page view's text is used under a scope as well.
    html = '<p id="bkmrk-a">Hello shown</p>'
    page = anchor_text(
        {"name": "P", "raw_html": raw_html, "markdown": markdown, "html": html}, scoped=True
    )
    assert page.limit is None
    assert find_anchor(page, "Hello shown").element_id == "bkmrk-a"


# -- under a scope, a page with includes: its stored source only -------------------------

PAD = " pad" * 10


def scoped(raw_html: str, html: str = "") -> PageText:
    """The text a page with `raw_html` is anchored in under a scope. With includes, `html` (the
    rendered page, which holds included pages) must not matter."""
    page = anchor_text({"name": "P", "raw_html": raw_html, "html": html}, scoped=True)
    other = {"name": "P", "raw_html": raw_html, "html": f"<p>{SECRET}</p>"}
    assert anchor_text(other, scoped=True) == page
    return page


# PageIncludeParser moves an include tag that sits deeper inside a <p> than as its child to
# before or after the <p> (moveTagNodeToBesideParent): page 90 can come first, with its ids.
@pytest.mark.parametrize(
    "holder",
    [
        "<em>{{@90}}</em>",
        "<b><i>{{@90#bkmrk-tbl}}</i></b>",
        "<template>{{@90}}</template>",
        "{{@ 90}}",
        "{{@90}}",
    ],
)
def test_nothing_in_the_paragraph_holding_an_include_is_above_it(holder: str) -> None:
    raw = (
        '<p id="bkmrk-a">Above it.</p>'
        f'<p id="bkmrk-p"><span id="bkmrk-salary">Alice earns 70000</span>{holder}{PAD}</p>'
    )
    page = scoped(raw)
    assert page.limit == page.text.index("Alice")
    assert find_anchor(page, "Above it").element_id == "bkmrk-a"
    with pytest.raises(AnchorError, match="first page include"):
        find_anchor(page, "Alice earns 70000")


# A <p> nests in a <p> through these. With the first include in the inner one, a later include
# in the outer one moves before the outer <p>, with its ids.
@pytest.mark.parametrize("between", ["template", "button", "object", "marquee"])
def test_nothing_in_the_outermost_paragraph_holding_an_include_is_above_it(between: str) -> None:
    raw = (
        '<p id="bkmrk-a">Above it.</p>'
        f'<p id="bkmrk-outer"><span id="bkmrk-x">Alice own text</span> '
        f"<{between}><p>{{{{@90}}}}</p></{between}> <span>{{{{@91}}}}</span>{PAD}</p>"
    )
    page = scoped(raw)
    assert page.limit == page.text.index("Alice")
    assert find_anchor(page, "Above it").element_id == "bkmrk-a"
    with pytest.raises(AnchorError, match="first page include"):
        find_anchor(page, "Alice own text")


# libxml2, which BookStack parses pages with, keeps these inside an open <p>, where the HTML
# parsing rules close the <p> first: where the include lands cannot be told from the source.
@pytest.mark.parametrize(
    "block",
    [
        "article", "aside", "details", "dialog", "figcaption", "figure", "footer", "header",
        "hgroup", "main", "nav", "search", "section", "summary",
    ],
)  # fmt: skip
def test_an_include_after_html_that_parsers_read_differently_puts_the_limit_at_the_start(
    block: str,
) -> None:
    raw = (
        '<p id="bkmrk-a">Above it.</p>'
        f'<p id="bkmrk-salary">Alice earns 70000<{block}>{{{{@90}}}}</{block}>{PAD}</p>'
    )
    page = scoped(raw)
    assert page.limit == page.content_start
    for quote in ("Above it", "Alice earns 70000"):
        with pytest.raises(AnchorError, match="first page include"):
            find_anchor(page, quote)
    assert find_anchor(page, "P").element_id == TITLE_ID


@pytest.mark.parametrize(
    "before",
    [
        "<ul><li>One<li>Two</li></ul>",  # an element closed by another's start tag
        "<p><b>Bold</p>",  # ... or by an end tag of an element around it
        "<p>Stray</p></div>",
        "<!-- a note -->",
        "<script>var a = 1;</script>",
        "<textarea>Text</textarea>",
        '<meta charset="utf-7">',  # libxml2 2.9 reads what follows in that charset
    ],
)
def test_irregular_html_above_an_include_puts_the_limit_at_the_start(before: str) -> None:
    page = scoped(f'<p id="bkmrk-a">Above it.</p>{before}<p>{{{{@90}}}}</p>')
    assert page.limit == page.content_start
    with pytest.raises(AnchorError, match="first page include"):
        find_anchor(page, "Above it")


# Elements BookStack's content filters (APP_CONTENT_FILTERING) and HTMLPurifier keep as stored.
ORDINARY = (
    '<h2 id="bkmrk-h">A <em>heading</em></h2>'
    '<p id="bkmrk-p">Some <strong>bold</strong>, <code>code</code> and '
    '<a href="https://example.com/x?a=1&amp;b=2" target="_blank">a link</a>.<br>Next line.</p>'
    '<ul id="bkmrk-ul">\n<li>One</li>\n<li>Two <a href="/books/x">here</a></li>\n</ul>'
    '<ol id="bkmrk-ol"><li><p>Step</p><ul><li>Nested</li></ul></li></ol>'
    '<table id="bkmrk-t">\n<colgroup><col width="50"></colgroup>\n<thead><tr><th>Head</th></tr>'
    "</thead>\n<tbody>\n<tr>\n<td>Cell <s>old</s></td>\n</tr>\n</tbody>\n</table>"
    '<blockquote id="bkmrk-q"><p>Quoted</p></blockquote>'
    '<pre id="bkmrk-pre"><code class="language-py">print(1)\n</code></pre>'
    '<ul id="bkmrk-tasks"><li><input type="checkbox" checked disabled> Task</li></ul>'
    '<div id="bkmrk-d"><p>In a div <img src="/img.png" alt="x"></p></div>'
    # Filters remove these, but they hold no text.
    '<p id="bkmrk-void">An <img src="data:image/png;base64,AAAA"> image <input type=text></p>'
)


def test_ordinary_content_above_an_include_is_anchored_on_its_stored_source() -> None:
    page = scoped(ORDINARY + "<p>{{@90}}</p>")
    for quote, element in (
        ("A heading", "bkmrk-h"),
        ("bold, code and a link.Next", "bkmrk-p"),
        ("Two here", "bkmrk-ul"),
        ("Nested", "bkmrk-ol"),
        ("Cell old", "bkmrk-t"),
        ("Quoted", "bkmrk-q"),
        ("Task", "bkmrk-tasks"),
        ("In a div", "bkmrk-d"),
        ("An  image", "bkmrk-void"),
    ):
        assert find_anchor(page, quote).element_id == element


@pytest.mark.parametrize(
    "part",
    [
        "Press <button>OK</button> to go on",
        'See <a href="javascript:void(0)">the help</a>',
        'See <a href="JavaScript:void(0)">the help</a>',
        'A <span data-x="vbscript:x">span</span>',
        "A <select><option>choice</option></select>",
        "A <template>hidden</template> part",
        "An <mark-up>unknown</mark-up> tag",
        "A <section>block</section> in a div",
        "Nested <a href='/a'>links <a href='/b'>here</a></a>",
        "A <font color=red>font</font> tag",
        "Odd\x0ccharacters",
        "Odd&#13;characters",
        # HTMLPurifier drops byte order marks when the page holds a control character
        "Odd\ufeffcharacters",
        "Odd&#xFEFF;characters",
    ],
)
def test_content_bookstack_shows_differently_is_not_anchored(part: str) -> None:
    page = scoped(f'<div id="bkmrk-d">{part} here.</div><p>{{{{@90}}}}</p>')
    with pytest.raises(AnchorError, match="shows differently from its stored source"):
        find_anchor(page, "here.")
    stored = page.by_id("bkmrk-d")
    assert stored is not None
    # A comment made on the stored text would show as outdated in the page view.
    ref = f"bkmrk-d:{hash_text(page.element_text(stored))}:"
    assert resolve(page, ref).status == "outdated"


@pytest.mark.parametrize(
    "table",
    [
        "<table id='bkmrk-t'><tbody><tr><td>Cell here.</td></tr></tbody><tfoot><tr><td>F</td>"
        "</tr></tfoot></table>",  # HTMLPurifier moves the footer up
        "<table id='bkmrk-t'><caption>A</caption><caption>B</caption><tr><td>Cell here.</td>"
        "</tr></table>",  # ... and drops a second caption
        "<table id='bkmrk-t'>Text<tr><td>Cell here.</td></tr></table>",
        "<table id='bkmrk-t'><tr><td>Cell here.</td></tr><tbody>\n</tbody></table>",
        "<ul id='bkmrk-t'><li>Cell here.</li><ol>\n</ol></ul>",
        # HTMLPurifier closes the row and table for the <q>: the cell after it moves out
        "<table><tr><td>A</td><q>B</q><td id='bkmrk-t'>Cell here.</td></tr></table>",
        # ... and deletes a table inside a caption, text and all
        "<table><caption><table><tbody><tr><td id='bkmrk-t'>Cell here.</td></tr></tbody>"
        "</table></caption><tbody><tr><td>x</td></tr></tbody></table>",
        "<table><caption><div><table><tbody><tr><td id='bkmrk-t'>Cell here.</td></tr>"
        "</tbody></table></div></caption><tbody><tr><td>x</td></tr></tbody></table>",
    ],
)
def test_tables_and_lists_bookstack_rearranges_are_not_anchored(table: str) -> None:
    page = scoped(table + "<p>{{@90}}</p>")
    with pytest.raises(AnchorError, match="shows differently from its stored source"):
        find_anchor(page, "Cell here.")


@pytest.mark.parametrize(
    "element_id",
    [
        "bkmrk-a\x85b",
        "bkmrk-a\x7fb",
        "bkmrk-a\x01b",
        "bkmrk-a\ufffeb",
    ],
)
def test_an_element_whose_id_bookstack_changes_is_not_anchored(element_id: str) -> None:
    # HTMLPurifier strips these characters from the id: the page view has no such element.
    # (BookStack's save turns a reference such as &#133; into the character itself.)
    page = scoped(f'<div><p id="{element_id}">Text here.</p></div><p>{{{{@90}}}}</p>')
    with pytest.raises(AnchorError, match="shows differently from its stored source"):
        find_anchor(page, "Text here")


def test_an_element_after_a_name_it_shares_is_not_anchored() -> None:
    # HTMLPurifier counts a link's name as an id and drops a later element's equal id.
    page = scoped('<p><a name="bkmrk-b">x</a></p><p id="bkmrk-b">Text here.</p><p>{{@90}}</p>')
    with pytest.raises(AnchorError, match="shows differently from its stored source"):
        find_anchor(page, "Text here")


# -- resolving refs --------------------------------------------------------------------


def test_resolve_returns_the_anchored_text() -> None:
    page = PageText.parse('<p id="bkmrk-e">Emoji 😀 test and café crème</p>', title="Page")
    assert resolve(page, "bkmrk-e:3008917372189702:9-22").quote == "test and café"
    whole = resolve(page, "bkmrk-e:3008917372189702:")
    assert (whole.status, whole.quote) == ("resolved", "Emoji 😀 test and café crème")


def test_resolve_round_trips_find_anchor() -> None:
    page = PageText.parse(
        '<p id="bkmrk-n">Keep: Retention&nbsp; period\n  of 6 months.</p>', title="Page"
    )
    anchor = find_anchor(page, "Retention period of 6")
    resolved = resolve(page, anchor.content_ref)
    assert (resolved.status, resolved.quote) == ("resolved", "Retention period of 6")


def test_resolve_reports_missing_and_outdated_anchors() -> None:
    page = PageText.parse('<p id="bkmrk-a">Hello world</p>')
    assert resolve(page, "bkmrk-gone:3494146707865688:0-5").status == "missing"
    outdated = resolve(page, "bkmrk-a:1:0-5")
    assert (outdated.status, outdated.quote) == ("outdated", None)


@pytest.mark.parametrize("spec", ["", "3-", "-5", "5-3", "0-99", "2-2", "x-y", "1-2-3"])
def test_resolve_without_a_usable_range_quotes_the_element(spec: str) -> None:
    page = PageText.parse('<p id="bkmrk-a">Hello   world</p>')
    ref = f"bkmrk-a:{hash_text('Hello   world')}:{spec}"
    assert resolve(page, ref).quote == "Hello world"


def test_resolve_cuts_long_quotes() -> None:
    text = "word " * 300
    page = PageText.parse(f'<p id="bkmrk-a">{text}</p>')
    quote = resolve(page, f"bkmrk-a:{hash_text(text)}:").quote
    assert quote is not None
    assert len(quote) == 500
    assert quote.endswith("…")


# -- speed -----------------------------------------------------------------------------


def lookahead_spans(text: str, quote: str) -> list[tuple[int, int]]:
    """The spans a whitespace-flexible regex finds, overlapping ones included: what
    `PageText.find_all` must find, in linear time."""
    words = [w for w in re.split(f"[{JS_WHITESPACE}]+", quote) if w]
    body = f"[{JS_WHITESPACE}]+".join(re.escape(w) for w in words)
    return [(m.start(1), m.end(1)) for m in re.finditer(f"(?=({body}))", text)]


@pytest.mark.parametrize("seed", range(30))
def test_find_all_finds_what_a_whitespace_flexible_regex_finds(seed: int) -> None:
    rng = random.Random(seed)  # noqa: S311 - test data, not secrets
    pieces = ["a", "b", "ab", " ", "  ", "\n", "\u00a0", "\t \n", "\u3000 "]
    text = "".join(rng.choice(pieces) for _ in range(300))
    page = PageText(text, (), 0)
    for _ in range(20):
        start = rng.randrange(len(text))
        quote = text[start : start + rng.randint(1, 12)]
        if rng.random() < 0.5:
            quote = re.sub(f"[{JS_WHITESPACE}]+", rng.choice([" ", "\n ", "  "]), quote)
        if re.sub(f"[{JS_WHITESPACE}]", "", quote):
            assert page.find_all(quote, 1000) == lookahead_spans(text, quote)


def test_a_long_near_miss_quote_is_found_in_linear_time() -> None:
    # The lookahead regex this replaced tried the whole quote at every offset: about 4 s here.
    page = PageText.parse('<p id="bkmrk-a">' + "0 " * 500_000 + "</p>")
    began = time.perf_counter()
    with pytest.raises(AnchorError, match="does not appear"):
        find_anchor(page, "0 " * 450 + "1")
    assert time.perf_counter() - began < 2


def test_resolving_many_anchors_hashes_each_element_once(monkeypatch: pytest.MonkeyPatch) -> None:
    text = "word " * 100_000
    page = PageText.parse(f'<p id="bkmrk-a">{text}</p>')
    refs = [f"bkmrk-a:{hash_text(text)}:{n}-{n + 4}" for n in range(0, 100, 5)]
    hashed: list[int] = []
    real = anchor_module.cyrb53
    monkeypatch.setattr(anchor_module, "cyrb53", lambda t: hashed.append(len(t)) or real(t))
    began = time.perf_counter()
    assert {resolve(page, ref).status for ref in refs} == {"resolved"}
    assert time.perf_counter() - began < 2  # 20 hashes of 0.5 MB took about 4 s
    assert len(hashed) == 1
