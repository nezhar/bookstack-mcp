import itertools
from collections.abc import Sequence

import pytest

from bookstack_mcp.editing import verify as verify_module
from bookstack_mcp.editing._markup import exact_markup, markup
from bookstack_mcp.editing.append import insert, prepare_content
from bookstack_mcp.editing.errors import AnchorNotFound
from bookstack_mcp.editing.replace import Edit, apply_edits
from bookstack_mcp.editing.source import SourceField
from bookstack_mcp.editing.verify import (
    _MARKER,
    Added,
    Checks,
    Removed,
    Verification,
    _around_embedded_images,
    _counted,
    _counts,
    _embedded_image_uris,
    _grown,
    _overlapping,
    checks_for_edits,
    checks_for_insert,
    contains,
    normalise,
    verify,
)

from .growth import assert_linear


def test_normalise() -> None:
    assert normalise("<p>a&amp;b&nbsp; <b>c</b></p>\n", "html") == "a&b c"
    assert normalise("  # T\n\n  x  ", "markdown") == "# T x"


def test_verification_after_bookstack_rewrites_html() -> None:
    before = "<h2>Old title</h2>\n<p>Body text</p>"
    edits = [Edit("<h2>Old title</h2>", "<h2>New title</h2>")]
    after = apply_edits(before, edits).text
    stored = '<h2 id="bkmrk-new-title">New title</h2>\n<p id="bkmrk-body-text">Body   text</p>'
    result = verify(stored, "html", checks_for_edits(before, after, edits, "html"))
    assert result.verified
    assert result.unverified_count == 0


def test_missing_fragment_is_counted_not_raised() -> None:
    checks = Checks(["<p>gone</p>"], [])
    result = verify("<p>other</p>", "html", checks)
    assert not result.verified
    assert result.unverified_count == 1


def test_chained_edit_only_requires_the_final_fragment() -> None:
    before = "one two"
    edits = [Edit("two", "deux"), Edit("deux", "zwei")]
    after = apply_edits(before, edits).text
    checks = checks_for_edits(before, after, edits, "markdown")
    assert checks.must_contain == ["zwei"]
    # Edit 0 was overwritten, so its old anchor's absence is the evidence, and the line the
    # chain changed may not be stored as it was.
    assert checks.must_not_contain == [Removed("two"), Removed("one two", lines=True)]
    assert verify(after, "markdown", checks).verified
    assert not verify(before, "markdown", checks).verified


def test_deletion_requires_old_string_gone() -> None:
    before = "keep drop keep"
    edits = [Edit(" drop", "")]
    after = apply_edits(before, edits).text
    checks = checks_for_edits(before, after, edits, "markdown")
    assert checks == Checks([], [Removed(" drop")], must_change=before)
    assert verify(after, "markdown", checks).verified
    assert verify(before, "markdown", checks).unverified_count == 1


def test_replacement_already_in_text_requires_old_string_gone() -> None:
    before = "fixed bug fixed"
    edits = [Edit("bug", "fixed")]
    after = apply_edits(before, edits).text
    checks = checks_for_edits(before, after, edits, "markdown")
    assert checks == Checks(["fixed"], [Removed("bug")], must_change=before)


def test_new_text_proves_edit_so_old_string_not_checked() -> None:
    before = "a old b"
    edits = [Edit("old", "new")]
    after = apply_edits(before, edits).text
    assert checks_for_edits(before, after, edits, "markdown") == Checks(
        ["new"], [], must_change=before
    )


def test_restored_anchor_is_not_required_gone() -> None:
    before = "x A y"
    edits = [Edit("A", "B"), Edit("B", "A")]
    after = apply_edits(before, edits).text
    # Edit 0's anchor was restored by edit 1, so the page may hold no more of it than
    # `after`; edit 1's "A" existed before, so "B" must be gone.
    assert checks_for_edits(before, after, edits, "markdown") == Checks(
        ["A"], [Removed("A", remaining=1), Removed("B")]
    )


def test_markup_only_fragment_is_checked_on_raw_text() -> None:
    assert contains("<p>a</p>\n<hr>\n<p>b</p>", "<hr>", "html")
    assert not contains("<p>a</p><p>b</p>", "<hr>", "html")
    assert contains("<p>a</p>  <hr>", "</p>\n<hr>", "html")
    # Markup-only replacement already present before: the old anchor must be gone.
    before = "<p>a</p><hr><p>b</p>"
    edits = [Edit("<p>b</p>", "<hr>")]
    after = apply_edits(before, edits).text
    assert checks_for_edits(before, after, edits, "html") == Checks(
        ["<hr>"], [Removed("<p>b</p>")], must_change=before
    )


def test_insert_checks_use_the_wrapped_plain_text() -> None:
    content = "x<y and z>w & co"
    written = insert("<p>a</p>", content, "html")
    stored = written.replace("<p>", '<p id="bkmrk-1">')
    assert verify(stored, "html", checks_for_insert(content, "html")).verified
    assert checks_for_insert("**b**", "markdown") == Checks(["**b**"], [])


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ('<a href="http://old">Link</a>', '<a href="http://new">Link</a>'),
        ("<b>word</b>", "<em>word</em>"),
        ("<p>word</p>", "<h2>word</h2>"),
    ],
)
def test_markup_only_html_edit_is_checked_on_markup(old: str, new: str) -> None:
    before = f"<p>See</p>\n{old}\n<p>word Link</p>"
    edits = [Edit(old, new)]
    after = apply_edits(before, edits).text
    checks = checks_for_edits(before, after, edits, "html")
    # The new markup itself must be stored, which proves the edit.
    assert checks.must_contain == [new]
    stored = after.replace("<p>", '<p id="bkmrk-1">')
    assert verify(stored, "html", checks).verified
    # A write that did not stick still holds the old markup.
    assert verify(before, "html", checks).unverified_count == 1


def test_removed_text_that_occurs_elsewhere_is_counted() -> None:
    before = "Tip  one\n\nTip one\n"
    edits = [Edit("Tip one\n", "")]
    after = apply_edits(before, edits).text
    checks = checks_for_edits(before, after, edits, "markdown")
    assert checks.must_not_contain == [Removed("Tip one\n", 1)]
    assert verify(after, "markdown", checks).verified
    assert not verify(before, "markdown", checks).verified


def test_deleted_html_whose_words_occur_elsewhere_is_counted() -> None:
    before = "<p>We use Docker.</p><ul><li>Docker</li><li>uv</li></ul>"
    edits = [Edit("<li>Docker</li>", "")]
    after = apply_edits(before, edits).text
    checks = checks_for_edits(before, after, edits, "html")
    assert checks.must_not_contain == [Removed("<li>Docker</li>", 1)]
    assert verify(after.replace("<p>", '<p id="bkmrk-x">'), "html", checks).verified
    assert not verify(before, "html", checks).verified


def test_whitespace_only_deletion_is_counted_exactly() -> None:
    before = "a\n\n\nb"
    edits = [Edit("\n\n\n", "\n\n")]
    after = apply_edits(before, edits).text
    checks = checks_for_edits(before, after, edits, "markdown")
    assert checks.must_not_contain == [Removed("\n\n\n", 0, raw=True)]
    assert verify(after, "markdown", checks).verified
    assert not verify(before, "markdown", checks).verified


def test_unchanged_count_without_proof_adds_no_check() -> None:
    # "A" -> "B" -> "A": the page ends as it started, so nothing distinguishes the write.
    before = "x A y"
    edits = [Edit("A", "B"), Edit("B", "A")]
    checks = checks_for_edits(before, apply_edits(before, edits).text, edits, "markdown")
    assert Removed("A") not in checks.must_not_contain


def test_attribute_only_html_edit_verifies_on_markup() -> None:
    before = '<p><a href="old">Link</a></p>'
    edits = [Edit('href="old"', 'href="new"')]
    after = apply_edits(before, edits).text
    checks = checks_for_edits(before, after, edits, "html")
    stored = after.replace("<p>", '<p id="bkmrk-link">')
    assert verify(stored, "html", checks).verified
    assert not verify(before, "html", checks).verified


def test_added_formatting_needs_the_markup_stored() -> None:
    before = "<p>ab</p>"
    edits = [Edit("a", "<b>a</b>")]
    after = apply_edits(before, edits).text
    checks = checks_for_edits(before, after, edits, "html")
    assert verify('<p id="bkmrk-ab"><b>a</b>b</p>', "html", checks).verified
    # Same visible text, but the formatting was not stored.
    assert not verify(before, "html", checks).verified


def test_markup_compare_undoes_bookstack_rewrites() -> None:
    sent = "<p>caf&eacute; <br/> <a href='x'>l</a></p><hr/>"
    stored = '<p id="bkmrk-caf">café <br> <a href="x">l</a></p><hr id="bkmrk-">'
    assert contains(stored, sent, "html")


def test_insert_of_text_already_on_the_page_needs_a_new_copy() -> None:
    before = "Status\n\n- Deployed\n"
    checks = checks_for_insert("- Deployed", "markdown", before=before)
    assert not verify(before, "markdown", checks).verified
    assert verify(insert(before, "- Deployed", "markdown"), "markdown", checks).verified


def test_insert_of_html_text_already_on_the_page_needs_a_new_copy() -> None:
    before = '<p id="bkmrk-done">Done</p>'
    checks = checks_for_insert("Done", "html", before=before)
    assert not verify(before, "html", checks).verified
    stored = insert(before, "Done", "html").replace("<p>", '<p id="bkmrk-done-1">')
    assert verify(stored, "html", checks).verified


@pytest.mark.parametrize(
    ("old", "new"), [("- a\n- b", "- a\n  - b"), ("Intro text\n| a", "Intro text\n\n| a")]
)
def test_whitespace_only_markdown_edit_is_checked_exactly(old: str, new: str) -> None:
    edits = [Edit(old, new)]
    after = apply_edits(old, edits).text
    checks = checks_for_edits(old, after, edits, "markdown")
    assert not verify(old, "markdown", checks).verified
    assert verify(after, "markdown", checks).verified


@pytest.mark.parametrize(
    ("page", "old", "new"),
    [
        ("- a\n- b\n- c\n", "- b", "  - b"),
        ("def f():\nreturn 1\n", "return 1", "    return 1"),
        ("text\n| a | b |\n", "\n| a | b |", "\n\n| a | b |"),
        ("Line one\nLine two\n", "Line one", "Line one  "),
        ("- [ ] Deploy\n- [ ] Deploy to staging\n", "- [ ] Deploy\n", "- [ ] Deploy to staging\n"),
    ],
)
def test_ignored_markdown_write_is_unverified_when_old_is_inside_new(
    page: str, old: str, new: str
) -> None:
    edits = [Edit(old, new)]
    after = apply_edits(page, edits).text
    checks = checks_for_edits(page, after, edits, "markdown")
    assert verify(page, "markdown", checks) == Verification(False, 1)
    assert verify(after, "markdown", checks).verified


def test_deleted_html_attribute_is_counted_on_the_markup() -> None:
    page = '<p class="warning">Notice</p>'
    edits = [Edit(' class="warning"', "")]
    after = apply_edits(page, edits).text
    checks = checks_for_edits(page, after, edits, "html")
    assert verify(page, "html", checks) == Verification(False, 1)
    assert verify('<p id="bkmrk-notice">Notice</p>', "html", checks).verified
    # Changed elsewhere, but the attribute is still there.
    assert not verify('<p class="warning">Notice!</p>', "html", checks).verified


def test_edit_undone_by_bookstack_rewrites_needs_no_change() -> None:
    page = '<p id="bkmrk-a">A</p>'
    edits = [Edit(' id="bkmrk-a"', "")]
    after = apply_edits(page, edits).text
    checks = checks_for_edits(page, after, edits, "html")
    assert checks.must_change is None
    assert verify(page, "html", checks).verified


def test_full_replacement_must_equal_the_stored_text() -> None:
    checks = Checks([], [], must_equal="Keep this.")
    assert verify("Keep this.\n", "markdown", checks).verified
    # The old text is still there: the replacement did not land.
    assert not verify("Keep this. Delete this.", "markdown", checks).verified


@pytest.mark.parametrize(
    ("sent", "kept"),
    [
        ("- a\n  - b", "- a\n- b"),
        ("x\n\n| a |", "x\n| a |"),
        ("Line one  \nnext", "Line one\nnext"),
    ],
)
def test_full_markdown_replacement_keeps_meaningful_whitespace(sent: str, kept: str) -> None:
    checks = Checks([], [], must_equal=sent)
    assert verify(sent + "\n", "markdown", checks).verified  # only the ends are trimmed
    assert not verify(kept, "markdown", checks).verified


def test_full_html_replacement_detects_unchanged_attributes() -> None:
    checks = Checks([], [], must_equal='<p><a href="new">Link</a></p><br/>')
    stored = '<p id="bkmrk-link"><a href="new">Link</a></p><br id="bkmrk-">'
    assert verify(stored, "html", checks).verified
    assert not verify(stored.replace('"new"', '"old"'), "html", checks).verified


@pytest.mark.parametrize(
    ("stored", "fragment"),
    [
        ("<p>&lt;b&gt;a&lt;/b&gt;</p>", "<b>a</b>"),
        ("<p>&#60;b&#62;a&#x3C;/b&#x3e;</p>", "<b>a</b>"),
        ("<p><b>a</b></p>", "&lt;b&gt;a&lt;/b&gt;"),
        ("<pre>&lt;hr&gt;</pre>", "<pre><hr></pre>"),
    ],
)
def test_escaped_tag_text_and_real_markup_are_kept_apart(stored: str, fragment: str) -> None:
    assert not contains(stored, fragment, "html")


@pytest.mark.parametrize(
    ("stored", "fragment"),
    [
        ('<p id="bkmrk-x">x &gt; 5 &amp; y &lt; 3</p>', "<p>x > 5 & y < 3</p>"),
        ('<p id="bkmrk-x">x &gt; 5</p>', "<p>x &#62; 5</p>"),
        ('<p class="a" id="bkmrk-hi">Hi &amp; bye</p>', 'class="a">Hi & bye'),
        ('<p title="a&gt;b" id="bkmrk-t">t</p>', '<p title="a>b">t'),
        ('<p id="bkmrk-x">&lt;b&gt;a&lt;/b&gt;</p>', "<p>&lt;b&gt;a&lt;/b&gt;</p>"),
    ],
)
def test_markup_fragments_match_bookstacks_escaping(stored: str, fragment: str) -> None:
    assert contains(stored, fragment, "html")


def test_edit_replacing_escaped_text_with_markup_is_checked_on_the_markup() -> None:
    before = "<p>&lt;b&gt;a&lt;/b&gt;</p>"
    edits = [Edit("&lt;b&gt;a&lt;/b&gt;", "<b>a</b>")]
    after = apply_edits(before, edits).text
    checks = checks_for_edits(before, after, edits, "html")
    assert not verify(before, "html", checks).verified
    assert verify('<p id="bkmrk-a"><b>a</b></p>', "html", checks).verified


@pytest.mark.parametrize(
    ("before", "old", "new"),
    [
        ('<pre id="bkmrk-x">def f():\n  return 1</pre>', "\n  return", "\n    return"),
        ('<p id="bkmrk-10">10&nbsp;EUR</p>', "10&nbsp;EUR", "10 EUR"),
        ('<p id="bkmrk-a">a b</p>', "a b", "a&nbsp;b"),
        ('<p id="bkmrk-a">a&lt;b&gt;</p>', "a&lt;b&gt;", "a<b></b>"),
    ],
)
def test_whitespace_or_entity_edit_on_an_unchanged_page_is_unverified(
    before: str, old: str, new: str
) -> None:
    edits = [Edit(old, new)]
    after = apply_edits(before, edits).text
    checks = checks_for_edits(before, after, edits, "html")
    assert checks.must_change == before
    assert not verify(before, "html", checks).verified
    assert verify(after, "html", checks).verified


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("<br/>", "<br>"),
        ("class='x'", 'class="x"'),
        ("caf&eacute;", "café"),
        ('checked="checked"', "checked"),
        ('href="a%20b"', 'href="a b"'),
        ("</P>", "</p>"),
    ],
)
def test_edit_that_bookstack_rewrites_back_needs_no_change(old: str, new: str) -> None:
    before = (
        '<p id="bkmrk-a">caf&eacute;<br/><input type="checkbox" checked="checked"></p>'
        '<P class=\'x\' id="bkmrk-l"><a href="a%20b">l</a></P>'
    )
    edits = [Edit(old, new)]
    after = apply_edits(before, edits).text
    assert checks_for_edits(before, after, edits, "html").must_change is None


@pytest.mark.parametrize(
    ("sent", "stored"),
    [
        ("<pre>a\n    b</pre>", '<pre id="bkmrk-a-b">a\n b</pre>'),
        ("<p>&lt;b&gt;x&lt;/b&gt;</p>", '<p id="bkmrk-x"><b>x</b></p>'),
        ("<p><b>x</b></p>", '<p id="bkmrk-x">&lt;b&gt;x&lt;/b&gt;</p>'),
        ("<p>10&nbsp;EUR</p>", '<p id="bkmrk-10">10 EUR</p>'),
        ("<p>a</p><p>b</p>", '<p id="bkmrk-a">a</p><p id="bkmrk-b">b</p><p id="bkmrk-c">c</p>'),
    ],
)
def test_full_html_replacement_keeps_whitespace_in_pre_and_escapes_apart(
    sent: str, stored: str
) -> None:
    assert not verify(stored, "html", Checks([], [], must_equal=sent)).verified


@pytest.mark.parametrize(
    ("sent", "stored"),
    [
        (
            '<h2 id="intro">Intro</h2>\n<p><a href="#intro">Back to the intro</a></p>',
            '<h2 id="bkmrk-intro">Intro</h2>\n'
            '<p id="bkmrk-back-to-the-intro"><a href="#bkmrk-intro">Back to the intro</a></p>',
        ),
        (
            '<p>See <a href="#bkmrk-x">x</a></p><p id="bkmrk-x">x</p>',
            '<p id="bkmrk-see-x">See <a href="#bkmrk-x">x</a></p><p id="bkmrk-x">x</p>',
        ),
        (
            '<p><img src="data:image/png;base64,iVBORw0KGgo=" alt="dot"></p>',
            '<p id="bkmrk-"><img src="http://bs.test/uploads/images/gallery/2026-12/'
            'embedded-image-abcdefgh.png" alt="dot"></p>',
        ),
        (
            "<p>caf&eacute; <br/> <a href='x y'>l</a> <input type=checkbox checked></p>\r\n",
            '<p id="bkmrk-caf%C3%A9-l">café <br> <a href="x%20y">l</a> '
            '<input type="checkbox" checked="checked"></p>',
        ),
        ("<p>a\r\nb</p>", '<p id="bkmrk-a-b">a\nb</p>'),
    ],
)
def test_full_html_replacement_allows_for_bookstacks_rewrites(sent: str, stored: str) -> None:
    assert verify(stored, "html", Checks([], [], must_equal=sent)).verified


def test_full_html_replacement_detects_a_link_to_another_element() -> None:
    sent = '<h2 id="a">A</h2><h2 id="b">B</h2><p><a href="#a">to A</a></p>'
    stored = (
        '<h2 id="bkmrk-a">A</h2><h2 id="bkmrk-b">B</h2>'
        '<p id="bkmrk-to-a"><a href="#bkmrk-b">to A</a></p>'
    )
    assert not verify(stored, "html", Checks([], [], must_equal=sent)).verified


UPLOAD = "http://bs.test/uploads/images/gallery/2026-12/embedded-image-abcdefgh.png"
DOT = "data:image/png;base64,iVBORw0KGgo="


@pytest.mark.parametrize(
    ("sent", "stored", "verified"),
    [
        (
            "Logo: ![dot](data:image/png;base64,iVBORw0KGgo=) done",
            f"Logo: ![dot]({UPLOAD}) done",
            True,
        ),
        (
            "![dot](data:image/png;base64,iVBORw0KGgo=)",
            "![dot](/uploads/images/gallery/a.png)",
            True,
        ),
        ("![dot](data:image/png;base64,iVBORw0KGgo=) a", f"![dot]({UPLOAD}) b", False),
        ("![a](data:image/png;base64,AA==) ![b](x.png)", f"![a]({UPLOAD}) ![b](y.png)", False),
        ("![a](data:image/png;base64,AA==", f"![a]({UPLOAD}", True),
        ("![a](data:image/png;base64,AA==", f"![a]({UPLOAD} more", False),
        ("![a](data:image/gif;base64,AA==)", f"![b]({UPLOAD})", False),
        # BookStack replaces every copy of the data URI, also outside the image.
        (
            "![a](data:image/png;base64,AA==) data:image/png;base64,AA==",
            f"![a]({UPLOAD}) {UPLOAD}",
            True,
        ),
        ('\n![a](data:image/png;base64,AA== "t")\n', f'![a]({UPLOAD} "t")', True),
        # Only an uploaded image's URL stands in for the data URI.
        ("![a](data:image/png;base64,AA==)", "![a](https://elsewhere.example/a.png)", False),
        ("![a](data:image/png;base64,AA==)", "![a](not-an-upload)", False),
        (
            "![a](data:image/png;base64,AA==)",
            "![a](https://evil.example/x.png?/uploads/images/)",
            False,
        ),
        (
            "![a](data:image/png;base64,AA==)",
            "![a](https://cdn.example/s3/uploads/images/a.png)",
            True,
        ),
        # Not a URL that can be split: the host's bracket does not close.
        ("![a](data:image/png;base64,AA==)", "![a](http://[::1/uploads/images/a.png)", False),
    ],
)
def test_full_markdown_replacement_allows_for_extracted_images(
    sent: str, stored: str, verified: bool
) -> None:
    assert verify(stored, "markdown", Checks([], [], must_equal=sent)).verified is verified


@pytest.mark.parametrize(
    "markdown",
    [
        "![a](data:image/png;base64,AA) ![b](data:image/png;base64,BB) data:image/png;base64,BB",
        "![a](data:image/png;base64,AA==) ![b](data:image/png;base64,AA==)",
        # The first URI starts the second's run: it is replaced there, and the second is not.
        "![a](data:image/png;base64,AB) ![b](data:image/png;base64,ABCD)",
        "![b](data:image/png;base64,ABCD) ![a](data:image/png;base64,AB) x",
        "data:image/png;base64,AB ![a](data:image/png;base64,AB)\ndata:image/png;base64,ABC",
        '![a](data:image/a b;base64,AA) data:image/a b;base64,AA"',
        # A run holding another URI start.
        "![a](data:image/png;base64,AAdata:image/png;base64,BB) ![b](data:image/png;base64,BB)",
    ],
)
def test_embedded_images_are_found_where_replacing_each_uri_in_turn_finds_them(
    markdown: str,
) -> None:
    expected = markdown
    for uri in _embedded_image_uris(markdown):
        expected = expected.replace(uri, _MARKER)
    assert _around_embedded_images(markdown) == expected.split(_MARKER)


def test_markdown_with_many_embedded_images_is_checked_in_linear_time() -> None:
    def page(count: int) -> tuple[str, str]:
        uris = [f"data:image/png;base64,{n:08d}{'A' * 400}" for n in range(count)]
        stored = "\n".join(f"![{n}]({UPLOAD})" for n in range(count))
        return stored, "\n".join(f"![{n}]({uri})" for n, uri in enumerate(uris))

    def verified(stored_and_sent: tuple[str, str]) -> bool:
        stored, sent = stored_and_sent
        return verify(stored, "markdown", Checks([], [], must_equal=sent)).verified

    assert verified(page(100))
    assert_linear(page, verified, size=10, max_size=100_000, base_seconds=0.02)


def test_html_edit_that_bookstack_turns_back_into_the_page_needs_no_change() -> None:
    # Without its id the paragraph gets the same one again, and the link, which names no
    # replaced id, stays: storing the edited page gives the page as it was.
    before = '<p id="bkmrk-a">a</p><p id="bkmrk-two-top">two <a href="#bkmrk-two-top">top</a></p>'
    edits = [Edit('<p id="bkmrk-two-top">two', "<p>two")]
    after = apply_edits(before, edits).text
    checks = checks_for_edits(before, after, edits, "html")
    assert checks.must_change is None
    assert verify(before, "html", checks).verified


def test_chained_markdown_indentation_change_is_checked_exactly() -> None:
    before = "- a\n- b\n\nfoo\n"
    edits = [Edit("- b", "  - b"), Edit("foo", "bar")]
    after = apply_edits(before, edits).text
    checks = checks_for_edits(before, after, edits, "markdown")
    assert verify(after.strip(), "markdown", checks).verified
    # Only the second edit was stored.
    assert not verify("- a\n- b\n\nbar", "markdown", checks).verified


@pytest.mark.parametrize(
    ("before", "edit"),
    [
        ('<pre id="bkmrk-b">def f():\n  return 1</pre>', Edit("\n  return", "\n    return")),
        ('<p id="bkmrk-b">10 EUR</p>', Edit("10 EUR", "10&nbsp;EUR")),
        ('<p id="bkmrk-b">10 EUR</p>', Edit("10 EUR", "10\u00a0EUR")),
        ('<p id="bkmrk-b">10&nbsp;EUR</p>', Edit("10&nbsp;EUR", "10 EUR")),
        ('<p id="bkmrk-b">a  b</p>', Edit("a  b", "a b")),
        ('<h2 id="bkmrk-b">B</h2>', Edit('<h2 id="bkmrk-b">', '<h2 id="bkmrk-c">')),
    ],
)
def test_chained_html_edit_that_shows_only_in_whitespace_or_ids_is_checked_on_its_own(
    before: str, edit: Edit
) -> None:
    before = '<p id="bkmrk-a">Intro</p>' + before
    edits = [Edit("Intro", "Overview"), edit]
    after = apply_edits(before, edits).text
    checks = checks_for_edits(before, after, edits, "html")
    # BookStack writes a no-break space as `&nbsp;`.
    assert verify(after.replace("\u00a0", "&nbsp;"), "html", checks).verified
    # Only the first edit was stored, or none.
    assert not verify(before.replace("Intro", "Overview"), "html", checks).verified
    assert not verify(before, "html", checks).verified


@pytest.mark.parametrize(
    "edit",
    [
        Edit('<h2 id="bkmrk-b">', '<h2 id="bkmrk-c">'),
        Edit('<h2 id="bkmrk-b">B', '<h2 id="bkmrk-c">B'),
    ],
)
def test_html_edit_setting_an_id_already_on_the_page_is_checked_where_bookstack_keeps_it(
    edit: Edit,
) -> None:
    before = '<h2 id="bkmrk-b">B</h2><h2 id="bkmrk-c">C</h2>'
    after = apply_edits(before, [edit]).text
    checks = checks_for_edits(before, after, [edit], "html")
    # BookStack keeps the first of two equal ids and gives the other a new one.
    assert verify('<h2 id="bkmrk-c">B</h2><h2 id="bkmrk-c-1">C</h2>', "html", checks).verified
    assert not verify(before, "html", checks).verified


_ANCHORS = (
    '<h2 id="bkmrk-setup">Setup</h2><h2 id="bkmrk-install">Install</h2>'
    '<p id="bkmrk-see"><a href="#bkmrk-install">see</a></p>'
)


@pytest.mark.parametrize(
    ("before", "sent", "landed"),
    [
        # The headings swap ids: the link goes to Setup now.
        (
            _ANCHORS,
            '<h2 id="bkmrk-install">Setup</h2><h2 id="bkmrk-setup">Install</h2>'
            '<p id="bkmrk-see"><a href="#bkmrk-install">see</a></p>',
            '<h2 id="bkmrk-install">Setup</h2><h2 id="bkmrk-setup">Install</h2>'
            '<p id="bkmrk-see"><a href="#bkmrk-install">see</a></p>',
        ),
        # Without its own id, the heading gets one made from its text.
        (
            '<h2 id="bkmrk-start">Install</h2>',
            "<h2>Install</h2>",
            '<h2 id="bkmrk-install">Install</h2>',
        ),
    ],
)
def test_lost_full_html_replacement_that_changes_only_ids_is_unverified(
    before: str, sent: str, landed: str
) -> None:
    checks = Checks([], [], must_equal=sent)
    assert verify(landed, "html", checks).verified
    assert not verify(before, "html", checks).verified


@pytest.mark.parametrize(
    ("before", "edit", "landed"),
    [
        # Setup takes the id the link goes to; BookStack numbers Install's, taken now.
        (
            _ANCHORS,
            Edit('<h2 id="bkmrk-setup">', '<h2 id="bkmrk-install">'),
            '<h2 id="bkmrk-install">Setup</h2><h2 id="bkmrk-install-1">Install</h2>'
            '<p id="bkmrk-see"><a href="#bkmrk-install">see</a></p>',
        ),
        (
            '<h2 id="bkmrk-start">Install</h2>',
            Edit('<h2 id="bkmrk-start">', "<h2>"),
            '<h2 id="bkmrk-install">Install</h2>',
        ),
    ],
)
def test_lost_html_edit_that_changes_only_ids_is_unverified(
    before: str, edit: Edit, landed: str
) -> None:
    after = apply_edits(before, [edit]).text
    checks = checks_for_edits(before, after, [edit], "html")
    assert checks.must_change == before
    assert verify(landed, "html", checks).verified
    assert not verify(before, "html", checks).verified


@pytest.mark.parametrize(
    ("edits", "left"),
    [
        ([Edit('<h2 id="bkmrk-start">', "<h2>")], "bkmrk-start"),
        ([Edit(' id="bkmrk-start"', "")], "bkmrk-start"),
        # An id one edit sets and a later one takes away again.
        (
            [
                Edit('<h2 id="bkmrk-start">', '<h2 id="bkmrk-setup">'),
                Edit('<h2 id="bkmrk-setup">', "<h2>"),
            ],
            "bkmrk-setup",
        ),
    ],
)
def test_chained_html_edit_that_takes_an_id_away_is_checked_on_its_own(
    edits: list[Edit], left: str
) -> None:
    before = '<p id="bkmrk-intro">Intro</p><h2 id="bkmrk-start">Install</h2>'
    edits = [Edit("Intro", "Overview"), *edits]
    after = apply_edits(before, edits).text
    checks = checks_for_edits(before, after, edits, "html")
    # Without its id the heading gets one made from its text.
    landed = '<p id="bkmrk-intro">Overview</p><h2 id="bkmrk-install">Install</h2>'
    assert verify(landed, "html", checks).verified
    # The last edit was not stored: the id it takes away is still there.
    assert not verify(landed.replace("bkmrk-install", left), "html", checks).verified


@pytest.mark.parametrize(
    ("new", "shown"), [("alpha", "alpha"), ("caf&eacute; &mdash; alpha", "café — alpha")]
)
def test_chained_html_text_edit_is_not_found_in_an_attribute(new: str, shown: str) -> None:
    before = '<p id="bkmrk-see"><a href="#bkmrk-x">see</a></p><p id="bkmrk-b">beta</p>'
    edits = [Edit('href="#bkmrk-x"', 'href="#alpha"'), Edit("beta", new)]
    after = apply_edits(before, edits).text
    checks = checks_for_edits(before, after, edits, "html")
    link = '<p id="bkmrk-see"><a href="#alpha">see</a></p>'
    # BookStack stores character references as the characters they stand for.
    assert verify(f'{link}<p id="bkmrk-b">{shown}</p>', "html", checks).verified
    # Only the link was stored: "alpha" is in its href, not in the text.
    assert not verify(f'{link}<p id="bkmrk-b">beta</p>', "html", checks).verified


@pytest.mark.parametrize(
    ("edit", "stored"),
    [
        # BookStack writes a ">" in an attribute as "&gt;", and a comment as it is.
        (Edit('title="t"', 'title="a > Alpha"'), 'title="a &gt; Alpha"'),
        (Edit('alt="t"', 'alt="x > Alpha"'), 'alt="x &gt; Alpha"'),
        (Edit("Two", "Two<!-- a > Alpha -->"), "Two<!-- a > Alpha -->"),
    ],
)
def test_chained_html_text_edit_is_not_found_in_markup_that_holds_a_gt(
    edit: Edit, stored: str
) -> None:
    before = (
        '<p id="bkmrk-one">One</p>'
        '<p id="bkmrk-two">Two <a href="#x" title="t">link</a> <img src="/i.png" alt="t"></p>'
    )
    edits = [Edit("One", "Alpha"), edit]
    after = apply_edits(before, edits).text
    checks = checks_for_edits(before, after, edits, "html")
    assert verify(after.replace(edit.new_string, stored), "html", checks).verified
    # Only the second edit was stored: its "Alpha" is not in the page's text.
    assert not verify(apply_edits(before, edits[1:]).text, "html", checks).verified


@pytest.mark.parametrize(("opens", "closes"), [("<!--", "-->"), ("<?x", "?>")])
def test_chained_html_edit_that_leaves_markup_open_is_counted_on_the_markup(
    opens: str, closes: str
) -> None:
    before = '<p id="bkmrk-keep-this.-drop-this">Keep this. Drop this.</p>'
    edits = [Edit("Keep this.", f"Keep this.{opens}"), Edit("Drop this.", f"Drop this.{closes}")]
    after = apply_edits(before, edits).text
    checks = checks_for_edits(before, after, edits, "html")
    assert verify(after, "html", checks).verified
    # Only the second edit was stored: "Keep this." shows, but the markup it opens is gone.
    assert not verify(apply_edits(before, edits[1:]).text, "html", checks).verified


def test_chained_html_edit_that_writes_a_processing_instruction_is_counted_on_the_markup() -> None:
    before = '<p id="bkmrk-keep-this.-drop-this">Keep this. Drop this.</p>'
    edits = [Edit("Keep this.", "Keep this.<?x>"), Edit("Drop this.", "Drop this. More.")]
    after = apply_edits(before, edits).text
    checks = checks_for_edits(before, after, edits, "html")
    assert verify(after, "html", checks).verified
    # Only the second edit was stored: the text is there, the instruction is not.
    assert not verify(apply_edits(before, edits[1:]).text, "html", checks).verified


@pytest.mark.parametrize(
    ("new", "stored"),
    [
        # libxml2 keeps a named reference it does not know as text, and reads HTML 4's.
        ("A &AMP; b", "A &amp;AMP; b"),
        ('<a href="#x" title="&check;">A</a> b', '<a href="#x" title="&amp;check;">A</a> b'),
        ("&lang;A&rang; b", "\u2329A\u232a b"),
    ],
)
def test_html_edit_that_writes_a_reference_is_read_as_bookstack_stores_it(
    new: str, stored: str
) -> None:
    before = '<p id="bkmrk-hello-world">Hello world</p><p id="bkmrk-other">Other</p>'
    edits = [Edit("Hello world", new)]
    checks = checks_for_edits(before, apply_edits(before, edits).text, edits, "html")
    stored_page = f'<p id="bkmrk-hello-world">{stored}</p><p id="bkmrk-other">Other</p>'
    assert verify(stored_page, "html", checks).verified
    assert not verify(before, "html", checks).verified


def test_chained_html_edit_of_an_attribute_an_earlier_edit_wrote_is_counted_on_the_markup() -> None:
    before = '<p id="bkmrk-a"><a href="#one">a</a></p><p id="bkmrk-b"><a href="#three">b</a></p>'
    edits = [Edit('href="#one"', 'href="#two"'), Edit('href="#two"', 'href="#three"')]
    after = apply_edits(before, edits).text
    checks = checks_for_edits(before, after, edits, "html")
    assert verify(after, "html", checks).verified
    # Only the first edit was stored.
    assert not verify(apply_edits(before, edits[:1]).text, "html", checks).verified


@pytest.mark.parametrize(
    ("link", "edits"),
    [
        ('<a href="/x" title="Red fox">Link</a>', []),
        ('<a href="/x" title="t">Link</a>', [Edit('title="t"', 'title="Red fox"')]),
        ("Link", [Edit("Link", "Link<!-- Red fox -->")]),
    ],
)
def test_chained_html_edit_of_text_an_earlier_edit_wrote_is_counted_in_the_text_too(
    link: str, edits: list[Edit]
) -> None:
    before = f'<p id="bkmrk-draft-two">Draft Two</p><p id="bkmrk-link">{link}</p>'
    edits = [Edit("Draft", "Red fox"), Edit("Red fox ", ""), *edits]
    after = apply_edits(before, edits).text
    checks = checks_for_edits(before, after, edits, "html")
    assert verify(after, "html", checks).verified
    # The second edit was not stored: a copy in an attribute or a comment is no excuse.
    lost = apply_edits(before, [edits[0], *edits[2:]]).text
    assert not verify(lost, "html", checks).verified


def _lost_edits_verified(before: str, edits: list[Edit], field: SourceField) -> list[list[int]]:
    """The edits stored, for each way of losing some of ``edits`` that leaves the page
    otherwise than ``edits`` do, when the page still verifies."""
    after = apply_edits(before, edits).text
    checks = checks_for_edits(before, after, edits, field)
    assert verify(after.strip(), field, checks).verified
    found = []
    for lost in range(1, 2 ** len(edits) - 1):
        kept = [i for i in range(len(edits)) if not lost >> i & 1]
        try:
            stored = apply_edits(before, [edits[i] for i in kept]).text if kept else before
        except AnchorNotFound:  # an edit of text a lost edit wrote
            continue
        if stored != after and verify(stored, field, checks).verified:
            found.append(kept)
    return found


@pytest.mark.parametrize("field", ["markdown", "html"])
@pytest.mark.parametrize(
    ("text", "edits"),
    [
        # The second edit writes again, in part, what the first wrote.
        ("x y  a and b  z", [Edit("a and b", "QxR"), Edit("R", "QxR")]),
        # Both edits write the same text.
        ("ALPHA BETA", [Edit("ALPHA", "Foo"), Edit("BETA", "Foo")]),
        # The first edit writes the second one's text too.
        ("ALPHA BETA\n\nGAMMA", [Edit("ALPHA", "Foo bar"), Edit("GAMMA", "Foo")]),
        # A later edit writes again the text the first one deleted.
        ("A B x", [Edit(" B", ""), Edit("A", "A B"), Edit("x", "y")]),
    ],
)
def test_chained_edit_lost_behind_another_edit_is_unverified(
    field: SourceField, text: str, edits: list[Edit]
) -> None:
    before = "".join(f'<p id="bkmrk-{i}">{p}</p>' for i, p in enumerate(text.split("\n\n")))
    assert _lost_edits_verified(before if field == "html" else text, edits, field) == []


@pytest.mark.parametrize("field", ["markdown", "html"])
@pytest.mark.parametrize("at_once", [False, True])
def test_chained_edits_that_meet_are_checked_after_many_other_changes(
    field: SourceField, at_once: bool
) -> None:
    lines = [f"Item {n} text" for n in range(120)]
    if field == "html":
        many = "".join(f'<p id="bkmrk-{n}">{line}</p>' for n, line in enumerate(lines))
        before = many + '<p id="bkmrk-x">x y a and b z</p>'
    else:
        many = "\n\n".join(lines)
        before = many + "\n\nx y a and b z"
    # Each paragraph changes, in one edit or in many, before the edits that meet.
    rewrite = (
        Edit(many, many.replace("text", "words"))
        if at_once
        else Edit("text", "words", replace_all=True)
    )
    edits = [rewrite, Edit("a and b", "QxR"), Edit("R", "QxR")]
    assert _lost_edits_verified(before, edits, field) == []


def _long_page(field: SourceField, last: str, count: int = 120) -> str:
    lines = [f"Item {n} text" for n in range(count)] + [last]
    if field == "html":
        return "".join(f'<p id="bkmrk-{n}">{line}</p>' for n, line in enumerate(lines))
    return "\n\n".join(lines)


@pytest.mark.parametrize("field", ["markdown", "html"])
@pytest.mark.parametrize(
    ("last", "edits"),
    [
        # Two edits that do not meet, after a change to every paragraph.
        (
            "|~~~|~~~|",
            [
                Edit("text", "words", replace_all=True),
                Edit("~", "~~", replace_all=True),
                Edit("|", "  ", replace_all=True),
            ],
        ),
        # More places where edits meet than were ever counted, then a pair that meets.
        (
            "x y a and b z",
            [
                Edit("text", "wordsZ", replace_all=True),
                Edit("Z", "Y", replace_all=True),
                Edit("a and b", "QxR"),
                Edit("R", "QxR"),
            ],
        ),
    ],
)
def test_chained_edits_far_down_a_long_page_are_checked(
    field: SourceField, last: str, edits: list[Edit]
) -> None:
    assert _lost_edits_verified(_long_page(field, last), edits, field) == []


@pytest.mark.parametrize("field", ["markdown", "html"])
def test_chained_edits_far_down_a_long_page_are_checked_in_linear_time(field: SourceField) -> None:
    edits = [
        Edit("text", "words", replace_all=True),
        Edit("~", "~~", replace_all=True),
        Edit("|", "  ", replace_all=True),
    ]

    def page(count: int) -> tuple[str, str]:
        before = _long_page(field, "|~~~|~~~|", count)
        return before, apply_edits(before, edits).text

    def verified(before_and_after: tuple[str, str]) -> bool:
        before, after = before_and_after
        checks = checks_for_edits(before, after, edits, field)
        lost = apply_edits(before, [edits[0], edits[2]]).text
        return verify(after, field, checks).verified and not verify(lost, field, checks).verified

    assert verified(page(150))
    assert_linear(page, verified, size=150, max_size=100_000, base_seconds=0.02)


def test_chained_html_edit_that_cuts_through_tags_is_checked_on_the_text_it_took() -> None:
    before = '<p id="bkmrk-x">x</p><h3 id="bkmrk-intro">Intro <a href="#a" title="t">QQ</a></h3>'
    # The second edit's new text is on the page already, and its old text holds markup.
    edits = [Edit('title="t"', 'title="x"'), Edit(">QQ<", "x")]
    after = apply_edits(before, edits).text
    checks = checks_for_edits(before, after, edits, "html")
    stored = '<p id="bkmrk-x">x</p><h3 id="bkmrk-intro">Intro <a href="#a" title="x" x></a></h3>'
    assert verify(stored, "html", checks).verified
    assert _lost_edits_verified(before, edits, "html") == []


@pytest.mark.parametrize(
    ("before", "edit", "stored"),
    [
        (
            '<h2 id="bkmrk-a">A</h2><p id="bkmrk-b">b</p>',
            Edit('id="bkmrk-a"', 'id="bkmrk-z"'),
            '<h2 id="bkmrk-z">A</h2><p id="bkmrk-b">b</p>',
        ),
        (
            '<h2 id="bkmrk-a">A</h2><p id="bkmrk-b">b</p>',
            Edit("bkmrk-a", "bkmrk-z"),
            '<h2 id="bkmrk-z">A</h2><p id="bkmrk-b">b</p>',
        ),
        (
            '<p id="bkmrk-a-s">a <span id="bkmrk-t">s</span></p>',
            Edit('bkmrk-t"', 'bkmrk-u"'),
            '<p id="bkmrk-a-s">a <span id="bkmrk-u">s</span></p>',
        ),
        # An id an earlier element has: BookStack gives the element an id from its text.
        (
            '<h2 id="bkmrk-x">Y</h2><h3 id="bkmrk-a">B</h3>',
            Edit('id="bkmrk-a"', 'id="bkmrk-x"'),
            '<h2 id="bkmrk-x">Y</h2><h3 id="bkmrk-b">B</h3>',
        ),
        # An id a later element has: that one gets an id from its text.
        (
            '<h3 id="bkmrk-a">B</h3><h2 id="bkmrk-x">Y</h2>',
            Edit('id="bkmrk-a"', 'id="bkmrk-x"'),
            '<h3 id="bkmrk-x">B</h3><h2 id="bkmrk-y">Y</h2>',
        ),
    ],
)
def test_html_edit_that_renames_a_bkmrk_id_as_text_is_verified(
    before: str, edit: Edit, stored: str
) -> None:
    after = apply_edits(before, [edit]).text
    checks = checks_for_edits(before, after, [edit], "html")
    assert verify(stored, "html", checks).verified
    assert not verify(before, "html", checks).verified


@pytest.mark.parametrize(
    ("before", "edits", "stored"),
    [
        (
            '<p>a <span id="bkmrk-t">s</span></p>',
            [Edit('bkmrk-t"', 'bkmrk-QxR"'), Edit('R"', 'QxR"')],
            '<p id="bkmrk-a-s">a <span id="bkmrk-QxQxR">s</span></p>',
        ),
        (
            '<h2 id="bkmrk-a">A</h2><p>b</p>',
            [Edit('id="bkmrk-a"', 'id="bkmrk-z"'), Edit(">b</p>", ">c</p>")],
            '<h2 id="bkmrk-z">A</h2><p id="bkmrk-c">c</p>',
        ),
        # The heading takes its span's id: BookStack gives the span the heading's old one,
        # so only where each id is tells the rename from a lost one.
        (
            '<h2 id="bkmrk-x-x"><span id="bkmrk-x">x x</span></h2><p id="bkmrk-b">b</p>',
            [Edit('id="bkmrk-x-x"', 'id="bkmrk-x"'), Edit("b</p>", "c</p>")],
            '<h2 id="bkmrk-x"><span id="bkmrk-x-x">x x</span></h2><p id="bkmrk-b">c</p>',
        ),
        # The id the span loses is the one the div gets: kept, BookStack would give the span
        # an id from its text.
        (
            '<div id="bkmrk-d"><p>a <span id="bkmrk-x">gamma</span></p></div>',
            [Edit(' id="bkmrk-x"', ""), Edit('id="bkmrk-d"', 'id="bkmrk-x"')],
            '<div id="bkmrk-x"><p>a <span>gamma</span></p></div>',
        ),
    ],
)
def test_chained_html_edits_that_rename_a_bkmrk_id_as_text_are_verified(
    before: str, edits: list[Edit], stored: str
) -> None:
    after = apply_edits(before, edits).text
    assert verify(stored, "html", checks_for_edits(before, after, edits, "html")).verified
    assert _lost_edits_verified(before, edits, "html") == []


def test_chained_html_edits_that_set_an_id_bookstack_makes_from_the_text_prove_nothing() -> None:
    before = '<div id="bkmrk-intro"><h3 id="bkmrk-intro-1"><a href="#top">Intro</a></h3></div>'
    edits = [
        Edit('id="bkmrk-intro"', 'id="top" class="c"'),
        Edit('id="top"', 'id="bkmrk-intro" class="c"'),
    ]
    after = apply_edits(before, edits).text
    checks = checks_for_edits(before, after, edits, "html")
    # The second edit lost: BookStack gives the div the same id from its text, and points
    # the link at it.
    stored = (
        '<div id="bkmrk-intro" class="c"><h3 id="bkmrk-intro-1">'
        '<a href="#bkmrk-intro">Intro</a></h3></div>'
    )
    assert not verify(stored, "html", checks).verified


def test_chained_html_edits_in_ids_next_to_a_tag_libxml2_may_read_otherwise_prove_nothing() -> None:
    link = '<p><a href="#mine" title="x">beta Intro</a></p>'
    before = link + '<h2 id="bkmrk-one-two"><span id="bkmrk-intro">one two</span></h2>'
    edits = [
        Edit('id="bkmrk-intro"', 'id="bkmrk-x" class="c"'),
        Edit('id="bkmrk-one-two"', 'id="bkmrk-intro" class="c"'),
        Edit('kmrk-intro" c', "x"),  # leaves <h2 id="bxlass="c">
    ]
    after = apply_edits(before, edits).text
    checks = checks_for_edits(before, after, edits, "html")
    # Only the first edit stored: the heading as it was, without the stray attribute.
    stored = link + '<h2 id="bkmrk-one-two"><span id="bkmrk-x" class="c">one two</span></h2>'
    assert not verify(stored, "html", checks).verified


@pytest.mark.parametrize(
    "block", ["<ul><li>one</li></ul>", "<table><tr><td>cell</td></tr></table>"]
)
def test_chained_html_edits_of_a_paragraph_libxml2_closes_early_verify(block: str) -> None:
    before = '<p id="bkmrk-x">Check the logs</p><p id="bkmrk-y">Intro</p>'
    edits = [
        Edit("Check the logs", f"Check {block}the logs"),
        Edit("the logs", 'the <a href="#">link</a> logs'),
        Edit("Intro</p>", "Intro</p><p>New</p>"),
    ]
    after = apply_edits(before, edits).text
    checks = checks_for_edits(before, after, edits, "html")
    # libxml2 closes the paragraph where the block starts: the link is right in the body,
    # where BookStack keeps its target.
    stored = (
        f'<p id="bkmrk-x">Check </p>{block}the <a href="#" id="bkmrk-link">link</a> logs'
        '<p id="bkmrk-y">Intro</p><p id="bkmrk-new">New</p>'
    )
    stored = stored.replace("<ul>", '<ul id="bkmrk-one">').replace(
        "<table>", '<table id="bkmrk-cell">'
    )
    assert verify(stored, "html", checks).verified


def test_html_edit_of_an_id_on_a_page_libxml2_builds_otherwise_is_not_checked_by_ids() -> None:
    before = '<p id="bkmrk-a">Some words</p><p id="bkmrk-b">More</p>'
    lists = "Some <ul><ol><li>one</li></ol></ul>words"
    edits = [Edit('bkmrk-a"', 'bkmrk-z"'), Edit("Some words", lists)]
    after = apply_edits(before, edits).text
    # libxml2 2.9 closes the first list where the second starts, later versions do not: the
    # elements and the ids BookStack gives them are not known.
    assert checks_for_edits(before, after, edits, "html").ids_given is None


def test_html_edit_of_an_id_beside_an_empty_list_item_is_checked_by_ids() -> None:
    # libxml2 stores an empty list item without its end tag: the next one closes it.
    before = '<ul id="bkmrk-ab"><li>a</li><li><li>b</li></ul><p id="bkmrk-a">Some words</p>'
    edits = [Edit('bkmrk-a"', 'bkmrk-z"'), Edit("Some", "Any")]
    after = apply_edits(before, edits).text
    checks = checks_for_edits(before, after, edits, "html")
    assert verify(after, "html", checks).verified
    assert not verify(after.replace("bkmrk-z", "bkmrk-a"), "html", checks).verified


@pytest.mark.parametrize(
    ("before", "stored"),
    [
        (
            '<h2 id="bkmrk-intro">Intro</h2><ul id="bkmrk-item"><li>item</li></ul>'
            '<p id="bkmrk-end">end</p>',
            '<h2 id="bkmrk-intro{}&lt;/h2&gt;&lt;ul id=" bkmrk-item></h2>'
            '<li id="bkmrk-item">item</li><p id="bkmrk-end">end</p>',
        ),
        (
            '<h2 id="bkmrk-intro">Intro</h2><ul id="bkmrk-itemtwo"><li>item</li><li>two</li></ul>'
            '<p id="bkmrk-end">end</p>',
            '<h2 id="bkmrk-intro{}&lt;/h2&gt;&lt;ul id=" bkmrk-itemtwo></h2>'
            '<li id="bkmrk-item">item</li><li id="bkmrk-two">two</li><p id="bkmrk-end">end</p>',
        ),
        (
            '<h2 id="bkmrk-intro">Intro</h2><p id="bkmrk-item">item</p><p id="bkmrk-end">end</p>',
            '<h2 id="bkmrk-intro{}&lt;/h2&gt;&lt;p id=" bkmrk-item>item</h2>'
            '<p id="bkmrk-end">end</p>',
        ),
    ],
)
@pytest.mark.parametrize("new", ["", "end"])
def test_chained_html_edits_in_an_id_that_runs_over_tags_are_checked(
    before: str, stored: str, new: str
) -> None:
    # The first edit leaves the heading's id open, to the next quote: the id holds the next
    # tags, and libxml2 closes the heading where the list item or paragraph starts.
    edits = [Edit('ro">Intro', "ro-xx"), Edit("-xx", new)]
    after = apply_edits(before, edits).text
    checks = checks_for_edits(before, after, edits, "html")
    assert verify(stored.format(new), "html", checks).verified
    # The second edit was not stored: the id is all that shows it.
    assert not verify(stored.format("-xx"), "html", checks).verified


def test_chained_html_edits_in_an_id_are_checked() -> None:
    before = '<h2 id="bkmrk-intro">Intro</h2><p id="bkmrk-x">x</p>'
    edits = [Edit('intro"', 'intro-xx-yy"'), Edit("-xx", "")]
    assert _lost_edits_verified(before, edits, "html") == []


def test_chained_html_edit_lost_that_cuts_an_id_an_edit_left_open_is_unverified() -> None:
    before = (
        '<h2 id="bkmrk-intro">Intro</h2><ul id="bkmrk-item"><li>item</li></ul>'
        '<p id="bkmrk-end">end</p>'
    )
    # The first edit leaves the heading's id open, to the next quote; the second cuts its
    # "bkmrk" short, and BookStack gives the heading a new id.
    edits = [Edit('ro">Intro</', "ro-<em>"), Edit("mrk-intro-<em>", "")]
    after = apply_edits(before, edits).text
    checks = checks_for_edits(before, after, edits, "html")
    rest = '</h2><li id="bkmrk-item">item</li><p id="bkmrk-end">end</p>'
    assert verify(f'<h2 id="bkmrk-" bkmrk-item>{rest}', "html", checks).verified
    # The second edit was not stored: the id the first left is all that shows it.
    lost = '<h2 id="bkmrk-intro-&lt;em&gt;h2&gt;&lt;ul id=" bkmrk-item>'
    assert not verify(lost + rest, "html", checks).verified


def test_chained_html_edit_lost_that_cuts_a_start_tag_away_is_unverified() -> None:
    before = (
        '<h2 id="bkmrk-beta">beta</h2><ul id="bkmrk-setup"><li>Setup</li></ul>'
        '<p id="bkmrk-end">end</p>'
    )
    # The second edit cuts the list's start tag into the heading's end tag: the list item
    # is stored without its list, with the id the list had.
    edits = [Edit("end</p>", "fin</p>"), Edit('2><ul id="', "a")]
    after = apply_edits(before, edits).text
    checks = checks_for_edits(before, after, edits, "html")
    end = '<p id="bkmrk-end">fin</p>'
    assert verify(
        f'<h2 id="bkmrk-beta">beta</h2><li id="bkmrk-setup">Setup</li>{end}', "html", checks
    ).verified
    # The second edit was not stored: the list is all that shows it.
    lost = f'<h2 id="bkmrk-beta">beta</h2><ul id="bkmrk-setup"><li>Setup</li></ul>{end}'
    assert not verify(lost, "html", checks).verified


@pytest.mark.parametrize("value", ["<", "a < b", "</", "<!", "<?", "<1", "a <b", "</b"])
def test_chained_html_edit_lost_in_an_id_after_a_value_with_a_lt_is_unverified(value: str) -> None:
    # The last `<` before the second and third edits is in the value, not the tag's own.
    before = '<p id="bkmrk-ab">Text</p><p id="bkmrk-end">end</p>'
    edits = [
        Edit('<p id="bkmrk-ab">', f'<p data-a="{value}" id="bkmrk-ab">'),
        Edit('mrk-ab">', 'mrk-abQ">'),
        Edit("mrk-abQ", "x"),
    ]
    after = apply_edits(before, edits).text
    checks = checks_for_edits(before, after, edits, "html")
    assert verify(after, "html", checks).verified
    lost = apply_edits(before, edits[:2]).text
    assert not verify(lost, "html", checks).verified


@pytest.mark.parametrize("value", ["<", "a < b", "</", "<!", "<?", "<1", "a <b", "</b"])
def test_chained_html_edit_lost_that_writes_a_value_with_a_lt_is_unverified(value: str) -> None:
    before = '<p id="bkmrk-ab">Text</p><p id="bkmrk-end">end</p>'
    edits = [
        Edit('<p id="bkmrk-ab">', f'<p data-a="{value}" id="bkmrk-ab">'),
        Edit('mrk-ab">', 'mrk-abQ">'),
        Edit("mrk-abQ", "x"),
    ]
    after = apply_edits(before, edits).text
    checks = checks_for_edits(before, after, edits, "html")
    assert verify(after, "html", checks).verified
    stored = after.replace(f'"{value}"', f'"{value.replace("<", "&lt;")}"')  # libxml2's form
    assert verify(stored, "html", checks).verified
    lost = apply_edits(before, edits[1:]).text  # the first edit was not stored
    assert not verify(lost, "html", checks).verified


# libxml2 makes an attribute of a name with a quote right after it: up to 2.13 without the
# quote, from 2.14 with it.
@pytest.mark.parametrize("stored_as", ["gamma", 'gamma=""', 'gamma"', 'gamma"=""'])
def test_chained_html_edit_lost_that_leaves_a_name_with_a_quote_in_a_tag_is_unverified(
    stored_as: str,
) -> None:
    before = '<h2 id="bkmrk-intro">Intro</h2><p id="bkmrk-setup-here-gamma">Setup here gamma</p>'
    edits = [Edit("Intro", "Start"), Edit('id="bkmrk-setup-here-', "")]
    assert _lost_edits_verified(before, edits, "html") == []
    checks = checks_for_edits(before, apply_edits(before, edits).text, edits, "html")
    # BookStack gives the paragraph the id it had, so only the attribute tells the pages apart.
    page = '<h2 id="bkmrk-intro">Start</h2><p {}id="bkmrk-setup-here-gamma">Setup here gamma</p>'
    assert verify(page.format(f"{stored_as} "), "html", checks).verified
    assert not verify(page.format(""), "html", checks).verified


# libxml2 up to 2.13 drops what follows a slash in a tag, up to the next space; 2.14 keeps it.
@pytest.mark.parametrize("kept", ["", ' lass="x"'])
def test_chained_html_edit_that_takes_a_start_tag_beside_one_libxml2_may_read_otherwise_verifies(
    kept: str,
) -> None:
    before = '<p id="bkmrk-a" class="x">A</p><p id="bkmrk-b">B</p>'
    edits = [
        Edit("class", "/class"),
        Edit("/c", "/"),
        Edit('<p id="bkmrk-b">B</p>', "<div>B</div>"),
    ]
    after = apply_edits(before, edits).text
    checks = checks_for_edits(before, after, edits, "html")
    # The page holds no `<p>` as written, but may hold one as stored.
    assert verify(f'<p id="bkmrk-a"{kept}>A</p><div id="bkmrk-b">B</div>', "html", checks).verified


# libxml2 up to 2.13 drops an id after a slash, and BookStack gives the paragraph one; 2.14
# keeps it.
@pytest.mark.parametrize("given", ["bkmrk-new", "bkmrk-n1"])
@pytest.mark.parametrize("slash", ["/", " /"])
def test_chained_html_edits_that_write_an_id_after_a_slash_verify(slash: str, given: str) -> None:
    before = '<p id="bkmrk-intro">Intro</p><p id="bkmrk-other">Other</p>'
    edits = [
        Edit("Intro</p>", f'Intro</p><p{slash}id="bkmrk-n1">New</p>'),
        Edit("Other", "Changed"),
    ]
    after = apply_edits(before, edits).text
    checks = checks_for_edits(before, after, edits, "html")
    new = f'<p id="bkmrk-intro">Intro</p><p id="{given}">New</p>'
    assert verify(f'{new}<p id="bkmrk-other">Changed</p>', "html", checks).verified
    assert not verify(f'{new}<p id="bkmrk-other">Other</p>', "html", checks).verified
    assert not verify(before.replace("Other", "Changed"), "html", checks).verified


# libxml2 up to 2.13 parts attributes only at a space, a tab or a line break: after any other
# space it drops the id, and BookStack gives the paragraph one. 2.14 parts them at a form
# feed too.
@pytest.mark.parametrize(
    ("space", "kept", "given"),
    [
        ("\xa0", "", "bkmrk-new"),
        ("\f", "", "bkmrk-new"),
        ("\f", "", "bkmrk-n1"),
        ("\v", "", "bkmrk-new"),
        ("\u3000", "", "bkmrk-new"),
        (' class="c"\u2003', ' class="c"', "bkmrk-new"),
    ],
)
def test_chained_html_edits_that_write_an_id_after_another_space_verify(
    space: str, kept: str, given: str
) -> None:
    before = '<p id="bkmrk-intro">Intro</p><p id="bkmrk-other">Other</p>'
    edits = [
        Edit("Intro</p>", f'Intro</p><p{space}id="bkmrk-n1">New</p>'),
        Edit("Other", "Changed"),
    ]
    after = apply_edits(before, edits).text
    checks = checks_for_edits(before, after, edits, "html")
    new = f'<p id="bkmrk-intro">Intro</p><p{kept} id="{given}">New</p>'
    assert verify(f'{new}<p id="bkmrk-other">Changed</p>', "html", checks).verified
    assert not verify(f'{new}<p id="bkmrk-other">Other</p>', "html", checks).verified
    assert not verify(before.replace("Other", "Changed"), "html", checks).verified


# libxml2 up to 2.13 drops control characters from a value: the id it keeps is not the one
# written.
@pytest.mark.parametrize("written", ['id="bkmrk-n1\x01"', "id=bkmrk-n1\v"])
def test_chained_html_edits_that_write_an_id_with_a_control_character_verify(
    written: str,
) -> None:
    before = '<p id="bkmrk-intro">Intro</p><p id="bkmrk-other">Other</p>'
    edits = [Edit("Intro</p>", f"Intro</p><p {written}>New</p>"), Edit("Other", "Changed")]
    after = apply_edits(before, edits).text
    checks = checks_for_edits(before, after, edits, "html")
    new = '<p id="bkmrk-intro">Intro</p><p id="bkmrk-n1">New</p>'
    assert verify(f'{new}<p id="bkmrk-other">Changed</p>', "html", checks).verified
    assert not verify(f'{new}<p id="bkmrk-other">Other</p>', "html", checks).verified
    assert not verify(before.replace("Other", "Changed"), "html", checks).verified


@pytest.mark.parametrize(
    ("attribute", "stored"), [("", ""), (" class=x", ' class="x"'), (' title=a"b', " title='a\"b'")]
)
def test_chained_html_edit_lost_that_cuts_into_an_id_without_quotes_is_unverified(
    attribute: str, stored: str
) -> None:
    before = '<h2 id="bkmrk-a">A</h2><p id="bkmrk-b">B</p>'
    # The second edit cuts into an id the first wrote without quotes: libxml2 reads it on to
    # the `>` of the end tag, `<` and all.
    edits = [
        Edit("B</p>", f"B</p><p{attribute} id=bkmrk-n10>Setup here</p>"),
        Edit("0>Setup h", ""),
        Edit("A</h2>", "Other</h2>"),
    ]
    after = apply_edits(before, edits).text
    checks = checks_for_edits(before, after, edits, "html")
    other = '<h2 id="bkmrk-a">Other</h2><p id="bkmrk-b">B</p>'
    assert verify(f'{other}<p{stored} id="bkmrk-n1ere&lt;/p"></p>', "html", checks).verified
    # The first two edits were not stored: the id is all that shows them.
    assert not verify(other, "html", checks).verified


@pytest.mark.parametrize("reference", ["&#", "&#;", "&#x;", "&#a;"])
def test_chained_html_edits_beside_a_reference_to_no_number_are_checked(reference: str) -> None:
    # libxml2 up to 2.13 drops the `&#` (and an `x` and `;` right after it): the text around
    # it reads as it is written.
    before = f'<p id="bkmrk-x">x y a and b z {reference}</p>'
    edits = [Edit("a and b", "QxR"), Edit("R", "QxR")]
    assert _lost_edits_verified(before, edits, "html") == []


@pytest.mark.parametrize("tag", ["<span>", "<!-- note -->", "</b>"])
def test_chained_html_edit_that_writes_text_against_a_tag_is_checked(tag: str) -> None:
    # Read on across the tag, the page shows the written text without the edit too.
    before = f'<p id="bkmrk-x"><b>Alpha {tag}Beta</b></p><h2 id="bkmrk-beta">Beta</h2>'
    edits = [Edit("Alpha ", "Alpha Beta"), Edit("Beta</h2>", "Gamma</h2>")]
    assert _lost_edits_verified(before, edits, "html") == []


def test_chained_html_edit_lost_where_text_reads_on_across_a_written_tag_is_unverified() -> None:
    before = '<h2 id="bkmrk-gammax-y">gamma<b>x y</b></h2><h2 id="bkmrk-beta">beta</h2>'
    edits = [
        Edit("kmrk-gammax-y", "<b>alpha"),
        Edit('>alpha"', ""),
        Edit("a<b>x y</b>", "<b>alpha</b>"),
    ]
    after = apply_edits(before, edits).text
    checks = checks_for_edits(before, after, edits, "html")
    # The second edit was not stored: the text the third took reads on across the tag it
    # wrote. (Stored as sent, the heading's id holds what the edits wrote, and BookStack
    # gives it a new one: that page cannot be told from others either.)
    lost = '<h2 id="bkmrk-gammalpha">gamm<b>alpha</b></h2><h2 id="bkmrk-beta">beta</h2>'
    assert not verify(lost, "html", checks).verified


@pytest.mark.parametrize("target", ["#t", "#bkmrk-t", "t", "/t"])
def test_chained_html_edits_of_a_link_target_bookstack_keeps_are_checked(target: str) -> None:
    before = f'<p id="bkmrk-x"><a href="{target}">Link</a></p><h2 id="bkmrk-t">T</h2>'
    edits = [Edit(f'href="{target}"', f'href="{target}QxR"'), Edit('R"', 'QxR"')]
    assert _lost_edits_verified(before, edits, "html") == []


@pytest.mark.parametrize("target", ["#t", "#bkmrk-t"])
def test_chained_html_edits_of_a_link_target_beside_an_empty_list_item_are_checked(
    target: str,
) -> None:
    # libxml2 stores an empty list item without its end tag: the next one closes it.
    before = (
        '<ul id="bkmrk-ab"><li>a</li><li><li>b</li></ul>'
        f'<p id="bkmrk-see-link-here">See <a href="{target}">Link</a> here</p>'
        '<h2 id="bkmrk-t">T</h2>'
    )
    edits = [Edit(f'href="{target}"', f'href="{target}QxR"'), Edit('R"', 'QxR"')]
    assert _lost_edits_verified(before, edits, "html") == []


@pytest.mark.parametrize(
    ("link", "stored"),
    [
        ('<a href="#intro" title="a">', '<a href="#bkmrk-intro" title="t">'),
        ('<a href="intro" title="a">', '<a href="#bkmrk-intro" title="t">'),
        ('<a href="#" title="a">', '<a href="#bkmrk-read-the-intro-today" title="t">'),
        ('<a href="" title="a">', '<a href="#bkmrk-read-the-intro-today" title="t">'),
    ],
)
def test_chained_html_edits_by_a_link_bookstack_points_at_a_new_id_verify(
    link: str, stored: str
) -> None:
    before = f'<h2 id="intro">Intro</h2><p>See {link}the intro</a> now</p>'
    edits = [Edit('title="a"', 'title="t"'), Edit("See", "Read"), Edit("now", "today")]
    after = apply_edits(before, edits).text
    checks = checks_for_edits(before, after, edits, "html")
    # BookStack points a nested link at the new id of the element it names, or of the last
    # element it gives an id to without one for a link to "" or "#".
    page = (
        '<h2 id="bkmrk-intro">Intro</h2>'
        '<p id="bkmrk-read-the-intro-today">Read {}the intro</a> today</p>'
    )
    assert verify(page.format(stored), "html", checks).verified
    assert not verify(page.format(stored.replace('"t"', '"a"')), "html", checks).verified


@pytest.mark.parametrize(
    "tag",
    [
        '<a href="#bkmrk-x" title="t">',
        '<a id="mine" href="/x" title="t">',
        '<a href=/x title="t">',
        '<img src="/i.png" title="t"/>',
    ],
)
def test_chained_html_edits_in_a_tag_bookstack_changes_are_checked(tag: str) -> None:
    before = f'<p id="bkmrk-x">{tag}Link</p>'
    edits = [Edit('title="t"', 'title="QxR"'), Edit('R"', 'QxR"')]
    assert _lost_edits_verified(before, edits, "html") == []


@pytest.mark.parametrize("another", [False, True])
def test_chained_html_edits_of_an_embedded_image_verify_with_its_upload(another: bool) -> None:
    image = '<img src="data:image/png;base64,iVBORw0KGgo=" alt="d">'
    before = '<p id="bkmrk-alpha">alpha</p><p id="bkmrk-beta">beta</p>'
    edits = [Edit("alpha</p>", f"alpha{image}</p>"), Edit('alt="d"', 'alt="e"')]
    edits += [Edit("beta</p>", "gamma</p>")] * another
    after = apply_edits(before, edits).text
    checks = checks_for_edits(before, after, edits, "html")
    # BookStack stores the image at the URL it uploaded it to.
    stored = after.replace("data:image/png;base64,iVBORw0KGgo=", UPLOAD)
    assert verify(stored, "html", checks).verified


@pytest.mark.parametrize(
    ("before", "edits"),
    [
        ("Intro\n\nIMAGE\n\nEnd", [Edit("IMAGE", f"![dot]({DOT})"), Edit("dot", "logo")]),
        (f"Intro\n\n![dot]({DOT}) a b\n\nEnd", [Edit("a b", "c d"), Edit("End", "Fin")]),
    ],
)
def test_chained_markdown_edits_by_an_embedded_image_verify_with_its_upload(
    before: str, edits: list[Edit]
) -> None:
    after = apply_edits(before, edits).text
    checks = checks_for_edits(before, after, edits, "markdown")
    # BookStack stores the image at the URL it uploaded it to.
    assert verify(after.replace(DOT, UPLOAD), "markdown", checks).verified


@pytest.mark.parametrize(
    ("before", "edits", "lost", "upload"),
    [
        # The last edit runs from the line where two edits met into an image's line.
        *[
            (
                "x y a and b z\n![pic](data:image/png;base64,AAAA)",
                [Edit("a and b", "QxR"), Edit("R", "QxR"), Edit("\n![pic", "\n![photo")],
                1,
                upload,
            )
            for upload in (False, True)
        ],
        # The first edit writes an image on a line and runs into the one where two edits meet.
        (
            "Title\n\nstart\nmiddle words here\nend",
            [
                Edit("start\nmiddle", f"![i]({DOT}) start\nmiddle"),
                Edit("words", "QxZ"),
                Edit("Z", "QxZ"),
            ],
            2,
            False,
        ),
    ],
)
def test_chained_markdown_edits_next_to_an_embedded_image_are_checked(
    before: str, edits: list[Edit], lost: int, upload: bool
) -> None:
    after = apply_edits(before, edits).text
    checks = checks_for_edits(before, after, edits, "markdown")
    stored = apply_edits(before, edits[:lost] + edits[lost + 1 :]).text
    if upload:
        uri = "data:image/png;base64,AAAA"
        after, stored = after.replace(uri, UPLOAD), stored.replace(uri, UPLOAD)
    assert verify(after, "markdown", checks).verified
    # The lines without the image are checked still.
    assert not verify(stored, "markdown", checks).verified


def test_chained_markdown_edit_is_checked_on_whole_lines() -> None:
    before = "Draft: see notes\n\nBody"
    edits = [Edit("Draft: see notes", "notes"), Edit("notes", "Summary")]
    # Losing the first edit leaves "Draft: see Summary", which holds the line "Summary".
    assert _lost_edits_verified(before, edits, "markdown") == []


def test_chained_edits_that_land_verify_as_bookstack_stores_them() -> None:
    before = '<p id="bkmrk-x">x y  a and b  z</p><p id="bkmrk-y">ALPHA BETA</p>'
    edits = [Edit("a and b", "QxR"), Edit("R", "QxR"), Edit("ALPHA", "Foo"), Edit("BETA", "Foo")]
    after = apply_edits(before, edits).text
    checks = checks_for_edits(before, after, edits, "html")
    stored = '<p id="bkmrk-x">x y QxQxR z</p>\n<p id="bkmrk-y">Foo\xa0Foo</p>'
    assert verify(stored, "html", checks).verified
    md_before = "Intro\n\nx y  a and b  z\nALPHA BETA\n"
    md_after = apply_edits(md_before, edits).text
    md_checks = checks_for_edits(md_before, md_after, edits, "markdown")
    assert verify(md_after.strip().replace("  ", " "), "markdown", md_checks).verified


@pytest.mark.parametrize("field", ["markdown", "html"])
def test_chained_edits_of_many_places_are_checked_in_linear_time(field: SourceField) -> None:
    edits = [Edit("old", "new", replace_all=True), Edit("new", "newer", replace_all=True)]
    line = '<p id="bkmrk-{}">old {}</p>' if field == "html" else "old {}\n"

    def page(count: int) -> tuple[str, str]:
        before = "".join(line.format(n, n) for n in range(count))
        return before, apply_edits(before, edits).text

    def verified(before_and_after: tuple[str, str]) -> bool:
        before, after = before_and_after
        checks = checks_for_edits(before, after, edits, field)
        return verify(after, field, checks).verified and not verify(before, field, checks).verified

    assert verified(page(100))
    assert_linear(page, verified, size=100, max_size=100_000, base_seconds=0.02)


@pytest.mark.parametrize(
    ("opening", "closing"),
    [
        ('<pre id="bkmrk-code"><code>', "</code></pre>"),
        ("<!-- ", " -->"),
        ("<script>", "</script>"),
    ],
)
def test_chained_html_edits_that_write_many_open_tags_are_checked_in_linear_time(
    opening: str, closing: str
) -> None:
    # Each `<` the first edit writes may open a tag that runs on to the end of the block.
    edits = [Edit("&lt;", "<", replace_all=True), Edit("Intro", "Start")]

    def page(count: int) -> tuple[str, str]:
        block = "if (a &lt; b) { x = &lt;div&gt;; }\n" * count
        before = f'<p id="bkmrk-intro">Intro</p>{opening}{block}{closing}<p id="bkmrk-end">end</p>'
        return before, apply_edits(before, edits).text

    def checked(before_and_after: tuple[str, str]) -> Checks:
        before, after = before_and_after
        return checks_for_edits(before, after, edits, "html")

    assert_linear(page, checked, size=100, max_size=100_000, base_seconds=0.02)


def _strings(longest: int) -> list[str]:
    return ["".join(s) for n in range(longest + 1) for s in itertools.product("ab", repeat=n)]


def test_overlapping_copies_are_each_counted() -> None:
    for needle in _strings(5)[1:]:
        for haystack in _strings(10):
            expected = sum(haystack.startswith(needle, at) for at in range(len(haystack)))
            assert _overlapping(haystack, needle) == expected, (haystack, needle)


def test_overlapping_copies_along_periodic_runs_are_each_counted() -> None:
    for unit in _strings(4)[1:]:
        for count in range(1, 13):
            haystack = unit * count + "b" + unit * (count // 2) + "a" + unit * 3
            for needle in {unit * n + unit[:k] for n in range(4) for k in range(len(unit))} - {""}:
                expected = sum(haystack.startswith(needle, at) for at in range(len(haystack)))
                assert _overlapping(haystack, needle) == expected, (haystack, needle)


def test_copies_along_a_periodic_run_are_counted_at_once() -> None:
    searches = 0

    class Searched(str):
        """A text that counts the searches in it."""

        def find(self, *args: object) -> int:
            nonlocal searches
            searches += 1
            return super().find(*args)  # type: ignore[arg-type]

        def startswith(self, *args: object) -> bool:
            nonlocal searches
            searches += 1
            return super().startswith(*args)  # type: ignore[arg-type]

    for unit in ["a", "ab", "aab"]:
        searches = 0
        # Copies a period apart all along a run: one step for the run, not one each.
        haystack = Searched(unit * 50_000 + "c" + unit * 50_000)
        needle = unit * 1_000
        assert _overlapping(haystack, needle) == 2 * 49_001
        assert searches < 20


def test_copies_along_short_runs_take_a_few_steps_each() -> None:
    steps = 0

    class Counted(str):
        """A text that counts the searches in it and the pieces taken from it."""

        def find(self, *args: object) -> int:
            nonlocal steps
            steps += 1
            return super().find(*args)  # type: ignore[arg-type]

        def startswith(self, *args: object) -> bool:
            nonlocal steps
            steps += 1
            return super().startswith(*args)  # type: ignore[arg-type]

        def __getitem__(self, key: object) -> str:
            nonlocal steps
            steps += 1
            return super().__getitem__(key)  # type: ignore[index]

    # Runs of two and of three overlapping copies, and copies that overlap none.
    haystack = Counted("aaa b" * 1_000 + "aaaa b" * 1_000 + "aab" * 1_000)
    copies = 2_000 + 3_000 + 1_000
    assert _overlapping(haystack, "aa") == copies
    assert steps <= 4 * copies


def test_many_fragments_are_each_counted_in_one_pass() -> None:
    needles = _strings(5)  # more than are counted one by one, the empty one too
    haystacks = _strings(10)
    expected = [[_overlapping(haystack, needle) for needle in needles] for haystack in haystacks]
    assert _counted(haystacks, needles) == expected


@pytest.mark.parametrize("field", ["html", "markdown"])
def test_a_long_fragment_among_many_is_counted_on_its_own(
    field: SourceField, monkeypatch: pytest.MonkeyPatch
) -> None:
    # In one pass, each of its characters would take room of its own.
    long = "log line text " * 100 + "MARK"
    page = "\n".join([long, *(f"Para {k} words" for k in range(40))])
    texts = [page, page.replace("MARK", "MARKED")]
    lines = field == "markdown"
    pieces = [Added(t, 0, shown=not lines, lines=lines) for t in page.split("\n")]
    together: list[Sequence[str]] = []

    def counted(
        haystacks: Sequence[Sequence[str]], needles: Sequence[Sequence[str]]
    ) -> list[list[int]]:
        together.extend(needles)
        return _counted(haystacks, needles)

    monkeypatch.setattr(verify_module, "_counted", counted)
    expected = [[_grown(text, piece, field) for piece in pieces] for text in texts]
    assert _counts(texts, pieces, field) == expected
    assert len(together) == len(pieces) - 1  # all but the long one


def test_many_runs_of_whole_lines_are_each_counted_in_one_pass() -> None:
    texts = [
        "\n".join(run)
        for n in range(1, 5)
        for run in itertools.product(["", "a", "a  b"], repeat=n)
    ]
    pieces = [Added(text, 0, lines=True) for text in texts]  # more than are counted one by one
    expected = [[_grown(page, piece, "markdown") for piece in pieces] for page in texts]
    assert _counts(texts, pieces, "markdown") == expected


@pytest.mark.parametrize("field", ["markdown", "html"])
@pytest.mark.parametrize("chained", [False, True])
def test_edit_that_writes_a_run_of_one_character_is_checked_in_linear_time(
    field: SourceField, chained: bool
) -> None:
    # The written run is found once at each character of the page's longer one.
    def page(count: int) -> tuple[str, str, list[Edit]]:
        edits = [Edit("x", "a" * count)] + [Edit("foo", "bar")] * chained
        line = "<p>x{}</p><p>foo</p>" if field == "html" else "x{}\n\nfoo\n"
        before = line.format("a" * 2 * count)
        return before, apply_edits(before, edits).text, edits

    def verified(page: tuple[str, str, list[Edit]]) -> bool:
        before, after, edits = page
        checks = checks_for_edits(before, after, edits, field)
        return verify(after, field, checks).verified and not verify(before, field, checks).verified

    assert verified(page(100))
    assert_linear(page, verified, size=100, max_size=100_000, base_seconds=0.02)


@pytest.mark.parametrize(
    "unit", ['<p id="bkmrk-a">a  b</p>', "<b>", "x<b ", '<p id="bkmrk-a"><a href="#a">EUR</a></p>']
)
def test_html_edit_that_shows_only_in_whitespace_or_ids_is_checked_in_linear_time(
    unit: str,
) -> None:
    edits = [Edit("10 EUR", "10&nbsp;EUR"), Edit('<h2 id="bkmrk-b">', '<h2 id="bkmrk-c">')]

    def page(count: int) -> tuple[str, str]:
        before = '<h2 id="bkmrk-b">10 EUR</h2>' + unit * count
        return before, apply_edits(before, edits).text

    def verified(before_and_after: tuple[str, str]) -> bool:
        before, after = before_and_after
        markup.cache_clear()
        exact_markup.cache_clear()
        checks = checks_for_edits(before, after, edits, "html")
        return (
            verify(after, "html", checks).verified and not verify(before, "html", checks).verified
        )

    assert verified(page(100))
    assert_linear(page, verified, size=100, max_size=100_000, base_seconds=0.02)


@pytest.mark.parametrize(
    ("field", "sent", "stored"),
    [
        (
            "html",
            '<p>Logo</p><p><img src="data:image/png;base64,AAAA" alt="a"></p>',
            '<p id="bkmrk-logo">Logo</p><p id="bkmrk-"><img src="" alt="a"></p>',
        ),
        ("markdown", "Logo\n\n![a](data:image/png;base64,AAAA)", "Logo\n\n![a]()"),
    ],
)
def test_embedded_image_bookstack_dropped_is_unverified_and_counted(
    field: SourceField, sent: str, stored: str
) -> None:
    result = verify(stored, field, Checks([], [], must_equal=sent))
    assert not result.verified
    assert result.dropped_images == 1


def test_html_embedded_image_must_come_back_as_an_upload() -> None:
    sent = '<p><img src="data:image/png;base64,AAAA" alt="a"></p>'
    checks = Checks([], [], must_equal=sent)
    for src in (
        "https://elsewhere.example/a.png",
        "a.png",
        "data:image/png;base64,AAAA",
        # The path must hold /uploads/images/, not the query or the fragment.
        "https://evil.example/x.png?/uploads/images/",
        "https://evil.example/x.png?u=/uploads/images/a.png",
        "https://evil.example/x.png#/uploads/images/a.png",
    ):
        stored = f'<p id="bkmrk-"><img src="{src}" alt="a"></p>'
        assert verify(stored, "html", checks) == Verification(False, 1)
    assert verify(f'<p id="bkmrk-"><img src="{UPLOAD}" alt="a"></p>', "html", checks).verified


@pytest.mark.parametrize(("old", "new"), [("/a/b", "/a%2Fb"), ("?q=a&amp;b", "?q=a%26b")])
def test_link_edit_that_changes_only_escaping_must_be_stored(old: str, new: str) -> None:
    before = f'<p id="bkmrk-x"><a href="/docs{old}">x</a></p>'
    edits = [Edit(f'<a href="/docs{old}">', f'<a href="/docs{new}">')]
    after = apply_edits(before, edits).text
    checks = checks_for_edits(before, after, edits, "html")
    assert not verify(before, "html", checks).verified
    assert verify(after, "html", checks).verified


@pytest.mark.parametrize(
    ("start", "unit"),
    [
        ("", "![a](u) "),  # images without data, many per line
        ("![a](", "]("),  # one image start, many closers
        ("![a](", "data:image/"),  # many data URI starts that never complete
    ],
)
def test_markdown_replacement_is_checked_in_linear_time(start: str, unit: str) -> None:
    def page(count: int) -> tuple[str, str]:
        line = start + unit * count
        return f"{line}\n![b]({UPLOAD})", f"{line}\n![b](data:image/png;base64,AA==)"

    def verified(stored_and_sent: tuple[str, str]) -> bool:
        stored, sent = stored_and_sent
        return verify(stored, "markdown", Checks([], [], must_equal=sent)).verified

    assert verified(page(1000))
    # The pattern BookStack uses, run as a regular expression, took about 13 s for 1000 here.
    assert_linear(page, verified, size=100, max_size=1_000_000)


def test_html_fragments_are_checked_in_linear_time() -> None:
    def written(count: int) -> tuple[str, str]:
        fragment = "x<b " * count  # tags that never close
        return prepare_content(fragment, "html"), fragment  # plain text, as append_to_page does

    def found(stored_and_fragment: tuple[str, str]) -> bool:
        stored, fragment = stored_and_fragment
        checks = checks_for_insert(fragment, "html", before="")
        return contains(stored, fragment, "html") and verify(stored, "html", checks).verified

    assert found(written(1000))
    assert_linear(written, found, size=1000, max_size=1_000_000)
