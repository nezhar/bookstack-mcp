import pytest

from bookstack_mcp.client import Features, parse_version
from bookstack_mcp.editing.errors import InvalidArgument, SectionAmbiguous, SectionNotFound
from bookstack_mcp.editing.outline import (
    Heading,
    MarkdownRules,
    TableRows,
    _block_start,
    _scan_markdown,
    build_outline,
    continued_block,
    find_section,
)

from .growth import assert_linear

MD = """\
# Title

intro
## Setup
setup text
### Details
details
## Usage
usage
# Appendix
end
"""


def test_markdown_levels_offsets_and_lengths() -> None:
    outline = build_outline(MD, "markdown")
    assert [(h.level, h.text) for h in outline] == [
        (1, "Title"),
        (2, "Setup"),
        (3, "Details"),
        (2, "Usage"),
        (1, "Appendix"),
    ]
    for h in outline:
        assert MD[h.offset :].startswith("#" * h.level + " " + h.text)
        assert h.anchor is None
    title, setup, details, usage, appendix = outline
    assert title.length == setup.offset - title.offset
    assert title.section_length == appendix.offset - title.offset
    # section_length spans the subsection, length stops at it
    assert setup.length == details.offset - setup.offset
    assert setup.section_length == usage.offset - setup.offset
    assert details.section_length == details.length == usage.offset - details.offset
    assert usage.section_length == appendix.offset - usage.offset
    assert appendix.length == appendix.section_length == len(MD) - appendix.offset
    assert MD[setup.offset : setup.offset + setup.section_length].endswith("details\n")


def test_markdown_headings_inside_fences_are_ignored() -> None:
    text = (
        "# Real\n"
        "```bash\n"
        "# a shell comment\n"
        "~~~\n"
        "## still code\n"
        "```\n"
        "~~~~\n"
        "# tilde code\n"
        "```\n"
        "~~~\n"  # too short to close a four-tilde fence
        "~~~~~\n"
        "## After\n"
    )
    assert [h.text for h in build_outline(text, "markdown")] == ["Real", "After"]


def test_unclosed_fence_hides_the_rest() -> None:
    assert [h.text for h in build_outline("# A\n```\n# B\n", "markdown")] == ["A"]


def test_fence_with_trailing_text_does_not_close() -> None:
    text = "```\n``` not a close\n# code\n```\n# Out\n"
    assert [h.text for h in build_outline(text, "markdown")] == ["Out"]


def test_backtick_in_a_backtick_fences_info_string_opens_no_fence() -> None:
    # CommonMark: "```a`b" is a paragraph with a code span, not a fence.
    text = "```a`b\n# H\n~~~a`b\n# Code\n~~~\n# After\n"
    assert [h.text for h in build_outline(text, "markdown")] == ["H", "After"]


def test_no_break_space_after_a_closing_fence_does_not_close_it() -> None:
    text = "```\ncode\n```\u00a0\n# Inside\n```\n# After\n"
    assert [h.text for h in build_outline(text, "markdown")] == ["After"]


def test_markdown_headings_inside_comment_blocks_are_ignored() -> None:
    text = "<!--\n## Setup\n-->\n## Setup\nBody\n<!-- # one line -->\n# End\n"
    outline = build_outline(text, "markdown")
    assert [(h.text, h.offset) for h in outline] == [("Setup", 18), ("End", 52)]
    assert text[outline[0].offset :].startswith("## Setup\nBody")


def test_markdown_comment_block_ends_on_the_line_with_its_close() -> None:
    text = "<!-- draft\n# Hidden\nstill hidden --> tail\n# Shown\n"
    assert [h.text for h in build_outline(text, "markdown")] == ["Shown"]


def test_unclosed_markdown_comment_hides_the_rest() -> None:
    assert [h.text for h in build_outline("# A\n<!--\n# B\n", "markdown")] == ["A"]


@pytest.mark.parametrize(
    "block",
    [
        "<pre>\n# Setup\n</pre>\n",
        "<script>\n# Setup\n</script>\n",
        "<div>\n# Setup\n</div>\n\n",
        "<details><summary>More</summary>\n# Setup\n\n",
        "<?php\n# Setup\n?>\n",
        "<![CDATA[\n# Setup\n]]>\n",
    ],
)
def test_markdown_headings_inside_raw_html_blocks_are_ignored(block: str) -> None:
    text = block + "# Setup\nBody\n"
    outline = build_outline(text, "markdown")
    assert [(h.text, h.offset) for h in outline] == [("Setup", len(block))]


def test_raw_html_block_closed_on_its_first_line() -> None:
    text = "<pre>code</pre>\n# A\n<!-- note -->\n# B\n"
    assert [h.text for h in build_outline(text, "markdown")] == ["A", "B"]


def test_heading_after_the_blank_line_ending_an_html_block_counts() -> None:
    text = "<div>\n\n# Inside the div, after a blank line\n\n</div>\n"
    assert [h.text for h in build_outline(text, "markdown")] == [
        "Inside the div, after a blank line"
    ]


@pytest.mark.parametrize(
    "text",
    [
        "Some text\n<span>\n# Next\n",
        '## Install\n1. Click Save\n<img src="a.png" alt="">\n# Next\n',
        "- item\n<br>\n# Next\n",
        "> Note\n<img>\n# Next\n",
        "| a |\n| - |\n<img>\n# Next\n",
        "<x a\u00e4>\n# Next\n",
        "<\u017fcript>\n# Next\n",
    ],
)
def test_a_lone_tag_line_hides_no_heading(text: str) -> None:
    assert build_outline(text, "markdown")[-1].text == "Next"


@pytest.mark.parametrize(
    "text",
    [
        '<img src="a.png">\n<pre>\n$ make\n\n# Install\n</pre>\n',
        "<custom-box>\n# Hidden\n\n# Install\n",
        '<a href="x">\n# Hidden\n\n# Install\n',
        "</span>\ntext\n---\n\n# Install\n",
        "</pre>\n# Hidden\n\n# Install\n",
    ],
)
def test_a_lone_tag_opens_an_html_block_up_to_the_next_blank_line(text: str) -> None:
    # CommonMark's seventh kind of HTML block, when no paragraph is open.
    assert [h.text for h in build_outline(text, "markdown")] == ["Install"]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("  <!--\n<div>old</div>\n  -->\n## Next\n", ["Next"]),
        ("  <!--\n# Old\n-->\n# New\n", ["New"]),
        ("   <pre>\n# Code\n</pre>\n# New\n", ["New"]),
        ("  </div>\ntext\n---\n\n# New\n", ["New"]),
        ("    <!--\n# Shown\n", ["Shown"]),  # indented code, not HTML
    ],
)
def test_html_block_indented_up_to_three_spaces_at_the_top_level(
    text: str, expected: list[str]
) -> None:
    assert [h.text for h in build_outline(text, "markdown")] == expected


@pytest.mark.parametrize(
    "text",
    [
        "- Step\n  <details>\n  text\n  </details>\n# Next\n",
        "- x\n  <pre>\n  code\n# Next\n",
        "- x\n  <!--\n# Next\n",
    ],
)
def test_html_indented_inside_a_list_item_hides_no_heading(text: str) -> None:
    assert [h.text for h in build_outline(text, "markdown")] == ["Next"]


def test_a_no_break_space_line_does_not_end_an_html_block() -> None:
    text = "<div>\n\u00a0\n# Hidden\n\n# Shown\n"
    assert [h.text for h in build_outline(text, "markdown")] == ["Shown"]


def test_comment_opener_inside_a_fence_is_code() -> None:
    text = "```\n<!--\n```\n# Real\n"
    assert [h.text for h in build_outline(text, "markdown")] == ["Real"]


def test_markdown_heading_forms() -> None:
    text = "#NoSpace\n####### seven\n#\tTabbed  \n## Closed ##\n# C#\n# A &amp; <b>B</b>\r\n"
    outline = build_outline(text, "markdown")
    assert [(h.level, h.text) for h in outline] == [
        (1, "Tabbed"),
        (2, "Closed"),
        (1, "C#"),
        (1, "A & B"),
    ]


def test_a_bare_carriage_return_ends_a_markdown_line() -> None:
    assert [h.text for h in build_outline("<div>\r\r\n# H\n", "markdown")] == ["H"]
    outline = build_outline("# A\r# B\rtext\r", "markdown")
    assert [(h.text, h.offset, h.length) for h in outline] == [("A", 0, 4), ("B", 4, 9)]


def test_only_newlines_end_markdown_lines() -> None:
    text = "intro\u2028# Fake\nform\x0c# Feed\n# Real\r\nbody\n## Last"
    outline = build_outline(text, "markdown")
    assert [(h.text, h.offset) for h in outline] == [("Real", 25), ("Last", 38)]
    assert text[25:31] == "# Real"
    assert text[38:] == "## Last"


def test_html_headings_with_nested_tags_entities_and_ids() -> None:
    html = (
        '<h1 id="bkmrk-intro">Intro &amp; <em>Overview</em></h1><p>a</p>'
        "<H2 class='x'>Tom&#39;s&nbsp;&lt;tips&gt;\n  and &quot;tricks&quot;</H2><p>b</p>"
        "<h3 data-id=\"no\" id='bkmrk-deep'>Deep &#039;one&#039;</h3><p>c</p>"
        "<h2 id=bare>Next</h2><p>d</p>"
        '<h2 data-id="nope">No id</h2>'
    )
    outline = build_outline(html, "html")
    assert [(h.level, h.text, h.anchor) for h in outline] == [
        (1, "Intro & Overview", "bkmrk-intro"),
        (2, 'Tom\'s <tips> and "tricks"', None),
        (3, "Deep 'one'", "bkmrk-deep"),
        (2, "Next", "bare"),
        (2, "No id", None),
    ]
    for h in outline:
        assert html[h.offset : h.offset + 2].lower() == "<h"
    intro, tom, deep, nxt, _ = outline
    assert intro.section_length == len(html) - intro.offset
    assert tom.length == deep.offset - tom.offset
    assert tom.section_length == nxt.offset - tom.offset


def test_html_headings_inside_comments_are_ignored() -> None:
    text = "<!-- <h2>Setup</h2> -->\n<h2>Setup</h2>\n<p>Body</p>"
    outline = build_outline(text, "html")
    assert [(h.text, h.offset) for h in outline] == [("Setup", 24)]
    assert outline[0].section_length == len(text) - 24


def test_html_comment_forms() -> None:
    text = (
        "<h1>A<!-- note --></h1>"
        "<!--><h2>B</h2>"
        "<!---><h2>C</h2>"
        "<!-- a\n<h2>Hidden</h2>\n--!><h2>D</h2>"
        "<!-- unclosed <h2>Gone</h2>"
    )
    assert [h.text for h in build_outline(text, "html")] == ["A", "B", "C", "D"]


def test_entities_are_not_double_decoded() -> None:
    [h] = build_outline("<h1>&amp;lt;b&amp;gt;</h1>", "html")
    assert h.text == "&lt;b&gt;"


def test_mismatched_html_heading_tags_are_skipped() -> None:
    assert build_outline("<h1>bad</h2><p>x</p>", "html") == []


@pytest.mark.parametrize(
    ("field", "heading"), [("markdown", "## H{}\n"), ("html", "<h2>H{}</h2>\n")]
)
def test_outline_of_many_headings_is_built_in_linear_time(field: str, heading: str) -> None:
    def page(headings: int) -> str:
        top = "# Top\n" if field == "markdown" else "<h1>Top</h1>\n"
        return top + "".join(heading.format(i) for i in range(headings))

    text = page(1000)
    outline = build_outline(text, field)  # type: ignore[arg-type]
    assert len(outline) == 1001
    assert outline[0].section_length == len(text)
    assert outline[-1].section_length == len(heading.format(999))
    # Scanning the later headings for every heading took about 15 s for 100,000 here. It
    # outweighs parsing them from a few thousand on: start there, and at 10 ms or more.
    assert_linear(
        page,
        lambda text: build_outline(text, field),  # type: ignore[arg-type]
        size=4000,
        max_size=100_000,
        base_seconds=0.01,
    )


def test_empty_text() -> None:
    assert build_outline("", "markdown") == []
    assert build_outline("", "html") == []


def _outline() -> list[Heading]:
    return build_outline(
        "# Install\n## Install on Linux\n## Install on macOS\n# Usage\n# Usage notes\n",
        "markdown",
    )


def test_find_section_exact_case_insensitive_beats_substring() -> None:
    assert find_section(_outline(), "install").text == "Install"
    assert find_section(_outline(), "  USAGE ").text == "Usage"


def test_find_section_unique_substring() -> None:
    assert find_section(_outline(), "linux").text == "Install on Linux"


def test_find_section_reads_a_heading_s_other_spaces_as_spaces() -> None:
    outline = build_outline(
        "# Setup\u3000guide\n## Step\u2003one\n## Step one\n# Step\u2002two\n", "markdown"
    )
    assert [h.text for h in outline] == [
        "Setup\u3000guide",
        "Step\u2003one",
        "Step one",
        "Step\u2002two",
    ]
    assert find_section(outline, "setup guide").text == "Setup\u3000guide"
    assert find_section(outline, "Step\u2003one").offset == outline[1].offset
    assert find_section(outline, "Step one").offset == outline[2].offset
    assert find_section(outline, "step  two").text == "Step\u2002two"
    assert find_section(outline, "two").text == "Step\u2002two"
    assert find_section(outline, "Setup\u3000guide>step one").offset == outline[2].offset
    with pytest.raises(SectionAmbiguous) as err:
        find_section(outline, "step  one")
    # Each listed path finds its heading.
    found = [find_section(outline, path) for path in err.value.candidates]
    assert [h.offset for h in found] == [outline[1].offset, outline[2].offset]


@pytest.mark.parametrize(
    ("markdown", "name", "found"),
    [
        ("# x `a  b` y\n# x a b y\n", "a  b", "x a  b y"),
        ("# x `a  b` y\n# x a b y\n", "a b", "x a b y"),
        ("# Run `ls  -l` now\n# Run ls -l later\n", "ls  -l", "Run ls  -l now"),
        ("# Step\u2003one\n# Other\n", "step one", "Step\u2003one"),
        # Two headings match with single spaces, one as written.
        ("# `x  Install`\n# x Install\u3000\n", "x Install", "x Install\u3000"),
    ],
)
def test_find_section_matches_as_written_before_reading_runs_of_spaces_as_one(
    markdown: str, name: str, found: str
) -> None:
    assert find_section(build_outline(markdown, "markdown"), name).text == found


def test_find_section_tells_headings_apart_by_their_spaces_at_the_ends() -> None:
    outline = build_outline("# Setup\n## \u2003Deploy\n## Deploy\n# Deploy\u3000\n", "markdown")
    assert [h.text for h in outline] == ["Setup", "\u2003Deploy", "Deploy", "Deploy\u3000"]
    # Each heading's text, as the outline lists it, finds that heading.
    assert [find_section(outline, h.text) for h in outline] == outline
    assert find_section(outline, " \u2003Deploy ") == outline[1]
    assert find_section(outline, "  deploy ") == outline[2]
    assert find_section(outline, "Setup > \u2003Deploy") == outline[1]
    with pytest.raises(SectionAmbiguous) as err:
        find_section(outline, "Deplo")
    # Each listed path finds its heading.
    assert [find_section(outline, path) for path in err.value.candidates] == outline[1:]


def test_find_section_ambiguous() -> None:
    with pytest.raises(SectionAmbiguous) as err:
        find_section(_outline(), "install on")
    assert err.value.candidates == ["Install > Install on Linux", "Install > Install on macOS"]
    assert "Install > Install on macOS" in str(err.value)


def test_ambiguous_partial_name_lists_paths_that_tell_repeated_headings_apart() -> None:
    outline = build_outline(API, "markdown")
    with pytest.raises(SectionAmbiguous) as err:
        find_section(outline, "exam")
    assert err.value.candidates == ["API > GET /books > Example", "API > POST /books > Example"]
    # Each listed path finds its heading.
    found = [find_section(outline, path) for path in err.value.candidates]
    assert [API[h.offset :].split("\n")[1] for h in found] == ["get", "post"]


def test_find_section_not_found_lists_headings() -> None:
    with pytest.raises(SectionNotFound) as err:
        find_section(_outline(), "deploy")
    assert err.value.available == [
        "Install",
        "Install on Linux",
        "Install on macOS",
        "Usage",
        "Usage notes",
    ]
    assert "'Usage notes'" in str(err.value)


@pytest.mark.parametrize("name", ["", " ", " \t\n"])
def test_find_section_refuses_a_blank_name(name: str) -> None:
    with pytest.raises(InvalidArgument):
        find_section(_outline(), name)


def test_find_section_on_page_without_headings() -> None:
    with pytest.raises(SectionNotFound, match="no headings"):
        find_section([], "x")


def test_indented_atx_heading_is_found() -> None:
    text = "# First\n\n   ## Second\n\n    # code, not a heading\n"
    assert [(h.level, h.text) for h in build_outline(text, "markdown")] == [
        (1, "First"),
        (2, "Second"),
    ]


def test_setext_headings_are_found_with_their_offsets() -> None:
    text = "Intro\n\nFirst\n=====\n\nbody\n\nSecond\n---\n\nmore\n\n---\n\n- item\n---\n"
    outline = build_outline(text, "markdown")
    assert [(h.level, h.text) for h in outline] == [(1, "First"), (2, "Second")]
    assert text[outline[0].offset :].startswith("First\n=====")
    assert text[outline[1].offset :].startswith("Second\n---")
    assert outline[0].section_length == len(text) - outline[0].offset
    assert find_section(outline, "second") is outline[1]


def test_heading_length_covers_the_heading_itself() -> None:
    def headings(text: str, field: str) -> list[str]:
        outline = build_outline(text, field)  # type: ignore[arg-type]
        return [text[h.offset : h.offset + h.heading_length] for h in outline]

    text = "# Title #\nLine one\nLine two\n---\n- # In item\nbody\n"
    assert headings(text, "markdown") == ["# Title #", "Line one\nLine two\n---", "- # In item"]
    html = '<h1 id="a">A</h1><p>x</p><h2>B <!-- </h2> --></h2 >\n'
    assert headings(html, "html") == ['<h1 id="a">A</h1>', "<h2>B <!-- </h2> --></h2 >"]


def test_headings_whose_code_spans_differ_in_spaces_are_told_apart() -> None:
    outline = build_outline("# `a b`\n\n# `a  b`\n", "markdown")
    assert [h.text for h in outline] == ["a b", "a  b"]
    assert find_section(outline, "a b") is outline[0]
    assert find_section(outline, "a  b") is outline[1]


def test_setext_heading_takes_every_line_of_its_paragraph() -> None:
    text = "Intro\n\nLine one\nLine two\n---\nbody\n"
    [heading] = build_outline(text, "markdown")
    assert (heading.level, heading.text) == (2, "Line one Line two")
    assert text[heading.offset :].startswith("Line one\nLine two\n---")


@pytest.mark.parametrize(
    "text",
    [
        "- item\ncontinued\n---\n",  # a lazy continuation of the list item
        "> quote\ncontinued\n---\n",
        "| h | i |\n|---|---|\na | b\n---\n",  # a table row without pipes at its ends
        "| h | i |\n|---|---|\nlazy row\n===\n",
        "  </div>\ntext\n---\n",  # an HTML block, indented
        "</span>\ntext\n---\n",
        "- item\n\n  Title\n---\n",  # the underline is outside the item
    ],
)
def test_underline_after_a_line_outside_a_paragraph_makes_no_heading(text: str) -> None:
    assert build_outline(text, "markdown") == []


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        # A lone tag in a quoted paragraph is a line of it: no HTML block may interrupt it.
        # The paragraph goes on lazily, so the underline after it makes no heading.
        ("> Note\n> <br>\ncontinued\n---\n", []),
        # Fenced code, an HTML block or a heading in a block quote takes no lazy line: the
        # line after it ends the quote and starts a paragraph of its own.
        ("> ```\n> code\nlazy\n---\n", ["lazy"]),
        ("> <!--\n> -->\nlazy\n---\n", ["lazy"]),
        ("> Title\n> ===\nlazy\n---\n", ["lazy"]),
        ("> - # H\nlazy\n---\n", ["lazy"]),
        ("> > a\n> ```\n> b\nlazy\n---\n", ["lazy"]),
        ("- > ```\n  > x\n  lazy\n  ---\n", ["lazy"]),
    ],
)
def test_blocks_inside_a_block_quote_decide_what_goes_on_with_it(
    text: str, expected: list[str]
) -> None:
    for version in ("26.05", "26.09.3", "26.12"):
        rules = Features.from_version(version).markdown
        assert [h.text for h in build_outline(text, "markdown", rules=rules)] == expected, version


def test_a_delimiter_row_that_starts_a_list_item_is_the_item() -> None:
    # The item's paragraph takes the next line, and the underline makes a heading of both.
    text = "a | b\n- |---|\n  Title\n  ---\n"
    for version in ("26.05", "26.09.3", "26.12"):
        rules = Features.from_version(version).markdown
        assert [h.text for h in build_outline(text, "markdown", rules=rules)] == ["|---| Title"]
        assert continued_block("a | b\n- |---|", "| 5 | 6 |", rules=rules) is None


def test_a_section_runs_past_a_block_quote_its_lazy_lines_included() -> None:
    text = "## Setup\n\n> Note\n> <br>\ncontinued\n---\n\n## Next\n"
    setup = find_section(build_outline(text, "markdown"), "Setup")
    assert text[setup.offset : setup.offset + setup.section_length].endswith("---\n\n")


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        # The marker takes one column of the tab after it. The rest of the tab is too narrow
        # to make code, so the quote holds a paragraph, which takes the next line lazily.
        (">\tquoted\nlazy\n---\n", []),
        (" >\tquoted\nlazy\n---\n", []),
        ("-\t>\tquoted\n\tlazy\n\t---\n", []),
        ("> - a\n>\tb\nlazy\n---\n", []),
        # With a second tab it is code, which takes no lazy line.
        (">\t\tcode\nlazy\n---\n", ["lazy"]),
    ],
)
def test_a_tab_after_a_quote_marker_is_as_wide_as_where_it_stands(
    text: str, expected: list[str]
) -> None:
    assert [h.text for h in build_outline(text, "markdown")] == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("- item one\n  ---\n", [(2, "item one")]),
        ("- item one\n  more\n  ===\n", [(1, "item one more")]),
        ("1. a\n   - b\n     c\n     ---\n", [(2, "b c")]),
        ("- # In a list\n- ## Second\n", [(1, "In a list"), (2, "Second")]),
        ("| a | b |\n---\n", [(2, "| a | b |")]),
        ("text\n2. item\n---\n", [(2, "text 2. item")]),
        ("text\n    indented\n===\n", [(1, "text indented")]),
    ],
)
def test_setext_and_atx_headings_as_commonmark_reads_them(
    text: str, expected: list[tuple[int, str]]
) -> None:
    assert [(h.level, h.text) for h in build_outline(text, "markdown")] == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        # A paragraph of link reference definitions only has no content to make a heading of:
        # the underline is a thematic break, or text.
        ("[docs]: https://example.com\n---\n", []),
        ("[docs]: https://example.com\n===\n", []),
        ('[a]: /u "Title"\n[b]: <v w>\n---\n', []),
        ('[a]:\n/u\n"Title over\nlines"\n---\n', []),
        # league/commonmark unescapes a title before it looks for the closing quote.
        ('[a]: /u "t\\"\n---\n', []),
        ('[a]: /u "t&quot;\n---\n', []),
        # The lines after the definitions are the heading's text.
        ("[docs]: https://example.com\nRead me\n---\n", [(2, "Read me")]),
        # These are no definitions.
        ('[a]: /u "t" more\n---\n', [(2, '[a]: /u "t" more')]),
        ("Intro\n[docs]: https://example.com\n---\n", [(2, "Intro [docs]: https://example.com")]),
        ("[ ]: /u\n---\n", [(2, "[ ]: /u")]),
        # Without content the paragraph lets any list item start, and gives no table header.
        ("[a]: /u\n2. x\n---\n", []),
        ("[a]: /u\n|---|\n---\n", [(2, "|---|")]),
    ],
)
def test_link_reference_definitions_are_no_setext_headings_text(
    text: str, expected: list[tuple[int, str]]
) -> None:
    assert [(h.level, h.text) for h in build_outline(text, "markdown")] == expected


def test_setext_heading_after_link_reference_definitions_starts_at_its_text() -> None:
    text = "Intro\n\n[docs]: https://example.com\nRead me\n---\nbody\n"
    [heading] = build_outline(text, "markdown")
    assert text[heading.offset : heading.offset + heading.heading_length] == "Read me\n---"
    # Before BookStack 26.12 only content keeps an item numbered other than 1 from starting
    # below it; from 26.12 (league/commonmark 2.10.9) definitions do too.
    assert continued_block("- [b]: /v", "  2. x") == "list"
    rules = Features.from_version("26.09.3").markdown
    assert continued_block("- [b]: /v", "  2. x", rules=rules) == "list"
    rules = Features.from_version("26.12").markdown
    assert continued_block("- [b]: /v", "  2. x", rules=rules) is None
    assert continued_block("- [b]: /v", "  1. x", rules=rules) == "list"
    assert continued_block("- text", "  2. x") is None


@pytest.mark.parametrize(
    ("text", "by_version"),
    [
        # From league/commonmark 2.10.5 (BookStack 26.09.3) a title in parentheses holds no
        # unescaped "(": the line is no definition, and the underline makes it a heading.
        ("[a]: /u (t(x)\n===\n", ([], ["[a]: /u (t(x)"], ["[a]: /u (t(x)"])),
        ("[a]: /u (t\\(x)\n===\n", ([], [], [])),
        # From 2.10.8 (BookStack 26.12) other text after the destination makes the line no
        # definition; before, another definition may start there.
        ("[a]: /u [b]: /v\n===\n", ([], [], ["[a]: /u [b]: /v"])),
        # From 2.10.9 (BookStack 26.12) a paragraph of definitions only keeps list items that
        # are empty or numbered other than 1 from interrupting it, as one with content does.
        ("[a]: /u\n2. x\n===\n", ([], [], ["2. x"])),
        ("[a]: /u\n- \n===\n", ([], [], ["-"])),
        ("- [a]: /u\n  2. x\n  ===\n", ([], [], ["2. x"])),
        # ... and an item numbered "01" may interrupt a paragraph, as one numbered "1" may.
        ("text\n01. x\n===\n", (["text 01. x"], ["text 01. x"], [])),
        ("text\n1. x\n===\n", ([], [], [])),
    ],
)
def test_link_reference_definitions_and_items_after_them_follow_the_versions_rules(
    text: str, by_version: tuple[list[str], list[str], list[str]]
) -> None:
    for version, expected in zip(("26.09.2", "26.09.3", "26.12"), by_version, strict=True):
        outline = build_outline(text, "markdown", rules=Features.from_version(version).markdown)
        assert [h.text for h in outline] == expected, version


_DATA_URI = "data:image/png;base64," + "A" * 8170  # 8,192 bytes


@pytest.mark.parametrize(
    ("text", "before", "from_26_12"),
    [
        # Before BookStack 26.12 PHP's regex engine gives up on a title of 6,144 bytes or more
        # on a line, an escape counting once, and on a destination in angle brackets of 8,192:
        # the definition ends there, and its line is the text of the paragraph.
        ('[a]: /u "' + "x" * 6143 + '"\n---\n', [], []),
        ('[a]: /u "' + "x" * 6144 + '"\n---\n', ['[a]: /u "' + "x" * 6144 + '"\n---'], []),
        ('[a]: /u "' + '\\"' * 6143 + '"\n---\n', [], []),
        (
            "[a]: /u\n'" + "é" * 3072 + "'\nText\n---\n",
            ["'" + "é" * 3072 + "'\nText\n---"],
            ["Text\n---"],
        ),
        ("[logo]: <" + _DATA_URI[:-1] + ">\nIntro\n---\n", ["Intro\n---"], ["Intro\n---"]),
        (
            "[logo]: <" + _DATA_URI + ">\nIntro\n---\n",
            ["[logo]: <" + _DATA_URI + ">\nIntro\n---"],
            ["Intro\n---"],
        ),
    ],
    ids=["title-6143", "title-6144", "escapes", "title-bytes", "destination-8191", "destination"],
)
def test_long_link_reference_definition_ends_where_php_gives_up_before_26_12(
    text: str, before: list[str], from_26_12: list[str]
) -> None:
    for version, expected in (("26.05", before), ("26.09.3", before), ("26.12", from_26_12)):
        outline = build_outline(text, "markdown", rules=Features.from_version(version).markdown)
        assert [text[h.offset : h.offset + h.heading_length] for h in outline] == expected, version


@pytest.mark.parametrize(
    ("start", "unit", "end"),
    [
        ("", "[a]: /u\n", ""),  # many definitions
        ("", "[a]: /u ", ""),  # many on one line
        ('[a]: /u "', 't\\" ', ""),  # a long title, escaped quotes in it
        ("[", "a\n", "]: /u\n"),  # a label over many lines
        ("[a]: ", "x\\(", "\n"),  # a long destination, escaped parentheses in it
        ("[a]: <", "x\\>", "\n"),  # an angle bracket that never closes
        ("[a]: /u (", "t\\(", ")\n"),  # a long title in parentheses
    ],
)
@pytest.mark.parametrize("version", ["26.05", "26.12"])
def test_link_reference_definitions_are_read_in_linear_time(
    start: str, unit: str, end: str, version: str
) -> None:
    def page(count: int) -> str:
        return f"{start}{unit * count}{end}\n---\n"

    rules = Features.from_version(version).markdown
    assert_linear(
        page,
        lambda text: build_outline(text, "markdown", rules=rules),
        size=100,
        max_size=200_000,
        base_seconds=0.02,
    )


def test_setext_heading_inside_a_list_item_starts_at_the_items_line() -> None:
    text = "Intro\n\n- item one\n  ---\n"
    [heading] = build_outline(text, "markdown")
    assert heading.offset == text.index("- item one")


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("-\n\n  ```\n# Hidden\n", []),  # the empty item ends at the blank line
        ("-\n  # In the item\n", ["In the item"]),
        ("-     code\n# After\n", ["After"]),
        ("-\tlist x\n\t# Tabbed\n", ["Tabbed"]),
        ("- a\n  ```\n \n  # code\n  ```\n# After\n", ["After"]),
    ],
)
def test_list_item_content_columns(text: str, expected: list[str]) -> None:
    assert [h.text for h in build_outline(text, "markdown")] == expected


def test_table_header_ends_a_paragraph_and_hides_its_rows() -> None:
    text = "intro\nName | Value\n--- | ---\nx | y\n===\n# Next\n"
    assert [h.text for h in build_outline(text, "markdown")] == ["Next"]


def test_table_before_an_html_block_follows_bookstack() -> None:
    # BookStack renders markdown with league/commonmark: the HTML block wins over the table
    # (markdown-it reads a table), so "# Next" stays inside the block.
    text = "<p>Name</p> | Value\n---|---\nx | y\n# Next\n"
    assert build_outline(text, "markdown") == []


_TABLE_LINES = [
    # Before BookStack 26.12 a table takes every line with a pipe in its container, whatever
    # block the line starts; from 26.12 a line that starts a block ends the table.
    ("x | y\n--- | ---\na | b\n# B | C\n", [], [], ["B | C"]),
    ("x | y\n--- | ---\na | b\n# B\n", ["B"], ["B"], ["B"]),
    ("- x | y\n  --- | ---\n  a | b\n  # In | item\n", [], [], ["In | item"]),
    ("x | y\n--- | ---\n```a | b\n# Hidden\n```\n# After\n", ["Hidden"], ["Hidden"], ["After"]),
    (
        "x | y\n--- | ---\n<div> | x\n# Hidden\n\n# After\n",
        ["Hidden", "After"],
        ["Hidden", "After"],
        ["After"],
    ),
    # Before 26.09.3 a line out of the table's list item goes on with it lazily; from
    # 26.09.3 it ends the item, and the table, so the underline makes it a heading.
    ("- x | y\n  --- | ---\nlazy\n---\n", [], ["lazy"], ["lazy"]),
    ("- x | y\n  --- | ---\n lazy | row\n---\n", [], ["lazy | row"], ["lazy | row"]),
    # Out of the item a lone tag is no lazy row from 26.09.3: it opens an HTML block.
    ("- x | y\n  --- | ---\n<span>\n# Hidden\n", ["Hidden"], [], []),
    (
        "# Intro\n\n- | a | b |\n  |---|---|\n<br>\n## Setup\ntext\n",
        ["Intro", "Setup"],
        ["Intro"],
        ["Intro"],
    ),
    # A table in a block quote ends the same way: from 26.09.3 at a line without a marker.
    (
        "# Intro\n\n> | a | b |\n> |---|---|\nNotes\n---\nbody\n",
        ["Intro"],
        ["Intro", "Notes"],
        ["Intro", "Notes"],
    ),
    ("> x | y\n> --- | ---\n> a | b\nTitle\n===\n", [], ["Title"], ["Title"]),
    ("- > x | y\n  > --- | ---\n  Title\n  ---\n", [], ["Title"], ["Title"]),
    ("> x | y\n> --- | ---\n<br>\n# Hidden\n", ["Hidden"], [], []),
    # A quote marker alone is a blank line in the quote: it ends the table.
    ("> x | y\n> --- | ---\n>\nTitle\n---\n", ["Title"], ["Title"], ["Title"]),
    # A line with fewer quote markers than the paragraph above goes on with it lazily, so the
    # delimiter row after it makes no table.
    (
        "# Intro\n\n> > Q: a | b\n> c | d\n> --- | ---\n<br>\n## Setup\n",
        ["Intro", "Setup"],
        ["Intro", "Setup"],
        ["Intro", "Setup"],
    ),
    ("> > x | y\n  > q | r\n>   --- | ---\n<span> | x\n  ===\n", [], [], []),
    # A table out of any block quote takes its rows without quote markers, also after a
    # table in a block quote.
    ("# T\n\n> a | b\n> --- | ---\n\na | b\n--- | ---\nx | y\n---\n", ["T"], ["T"], ["T"]),
]


@pytest.mark.parametrize(
    ("text", "tables", "expected"),
    [
        (text, tables, expected)
        for text, *by_rule in _TABLE_LINES
        for tables, expected in zip(("pipe", "contained", "no_block"), by_rule, strict=True)
    ],
)
def test_lines_after_a_table_go_on_with_it_as_the_version_reads_them(
    text: str, tables: TableRows, expected: list[str]
) -> None:
    assert [
        h.text for h in build_outline(text, "markdown", rules=MarkdownRules(tables))
    ] == expected


def test_fence_inside_a_list_item_ends_with_the_item() -> None:
    text = "- a\n  ```\n  # code\n# After\n"
    assert [h.text for h in build_outline(text, "markdown")] == ["After"]


def test_setext_underline_inside_code_fence_is_ignored() -> None:
    text = "```\nTitle\n=====\n```\n"
    assert build_outline(text, "markdown") == []


def test_code_span_in_heading_shows_its_content_as_it_is() -> None:
    outline = build_outline("# Using `List<T>` and `&amp;`\n\n## a<b>c</b>d\n", "markdown")
    assert [h.text for h in outline] == ["Using List<T> and &amp;", "acd"]
    assert find_section(outline, "List<T>") is outline[0]


@pytest.mark.parametrize(
    ("heading", "text"),
    [
        ("## Use `git push`", "Use git push"),
        # A code span ends at the next run of as many backticks, and loses one space at each
        # end; backticks without such a run are text.
        ("## `` a`b `` c", "a`b c"),
        ("## ` `` ` x", "`` x"),
        ("## `a b", "`a b"),
        ("## ``a`b`` c`", "a`b c`"),
        # A backslash escapes punctuation, not in a code span; other backslashes are text.
        ("## a \\* b \\<b> c \\\\ d \\q", "a * b <b> c \\ d \\q"),
        ("## \\`a` b`", "`a b"),
        ("## `a\\`b`", "a\\b`"),
        # Entities are decoded, named ones only with their semicolon, not in a code span.
        ("## caf&eacute; &#233; &#x41; &AMP; &copy &foo;", "café é A & &copy &foo;"),
        # A named one only when HTML5 knows its whole name, not just the start of it.
        ("## &copycat; &notit; &notin; &ampx;", "&copycat; &notit; \u2209 &ampx;"),
        # A numeric one stands for U+FFFD where there is no such character; one XML does not
        # allow does not show.
        ("## a &#0; b &#1;&#xFFFE; c &#128;", "a \ufffd b c \x80"),
        ("## \\&amp; &amp;amp; `&amp;`", "&amp; &amp; &amp;"),
        # What starts first wins: a code span, an autolink or raw HTML.
        ("## <https://e.x/`a`> t", "https://e.x/`a` t"),
        ('## <span title="`">y</span> `z`', "y z"),
        ("## `<b>` <b>x</b>", "<b> x"),
        ("Title `a\nb` c\n---", "Title a b c"),
        # A code span keeps its spaces, which BookStack shows as they are, a no-break space
        # as a space; other runs of whitespace show as one space.
        ("## `a  b`", "a  b"),
        ("## x  `a\tb`  y", "x a\tb y"),
        ("## `a\u00a0\u00a0b`", "a  b"),
        # Other spaces show as they are, at the ends too: only ASCII whitespace and no-break
        # spaces are trimmed.
        ("## \u2003a\u2002\u2002b&emsp; \u3000", "\u2003a\u2002\u2002b\u2003 \u3000"),
        ("## &nbsp; a\u00a0\t\u00a0b &nbsp;", "a b"),
        ("`a  \nb`\n===", "a   b"),
        # A backslash at the end of a line is a hard break; before spaces, it is text.
        ("Step 1\\\nInstall\n===", "Step 1 Install"),
        ("Step 1 \\ \nInstall\n===", "Step 1 \\ Install"),
        ("Step 1 \\\t\nInstall\n===", "Step 1 \\ Install"),
    ],
)
def test_heading_text_reads_code_spans_escapes_and_entities_as_bookstack_shows_them(
    heading: str, text: str
) -> None:
    outline = build_outline(heading + "\n", "markdown")
    assert [h.text for h in outline] == [text]
    assert find_section(outline, text) is outline[0]


@pytest.mark.parametrize(
    ("heading", "text"),
    [
        # An autolink shows its address; a "<" that starts no raw HTML is text.
        ("## Go <https://e.x> now", "Go https://e.x now"),
        ("## Mail <a@b.co> or <mailto:a@b.co>", "Mail a@b.co or mailto:a@b.co"),
        ("## u <http://a?b&amp;c> v", "u http://a?b&amp;c v"),
        ("## 1 < 2 > 0", "1 < 2 > 0"),
        ("## Map<String, Integer>", "Map<String, Integer>"),
        ("## <1a> <a_b> <a:b>", "<1a> <a_b> <a:b>"),
        ("## a <!x b <? c <!-- d", "a <!x b <? c <!-- d"),
        ("## a <!1> b <! c> d <!X>", "a <!1> b <! c> d"),
        # Raw HTML is not shown: tags, comments, processing instructions, declarations and
        # CDATA sections, each to its end.
        ("## a<b>c</b>d <br/> <a href='x' title=\"<b>\">e</a>", "acd e"),
        ("## c <!-- <b> --> d <?pi?> e <!DOCTYPE x> f <![CDATA[g]]> h", "c d e f h"),
        ("## <!-->a <!---> b", "a b"),
        ("Title <span\nclass=x> z\n---", "Title z"),
        # A browser ends a processing instruction or CDATA section at its first ">".
        ("## a <? x > b ?> c <![CDATA[ y > z ]]>", "a b ?> c z ]]>"),
        # What follows is HTML, whose references libxml2 decodes: HTML 4's named ones only.
        ("## a <? x > &copy; &lang; &check; ?>", "a \u00a9 \u2329 &check; ?>"),
    ],
)
def test_heading_text_is_the_text_bookstack_shows(heading: str, text: str) -> None:
    outline = build_outline(heading + "\n", "markdown")
    assert [h.text for h in outline] == [text]
    assert find_section(outline, text) is outline[0]


@pytest.mark.parametrize(
    ("version", "text"), [("26.05.5", "A <B>x</B> <b CLASS=y>z"), ("26.09", "A x z")]
)
def test_raw_html_names_upper_case_letters_from_26_09(version: str, text: str) -> None:
    # Before league/commonmark 2.10.3 (BookStack 26.09) raw HTML in a line of text names its
    # tag and attributes in lower case only.
    rules = Features.from_version(version).markdown
    outline = build_outline("## A <B>x</B> <b CLASS=y>z</b>\n", "markdown", rules=rules)
    assert [h.text for h in outline] == [text]


@pytest.mark.parametrize(
    ("version", "text"), [("26.09.3", "a b c d"), ("26.12", "a\ufffdb c\ufffdd")]
)
def test_decimal_reference_of_zeros_is_a_space_before_26_12(version: str, text: str) -> None:
    # Before league/commonmark 2.10.9 (BookStack 26.12) "&#00;" stands for NUL, which libxml2
    # reads as a space in a run of text. "&#0;" and "&#x00;" stand for U+FFFD.
    rules = Features.from_version(version).markdown
    outline = build_outline("## a&#00;b c&#000;d\n", "markdown", rules=rules)
    assert [h.text for h in outline] == [text]


@pytest.mark.parametrize(
    ("version", "text"),
    [("26.09.3", "a \ufffd b c"), ("26.12", "a \U00030000 b \ufffd c")],
)
def test_numeric_reference_names_any_character_from_26_12(version: str, text: str) -> None:
    # Before league/commonmark 2.10.9 (BookStack 26.12) one past U+2FFFF stands for U+FFFD,
    # and one for a surrogate is written out as bytes that are no UTF-8, which libxml2 drops.
    rules = Features.from_version(version).markdown
    outline = build_outline("## a &#x30000; b &#xD800; c\n", "markdown", rules=rules)
    assert [h.text for h in outline] == [text]


@pytest.mark.parametrize(
    "unit",
    [
        "<",
        "<!--",
        "<?",
        "<![CDATA[",
        "<!x",
        "<a b='",
        '<a b="',
        "<a b ",
        "<http://x",
        "<a@b",
        "<? > ",
        "\\<",
        "`",
        "``",
        "` ",
        "`a``",
        "\\`",
        "&amp;",
        "&#",
        "&a",
    ],
)
def test_heading_text_with_many_openers_of_raw_html_is_read_in_linear_time(unit: str) -> None:
    def page(count: int) -> str:
        return f"## {unit * count}x\n{unit * count}\n---\n## {unit * count}?>-->]]>\n"

    assert_linear(page, lambda text: build_outline(text, "markdown"), size=1000, max_size=200_000)


API = (
    "# API\n## GET /books\n### Example\nget\n### Notes\n"
    "## POST /books\n### Example\npost\n### Notes\n"
)


def test_repeated_heading_is_ambiguous_and_lists_paths() -> None:
    with pytest.raises(SectionAmbiguous) as err:
        find_section(build_outline(API, "markdown"), "example")
    assert err.value.candidates == ["API > GET /books > Example", "API > POST /books > Example"]
    assert "' > '" in str(err.value)


@pytest.mark.parametrize(
    "path", ["POST /books > Example", "api>post /books>example", "API > POST /books > Example"]
)
def test_repeated_heading_is_found_by_its_path(path: str) -> None:
    outline = build_outline(API, "markdown")
    heading = find_section(outline, path)
    assert API[heading.offset :].startswith("### Example\npost")


def test_path_matching_several_headings_is_ambiguous() -> None:
    text = "# A\n## B\n### C\n# D\n## B\n### C\n"
    with pytest.raises(SectionAmbiguous) as err:
        find_section(build_outline(text, "markdown"), "B > C")
    assert err.value.candidates == ["A > B > C", "D > B > C"]


def test_unknown_path_falls_back_to_not_found() -> None:
    with pytest.raises(SectionNotFound):
        find_section(build_outline(API, "markdown"), "PUT /books > Example")


def test_heading_text_with_the_separator_matches_exactly() -> None:
    outline = build_outline("# a > b\n## c\n", "markdown")
    assert find_section(outline, "a > b") is outline[0]
    assert find_section(outline, "a > b > c") is outline[1]


@pytest.mark.parametrize(
    "line",
    ["- {}x\n", "- {}x -\n", "* {}x\n", "- {}* * *\n"],
)
def test_outline_of_a_line_of_many_list_markers_is_built_in_linear_time(line: str) -> None:
    def page(markers: int) -> str:
        return line.format("- " * markers)

    assert build_outline(page(1000), "markdown") == []
    # Asking whether each nested item's line is a thematic break once took time in
    # proportion to the rest of the line: about 14 s for 20,000 markers. Copying the rest
    # of the line for each item only shows from tens of thousands of markers on: start at
    # 50 ms.
    assert_linear(
        page,
        lambda text: build_outline(text, "markdown"),
        size=1000,
        max_size=200_000,
        base_seconds=0.05,
    )


@pytest.mark.parametrize(
    "shape",
    [
        "{q}x | y\n{q}--- | ---\n{q}a | b\n{q}# B | C\nlazy | row\n",  # deep quotes
        "> x | y\n> --- | ---\n" + "> a | b\n{q}\n" * 4,  # rows with many markers
        "- {q}x | y\n  {q}--- | ---\n  {q}a | b\n  <br>\n",  # quotes in a list item
        "{q}x | y\n" + "> a | b\n" * 4 + "> --- | ---\n<br>\n",  # lazy quoted lines
        "- {q}x | y\n  {q}--- | ---\n{q}a | b\n| 5 | 6 |\n",  # quotes out of the item
    ],
)
@pytest.mark.parametrize("tables", ["pipe", "contained", "no_block"])
def test_outline_of_a_table_in_many_block_quotes_is_built_in_linear_time(
    shape: str, tables: TableRows
) -> None:
    def page(markers: int) -> str:
        return shape.format(q="> " * markers)

    assert_linear(
        page,
        lambda text: build_outline(text, "markdown", rules=MarkdownRules(tables)),
        size=1000,
        max_size=200_000,
    )
    assert_linear(
        page,
        lambda text: continued_block(text, "| 1 | 2 |\n", rules=MarkdownRules(tables)),
        size=1000,
        max_size=200_000,
    )


@pytest.mark.parametrize(
    ("text", "before", "from_26_12"),
    [
        # Only an item numbered 1 interrupts a paragraph: before BookStack 26.12 only a
        # literal "1", from 26.12 also one with leading zeros.
        ("Para\n01. item\n---\n", ["Para 01. item"], []),
        ("Para\n001) item\n---\n", ["Para 001) item"], []),
        ("Para\n1. item\n---\n", [], []),
        ("Para\n2. item\n---\n", ["Para 2. item"], ["Para 2. item"]),
    ],
)
def test_item_numbered_one_with_leading_zeros_interrupts_a_paragraph_from_26_12(
    text: str, before: list[str], from_26_12: list[str]
) -> None:
    assert [h.text for h in build_outline(text, "markdown")] == before
    rules = MarkdownRules("no_block", padded_one=True)
    assert [h.text for h in build_outline(text, "markdown", rules=rules)] == from_26_12


@pytest.mark.parametrize("following", ["", "\n", " \n\t\n"])
def test_blank_text_continues_nothing(following: str) -> None:
    assert continued_block("- a\n- b", following) is None


@pytest.mark.parametrize(
    ("text", "headings"),
    [
        ("-\t# H\n", ["H"]),
        ("- -\t# H\n", ["H"]),
        # Past a list marker and a tab wider than four columns, the item holds indented
        # code: one column of the tab is the item's, the rest of it indents the code.
        ("-\t\t# H\n", []),
        ("- -\t\t# H\n", []),
        ("- -  \t# H\n", []),
    ],
)
def test_tab_after_a_list_marker(text: str, headings: list[str]) -> None:
    assert [h.text for h in build_outline(text, "markdown")] == headings


def test_a_tab_only_partly_skipped_after_a_list_marker_is_not_read_as_a_second_item() -> None:
    # One column of the tab belongs to the item and the rest indents code: the scan goes
    # on after the marker instead of reading the same marker again as a nested list.
    assert _scan_markdown("-\t\tx\n")[1].items == ((2, "-"),)
    assert continued_block("1)\t\tx", "    - c") == "list"


@pytest.mark.parametrize(
    ("text", "headings"),
    [
        # A tab at column 2 reaches column 4: two columns into the item's content, too few
        # to make code of the heading (league/commonmark renders it inside the item).
        ("- a\n  \t# T\n", [("T", ((2, None),))]),
        ("* s\n  \t- b\n    # C\n", [("C", ((2, None),))]),
        ("1. a\n   \t# T\n", [("T", ((3, None),))]),
        ("- a\n\n\t# T\n", [("T", ((2, None),))]),
        # At the top level the same tab makes code.
        ("a\n\n\t# T\n", []),
    ],
)
def test_a_tab_in_a_list_items_content_is_as_wide_as_where_it_stands(
    text: str, headings: list[tuple[str, tuple[tuple[int, int | None], ...]]]
) -> None:
    assert [(h.text, h.list_items) for h in build_outline(text, "markdown")] == headings


@pytest.mark.parametrize("unit", ["-\t", "- \t", "-  \t", "1.\t", "  \t"])
def test_outline_of_lines_of_list_markers_and_tabs_is_built_in_linear_time(unit: str) -> None:
    def page(count: int) -> str:
        return f"{unit * count}x\n- a\n  {unit * count}# H\n"

    assert_linear(page, lambda text: build_outline(text, "markdown"), size=1000, max_size=200_000)


@pytest.mark.parametrize("unit", [">\t", "> \t", " >\t", "- >\t", "> - ", ">"])
def test_outline_of_lines_of_quote_markers_is_built_in_linear_time(unit: str) -> None:
    def page(count: int) -> str:
        quotes = unit * count
        return f"{quotes}x\nlazy\n{quotes}```\n> a\n{quotes}# H\n{quotes}\n" + "lazy\n" * count

    assert_linear(page, lambda text: build_outline(text, "markdown"), size=1000, max_size=200_000)


@pytest.mark.parametrize(
    ("text", "before_26_09_3", "from_26_09_3"),
    [
        # Before league/commonmark 2.10.5 (BookStack 26.09.3) an item with at most one
        # character after its marker and gap counts as blank: its content starts one column
        # past the marker, not past the gap. From 2.10.5 the gap counts.
        ("-  x\n  # H\n", [(1, "H", ((2, None),))], [(1, "H", ())]),
        ("-\tx\n  # H\n", [(1, "H", ((2, None),))], [(1, "H", ())]),
        ("- \tx\n  # H\n", [(1, "H", ((2, None),))], [(1, "H", ())]),
        ("1.  x\n   # H\n", [(1, "H", ((3, None),))], [(1, "H", ())]),
        ("-\tt\n  ===\n", [(1, "t", ((2, None),))], []),
        ("-  x\n    # H\n", [(1, "H", ((2, None),))], [(1, "H", ((3, None),))]),
        # With more than one character, including a space after it, the gap counts.
        ("-  xy\n  # H\n", [(1, "H", ())], [(1, "H", ())]),
        ("-  x \n  # H\n", [(1, "H", ())], [(1, "H", ())]),
        ("-\txy\n  # H\n", [(1, "H", ())], [(1, "H", ())]),
        # A blank item has its content one column past the marker in every version.
        ("-  \n  # H\n", [(1, "H", ((2, None),))], [(1, "H", ((2, None),))]),
    ],
)
@pytest.mark.parametrize("version", ["26.05", "26.09.2", "26.09.3", "26.12"])
def test_an_item_with_one_character_has_its_content_one_column_past_the_marker_before_26_09_3(
    text: str,
    before_26_09_3: list[tuple[int, str, tuple[tuple[int, int | None], ...]]],
    from_26_09_3: list[tuple[int, str, tuple[tuple[int, int | None], ...]]],
    version: str,
) -> None:
    rules = Features.from_version(version).markdown
    headings = from_26_09_3 if parse_version(version) >= (26, 9, 3) else before_26_09_3
    outline = build_outline(text, "markdown", rules=rules)
    assert [(h.level, h.text, h.list_items) for h in outline] == headings


@pytest.mark.parametrize(
    ("text", "before_26_09", "from_26_09"),
    [
        # Before BookStack 26.09 (league/commonmark 2.10.2) a table's header may have fewer
        # cells than its delimiter row, but its paragraph must hold a pipe; from 26.09 the
        # header has as many cells as the delimiter row, pipe or not.
        ("Item | Cost\n---|---|---\nTea | 2\n---\n", [], ["Item | Cost ---|---|--- Tea | 2"]),
        ("text\n|---|\n===\n", ["text |---|"], []),
        ("a | b\nhead\n|---|\n===\n", [], []),
        ("a | b\n|---|\nrow\n===\n", ["a | b |---| row"], ["a | b |---| row"]),
        ("[x]: /u\na|b\n-|-|-\n===\n", [], ["a|b -|-|-"]),
        # A pipe in a link reference definition before the header does not count.
        ('[x]: /u "a|b"\nc\n-|-|-\n===\n', ["c -|-|-"], ["c -|-|-"]),
        ("- a\n  b|c\n  -|-|-\n  ===\n", [], ["a b|c -|-|-"]),
    ],
)
@pytest.mark.parametrize("version", ["26.05", "26.05.5", "26.09", "26.12"])
def test_table_header_follows_the_versions_rule(
    text: str, before_26_09: list[str], from_26_09: list[str], version: str
) -> None:
    rules = Features.from_version(version).markdown
    headings = from_26_09 if parse_version(version) >= (26, 9, 0) else before_26_09
    assert [h.text for h in build_outline(text, "markdown", rules=rules)] == headings


def test_a_fence_in_a_list_item_closes_on_a_tab_that_stays_within_three_columns() -> None:
    text = "- a\n  ```\n  \t```\n  # After\n"
    assert [h.text for h in build_outline(text, "markdown")] == ["After"]
    assert continued_block("- a\n  ```\n  \t```", "- b") == "list"


@pytest.mark.parametrize(
    ("line", "kind"),
    [
        # Three or more of one mark, with only spaces and tabs between and around them.
        ("---", "break"),
        ("***", "break"),
        ("___", "break"),
        ("- - -", "break"),
        ("_ _ _", "break"),
        ("-\t-\t-", "break"),
        ("--- \t", "break"),
        ("-------", "break"),
        ("   ***", "break"),
        ("    ***", "code"),  # four spaces make indented code
        ("\t---", "code"),
        # Two marks are not enough, and the marks may not be mixed.
        ("- -", "list"),
        ("* *", "list"),
        ("--", None),
        ("**", None),
        ("_ _", None),
        ("-*-", None),
        ("- * -", "list"),
        ("_*_", None),
        ("---x", None),
        ("--- x", None),
    ],
)
def test_thematic_break(line: str, kind: str | None) -> None:
    assert _block_start(line, interrupts=False, paragraph=False, lazy=False) == kind
    # The same, read from an offset as for an item nested on the line.
    nested = _block_start("- " + line, interrupts=False, paragraph=False, lazy=False, at=2)
    assert nested == kind
