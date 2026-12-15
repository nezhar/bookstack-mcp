import pytest

from bookstack_mcp.editing.append import insert, plain_text_to_html, prepare_content
from bookstack_mcp.editing.errors import InvalidArgument, SectionNotFound
from bookstack_mcp.editing.outline import MarkdownRules, TableRows, build_outline

MD = """\
# Title

intro

## Setup

setup text

### Details

details

## Usage

usage
"""


def test_end_of_markdown_page_steps_back_over_trailing_whitespace() -> None:
    assert insert(MD, "new", "markdown").endswith("usage\n\nnew\n")


def test_end_of_empty_page() -> None:
    assert insert("", "new", "markdown") == "new"
    assert insert("\n\n", "new", "html") == "<p>new</p>\n\n"


def test_section_end_includes_subsections() -> None:
    out = insert(MD, "added", "markdown", position="section_end", section="Setup")
    assert "details\n\nadded\n\n## Usage" in out


def test_section_end_of_last_section() -> None:
    out = insert(MD, "added", "markdown", position="section_end", section="usage")
    assert out.endswith("usage\n\nadded\n")


def test_section_end_of_empty_section_stays_after_heading() -> None:
    text = "## A\n\n## B\nb\n"
    out = insert(text, "x", "markdown", position="section_end", section="A")
    assert out == "## A\n\nx\n\n## B\nb\n"


def test_after_heading_markdown() -> None:
    out = insert(MD, "first", "markdown", position="after_heading", section="Setup")
    assert "## Setup\n\nfirst\n\nsetup text" in out


def test_after_heading_on_last_line_and_crlf() -> None:
    assert insert("# T", "x", "markdown", position="after_heading", section="T") == "# T\n\nx"
    out = insert("# T\r\nbody", "x", "markdown", position="after_heading", section="T")
    assert out == "# T\n\nx\n\nbody"


def test_after_heading_with_bare_carriage_returns() -> None:
    out = insert("# T\rbody\r", "x", "markdown", position="after_heading", section="T")
    assert out == "# T\n\nx\n\nbody\r"
    out = insert("# T\r\rbody", "x", "markdown", position="after_heading", section="T")
    assert out == "# T\n\nx\r\rbody"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("# H\nPara\n", "# H\n\nNew text\n\nPara\n"),
        ("# H\n## Sub\n", "# H\n\nNew text\n\n## Sub\n"),
        ("# H\n\nPara\n", "# H\n\nNew text\n\nPara\n"),
        ("# H  \n  \nPara", "# H  \n\nNew text\n  \nPara"),
        ("# H\n\n", "# H\n\nNew text\n\n"),
    ],
)
def test_after_heading_markdown_keeps_the_next_block_apart(text: str, expected: str) -> None:
    out = insert(text, "New text", "markdown", position="after_heading", section="H")
    assert out == expected


def test_after_heading_html_without_line_break() -> None:
    out = insert("<h2>H</h2><p>P</p>", "<p>New</p>", "html", position="after_heading", section="H")
    assert out == "<h2>H</h2>\n<p>New</p>\n<p>P</p>"


HTML = '<h2 id="a">Setup</h2>\n<p>one</p>\n<h3>Sub</h3><p>two</p>\n<h2>Usage</h2><p>u</p>'


def test_after_heading_html_goes_after_closing_tag() -> None:
    out = insert(HTML, "<p>x</p>", "html", position="after_heading", section="Setup")
    assert out.startswith('<h2 id="a">Setup</h2>\n<p>x</p>\n<p>one</p>')


def test_section_end_html() -> None:
    out = insert(HTML, "<p>x</p>", "html", position="section_end", section="Setup")
    assert "<p>two</p>\n<p>x</p>\n<h2>Usage</h2>" in out


@pytest.mark.parametrize(
    ("wrapper", "close"),
    [("<div>", "</div>"), ('<section class="x">\n  <div id="b">\n', "</div></section>")],
)
def test_section_end_html_stays_out_of_the_next_sections_wrapper(wrapper: str, close: str) -> None:
    html = f"<div><h2>A</h2><p>a</p></div>\n{wrapper}<h2>B</h2><p>b</p>{close}"
    out = insert(html, "<p>x</p>", "html", position="section_end", section="A")
    assert out == f"<div><h2>A</h2><p>a</p></div>\n<p>x</p>\n{wrapper}<h2>B</h2><p>b</p>{close}"


def test_section_end_html_keeps_a_void_element_before_the_next_heading() -> None:
    html = "<h2>A</h2><p>a</p><hr>\n<h2>B</h2>"
    out = insert(html, "<p>x</p>", "html", position="section_end", section="A")
    assert out == "<h2>A</h2><p>a</p><hr>\n<p>x</p>\n<h2>B</h2>"


def test_section_end_html_of_an_empty_section_in_a_wrapper() -> None:
    html = "<h2>A</h2><div><h2>B</h2></div>"
    out = insert(html, "<p>x</p>", "html", position="section_end", section="A")
    assert out == "<h2>A</h2>\n<p>x</p><div><h2>B</h2></div>"


def test_plain_text_is_wrapped_for_html_page() -> None:
    out = insert("<p>a</p>", "Tom & Jerry <3\n\n  second\n  line  \n\n\n", "html")
    assert out == "<p>a</p>\n<p>Tom &amp; Jerry &lt;3</p>\n<p>second\n  line</p>"


def test_html_content_is_inserted_as_is() -> None:
    assert insert("<p>a</p>", "<ul><li>x</li></ul>", "html") == "<p>a</p>\n<ul><li>x</li></ul>"


@pytest.mark.parametrize(
    ("tail", "expected"),
    [
        ("", "<p>" + "x&lt;b " * 999 + "x&lt;b</p>"),  # tags that never close
        ("<!-- note", "x<b " * 1000 + "<!-- note"),  # a comment is HTML
    ],
)
def test_html_content_is_told_from_plain_text_in_linear_time(tail: str, expected: str) -> None:
    from .growth import assert_linear

    def content(count: int) -> str:
        return "x<b " * count + tail

    assert prepare_content(content(1000), "html") == expected
    assert_linear(
        content, lambda text: prepare_content(text, "html"), size=1000, max_size=1_000_000
    )


def test_markdown_content_is_not_wrapped() -> None:
    assert prepare_content("a < b", "markdown") == "a < b"
    assert plain_text_to_html("a\r\n\r\nb") == "<p>a</p>\n<p>b</p>"


def test_custom_separator() -> None:
    assert insert("a", "b", "markdown", separator="\n---\n") == "a\n---\nb"


@pytest.mark.parametrize("position", ["section_end", "after_heading"])
@pytest.mark.parametrize("text", [MD, "# Only\n\nbody\n", "#\n\n# A\n"])
def test_blank_section_name_is_refused(text: str, position: str) -> None:
    with pytest.raises(InvalidArgument, match="section"):
        insert(text, "x", "markdown", position=position, section=" ")  # type: ignore[arg-type]


def test_unknown_section() -> None:
    with pytest.raises(SectionNotFound):
        insert(MD, "x", "markdown", position="section_end", section="Nope")


@pytest.mark.parametrize(
    ("content", "position", "section"),
    [
        ("  ", "end", None),
        ("x", "end", "Setup"),
        ("x", "section_end", None),
        ("x", "after_heading", ""),
        ("x", "middle", "Setup"),
    ],
)
def test_invalid_arguments(content: str, position: str, section: str | None) -> None:
    with pytest.raises(InvalidArgument):
        insert(MD, content, "markdown", position=position, section=section)  # type: ignore[arg-type]


@pytest.mark.parametrize("underline", ["=====", "-----"])
def test_after_heading_goes_below_a_setext_underline(underline: str) -> None:
    text = f"Intro\n{underline}\n\nBody text.\n"
    out = insert(text, "New para", "markdown", position="after_heading", section="Intro")
    assert out == f"Intro\n{underline}\n\nNew para\n\nBody text.\n"
    assert [h.text for h in build_outline(out, "markdown")] == ["Intro"]


@pytest.mark.parametrize(
    ("text", "section", "indent"),
    [
        ("#1 priority\n---\n\nBody text.\n", "#1 priority", ""),
        ("Line one\nLine two\n---\n\nBody text.\n", "Line one Line two", ""),
        ("- Item heading\n  ---\n\nBody text.\n", "Item heading", "  "),
    ],
)
def test_after_heading_goes_below_the_whole_setext_heading(
    text: str, section: str, indent: str
) -> None:
    out = insert(text, "New para", "markdown", position="after_heading", section=section)
    heading = text[: text.index("\n\nBody")]
    assert out == f"{heading}\n\n{indent}New para\n\nBody text.\n"
    assert [h.text for h in build_outline(out, "markdown")] == [section]


@pytest.mark.parametrize(
    "text",
    [
        "## A\nNext\n---\nbody\n",  # an empty section right above the setext heading
        "## A\n```\ncode\n```\nNext\n---\nbody\n",
        "## A\n<!-- note -->\nNext\n---\nbody\n",
    ],
)
def test_section_end_before_a_setext_heading_keeps_the_content_out_of_it(text: str) -> None:
    out = insert(text, "Added", "markdown", position="section_end", section="A")
    assert "Added\n\nNext\n---" in out
    assert [h.text for h in build_outline(out, "markdown")] == ["A", "Next"]


def test_section_end_of_empty_setext_section_stays_below_the_underline() -> None:
    out = insert("Intro\r\n=====\r\n", "x", "markdown", position="section_end", section="Intro")
    assert out == "Intro\r\n=====\n\nx\r\n"


def test_after_heading_skips_a_commented_out_copy_of_the_heading() -> None:
    html = "<!-- <h2>Setup</h2> -->\n<h2>Setup</h2>\n<p>Body</p>"
    out = insert(html, "<p>x</p>", "html", position="after_heading", section="Setup")
    assert out == "<!-- <h2>Setup</h2> -->\n<h2>Setup</h2>\n<p>x</p>\n<p>Body</p>"
    md = "<!--\n## Setup\n-->\n## Setup\nBody\n"
    out = insert(md, "x", "markdown", position="after_heading", section="Setup")
    assert out == "<!--\n## Setup\n-->\n## Setup\n\nx\n\nBody\n"


def test_after_heading_skips_a_closing_tag_inside_a_comment() -> None:
    html = "<h2>Setup<!-- </h2> --></h2><p>Body</p>"
    out = insert(html, "<p>x</p>", "html", position="after_heading", section="Setup")
    assert out == "<h2>Setup<!-- </h2> --></h2>\n<p>x</p>\n<p>Body</p>"


def test_after_heading_skips_a_heading_inside_a_pre_block() -> None:
    md = "<pre>\n# Setup\n</pre>\n\n# Setup\nBody\n"
    out = insert(md, "Added", "markdown", position="after_heading", section="Setup")
    assert out == "<pre>\n# Setup\n</pre>\n\n# Setup\n\nAdded\n\nBody\n"


def test_section_end_after_an_image_in_a_list_stays_in_its_section() -> None:
    md = '## Install\n1. Click Save\n<img src="a.png" alt="">\n## Configure\nConfigure body\n'
    out = insert(md, "Added", "markdown", position="section_end", section="Install")
    assert out.startswith(
        '## Install\n1. Click Save\n<img src="a.png" alt="">\n\nAdded\n## Configure'
    )


@pytest.mark.parametrize(
    ("text", "section", "expected"),
    [
        (
            "- ## Install\n\n  Existing instructions.\n",
            "Install",
            "- ## Install\n\n  New instructions.\n\n  Existing instructions.\n",
        ),
        (
            "1. ## Install\n   Existing.\n2. ## Usage\n",
            "Install",
            "1. ## Install\n\n   New instructions.\n\n   Existing.\n2. ## Usage\n",
        ),
        (
            "- outer\n  - ### Deep\n    Text.\n",
            "Deep",
            "- outer\n  - ### Deep\n\n    New instructions.\n\n    Text.\n",
        ),
        ("- Install\n  ---\n", "Install", "- Install\n  ---\n\n  New instructions.\n"),
        ("-\t## Install\n", "Install", "-\t## Install\n\n    New instructions.\n"),
        ("-  x\n  ## Install\n", "Install", "-  x\n  ## Install\n\n  New instructions.\n"),
        ("-\tx\n  ## Install\n", "Install", "-\tx\n  ## Install\n\n  New instructions.\n"),
        ("- a\n- ## Install\n", "Install", "- a\n- ## Install\n\n  New instructions.\n"),
    ],
)
# BookStack stores markdown trimmed: without a final line break, the last item is still open.
@pytest.mark.parametrize("final", ["\n", ""])
def test_after_heading_in_a_list_item_stays_in_the_item(
    text: str, section: str, expected: str, final: str
) -> None:
    text, expected = text.removesuffix("\n") + final, expected.removesuffix("\n") + final
    out = insert(text, "New instructions.", "markdown", position="after_heading", section=section)
    assert out == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (
            "1. ## Install\n   Existing.\n2. ## Usage\n   Run.\n",
            "1. ## Install\n   Existing.\n\n   New.\n   ```\n   <b>\n   ```\n"
            "2. ## Usage\n   Run.\n",
        ),
        # An empty section: right below the heading, in its item.
        (
            "1. ## Install\n2. ## Usage\n",
            "1. ## Install\n\n   New.\n   ```\n   <b>\n   ```\n2. ## Usage\n",
        ),
        # A nested list in the section: the content goes to the heading's item.
        (
            "- ## Install\n  - step\n    more\n- ## Usage\n",
            "- ## Install\n  - step\n    more\n\n  New.\n  ```\n  <b>\n  ```\n- ## Usage\n",
        ),
        # The section runs on after the list: the content follows it at the top level.
        (
            "- ## Install\n  Existing.\n\nAfter the list.\n# Next\n",
            "- ## Install\n  Existing.\n\nAfter the list.\n\nNew.\n```\n<b>\n```\n# Next\n",
        ),
        # ... also when it ends in an item of another list, indented like the heading's.
        (
            "- ## Install\n  text\n\nPara\n\n- other\n  continued\n",
            "- ## Install\n  text\n\nPara\n\n- other\n  continued\n\nNew.\n```\n<b>\n```\n",
        ),
        # A lazy continuation line keeps the item open.
        (
            "- ## Install\n  text\nlazy\n",
            "- ## Install\n  text\nlazy\n\n  New.\n  ```\n  <b>\n  ```\n",
        ),
        # The heading's item has closed, the item around it has not: the content goes there.
        (
            "1. a\n   1. ## Install\n      text\n\n   more a\n",
            "1. a\n   1. ## Install\n      text\n\n   more a\n\n   New.\n   ```\n   <b>\n   ```\n",
        ),
    ],
)
@pytest.mark.parametrize("final", ["\n", ""])
def test_section_end_in_a_list_item_stays_in_the_item(text: str, expected: str, final: str) -> None:
    text, expected = text.removesuffix("\n") + final, expected.removesuffix("\n") + final
    out = insert(text, "New.\n```\n<b>\n```", "markdown", position="section_end", section="Install")
    assert out == expected


@pytest.mark.parametrize(
    ("text", "section", "separator", "expected"),
    [
        # Text right below the heading: a blank line keeps it apart from the content.
        ("# H\nPara\n", "H", "\n", "# H\nNew text\n\nPara\n"),
        ("# H\r\nPara\r\n", "H", "\n", "# H\nNew text\n\nPara\r\n"),
        ("# H\nPara\n", "H", "\n---\n", "# H\n---\nNew text\n\nPara\n"),
        ("Intro\n===\nPara\n", "Intro", "\n", "Intro\n===\nNew text\n\nPara\n"),
        # A blank line below the heading already does.
        ("# H\n\nPara\n", "H", "\n", "# H\nNew text\n\nPara\n"),
        ("# H", "H", "\n", "# H\nNew text"),
        # Spaces and tabs before the separator's line break end the heading line.
        ("# H\nPara\n", "H", " \t\n", "# H \t\nNew text\n\nPara\n"),
        ("Intro\n===\nPara\n", "Intro", "  \r\n", "Intro\n===  \r\nNew text\n\nPara\n"),
    ],
)
def test_after_heading_markdown_keeps_a_blank_line_after_the_content(
    text: str, section: str, separator: str, expected: str
) -> None:
    out = insert(
        text, "New text", "markdown", position="after_heading", section=section, separator=separator
    )
    assert out == expected
    assert [h.text for h in build_outline(out, "markdown")] == [section]


@pytest.mark.parametrize("separator", ["", " ", "\t", " -- ", "x\n", " -- \n\n", "\u00a0\n"])
def test_after_heading_markdown_refuses_a_separator_not_starting_with_a_line_break(
    separator: str,
) -> None:
    with pytest.raises(InvalidArgument, match="line break"):
        insert(
            "# H\nPara\n",
            "x",
            "markdown",
            position="after_heading",
            section="H",
            separator=separator,
        )


def test_after_heading_html_takes_any_separator() -> None:
    html = "<h2>H</h2>\n<p>P</p>"
    out = insert(html, "<p>N</p>", "html", position="after_heading", section="H", separator="")
    assert out == "<h2>H</h2><p>N</p><p>P</p>"


TABLE = "| a | b |\n|---|---|\n| 1 | 2 |"
ITEM_TABLE = "- | a | b |\n  |---|---|\n  | 1 | 2 |"
WIDE_ITEM_TABLE = "123456789. | a | b |\n           |---|---|\n           | 1 | 2 |"


@pytest.mark.parametrize(
    ("text", "content", "expected"),
    [
        # An item of the list the page ends with: one line break keeps the list tight.
        ("- a\n- b", "- c", "- a\n- b\n- c"),
        ("1. a\n2. b\n", "3. c", "1. a\n2. b\n3. c\n"),
        ("1) a", "2) b", "1) a\n2) b"),
        ("- [ ] a", "- [ ] b", "- [ ] a\n- [ ] b"),
        ("Text\n- a", "- b", "Text\n- a\n- b"),
        ("- a\n  - b", "- c", "- a\n  - b\n- c"),  # back to the outer list
        ("- a", "  - b", "- a\n  - b"),  # a list nested in the last item
        ("1. a", "   - b", "1. a\n   - b"),
        ("- a\n  | x | y |\n  |---|---|", "- b", "- a\n  | x | y |\n  |---|---|\n- b"),
        # Rows of the table the page ends with.
        (TABLE, "| 3 | 4 |", TABLE + "\n| 3 | 4 |"),
        (TABLE + "\n", "| 3 | 4 |\n| 5 | 6 |", TABLE + "\n| 3 | 4 |\n| 5 | 6 |\n"),
        (TABLE, "| 3 | 4 |\n\n", TABLE + "\n| 3 | 4 |\n\n"),
        # A blank line otherwise: another kind of list, a table of its own, other text.
        ("- a\n- b", "* c", "- a\n- b\n\n* c"),
        ("1. a", "1) b", "1. a\n\n1) b"),
        ("- a", "2. b", "- a\n\n2. b"),
        (TABLE, "| x | y |\n|---|---|\n| 1 | 2 |", TABLE + "\n\n| x | y |\n|---|---|\n| 1 | 2 |"),
        (TABLE, "More text.", TABLE + "\n\nMore text."),
        ("Para", "- c", "Para\n\n- c"),
        ("Para | with a pipe", "| 3 |", "Para | with a pipe\n\n| 3 |"),
        ("- a", "Text", "- a\n\nText"),
        ("```\n- a", "- b", "```\n- a\n\n- b"),  # inside an open fence
        ("- a\n  <div>", "  - b", "- a\n  <div>\n\n  - b"),  # inside an open HTML block
        # Only an item numbered 1 may interrupt the paragraph of the last item.
        ("1. a", "   2. x", "1. a\n\n   2. x"),
        ("- a", "  2. x", "- a\n\n  2. x"),
        ("1. a", "   1. x", "1. a\n   1. x"),
        ("- a\n<!-- x", "- b", "- a\n<!-- x\n\n- b"),  # inside an open comment
        # Before BookStack 26.12, any line with a pipe would go on with the table: only rows
        # join it.
        (TABLE, "## Filters | Pipes\n\nText.", TABLE + "\n\n## Filters | Pipes\n\nText."),
        (TABLE, "- Pipe it: `ls | wc -l`", TABLE + "\n\n- Pipe it: `ls | wc -l`"),
        (TABLE, "> Tip: `a | b` works too.", TABLE + "\n\n> Tip: `a | b` works too."),
        (TABLE, "Run `ls | wc -l` to count.", TABLE + "\n\nRun `ls | wc -l` to count."),
        (TABLE, "3 | 4", TABLE + "\n\n3 | 4"),
        (TABLE, "| 3 | 4 |\nText", TABLE + "\n\n| 3 | 4 |\nText"),
        (TABLE, "| 3 | 4 |\n\n| 5 | 6 |", TABLE + "\n\n| 3 | 4 |\n\n| 5 | 6 |"),
        (
            "- a\n  | x | y |\n  |---|---|",
            "  - b | c",
            "- a\n  | x | y |\n  |---|---|\n\n  - b | c",
        ),
        # Before 26.09.3, a row out of the table's list item goes on with the table lazily,
        # unless it is indented code where it falls out.
        (ITEM_TABLE, "| 3 | 4 |", ITEM_TABLE + "\n| 3 | 4 |"),
        (ITEM_TABLE, "    | 3 | 4 |", ITEM_TABLE + "\n    | 3 | 4 |"),
        (WIDE_ITEM_TABLE, "   | 3 | 4 |", WIDE_ITEM_TABLE + "\n   | 3 | 4 |"),
        (WIDE_ITEM_TABLE, "    | 3 | 4 |", WIDE_ITEM_TABLE + "\n\n    | 3 | 4 |"),
    ],
)
def test_default_separator_joins_the_list_or_table_the_page_ends_with(
    text: str, content: str, expected: str
) -> None:
    assert insert(text, content, "markdown") == expected


@pytest.mark.parametrize(
    ("text", "content", "before_26_09", "from_26_09"),
    [
        # Before BookStack 26.09 only a paragraph holding a pipe gives a table its header,
        # which may have fewer cells than the delimiter row; from 26.09 the header has as
        # many cells as the delimiter row, pipe or not.
        ("| a |\n|---|", "| 5 |", True, True),
        ("a | b\nhead\n|---|", "| 5 |", True, True),
        ("head\n|---|", "| 5 |", False, True),
        ("- head\n  |---|", "  | 5 |", False, True),
        ("a | b\n|---|---|---|", "| 5 |", True, False),
        # A delimiter row in fewer block quotes than its paragraph goes on with it lazily.
        (">> x\n> a | b\n> --- | --- | ---", "| 5 | 6 |", False, False),
        (">> x\n> a | b\n> --- | ---", "| 5 | 6 |", False, False),
    ],
)
def test_default_separator_joins_a_table_by_the_versions_header_rule(
    text: str, content: str, before_26_09: bool, from_26_09: bool
) -> None:
    for matched_header, joined in ((False, before_26_09), (True, from_26_09)):
        separator = "\n" if joined else "\n\n"
        rules = MarkdownRules(matched_header=matched_header)
        assert insert(text, content, "markdown", rules=rules) == text + separator + content


ITEM_TABLE_END = "- a\n  | x | y |\n  |---|---|"


@pytest.mark.parametrize(
    ("text", "content", "joined"),
    [
        # A row in the table's container goes on with it in every version.
        (TABLE, "| 3 | 4 |", ("pipe", "contained", "no_block")),
        # Also after a table in a block quote, a table out of any quote takes rows without markers.
        (
            "> a | b\n> --- | ---\n\na | b\n--- | ---\nx | y",
            "| 3 | 4 |",
            ("pipe", "contained", "no_block"),
        ),
        # Out of the table's list item or block quote, only before BookStack 26.09.3 (lazily).
        (ITEM_TABLE, "| 3 | 4 |", ("pipe",)),
        ("> | a | b |\n> |---|---|", "| 3 | 4 |", ("pipe",)),
        # A quote marker takes one column of a tab after it: the rest is too narrow to make code.
        (">\t| a | b |\n>\t|---|---|", "| 3 | 4 |", ("pipe",)),
        # A quote marker out of the table's list item starts a new block quote, which ends
        # the table: the row goes on with the quote's paragraph, in no version.
        ("- > x | y\n  > --- | ---\n> q | r", "| 5 | 6 |", ()),
        # Indented by four, a row is indented code from 26.12, with or without a blank line.
        (TABLE, "    | 3 | 4 |", ("pipe", "contained")),
        # From 26.12 an item with a pipe ends the table and goes on with the list.
        (ITEM_TABLE_END, "  - b | c", ("no_block",)),
    ],
)
@pytest.mark.parametrize("tables", ["pipe", "contained", "no_block"])
def test_default_separator_follows_the_versions_table_rule(
    text: str, content: str, joined: tuple[TableRows, ...], tables: TableRows
) -> None:
    separator = "\n" if tables in joined else "\n\n"
    assert (
        insert(text, content, "markdown", rules=MarkdownRules(tables)) == text + separator + content
    )


@pytest.mark.parametrize(("padded_one", "separator"), [(False, "\n\n"), (True, "\n")])
def test_default_separator_for_an_item_numbered_01_follows_the_version(
    padded_one: bool, separator: str
) -> None:
    # Before BookStack 26.12 "01." cannot interrupt the paragraph of the item: it would
    # become text of "a".
    rules = MarkdownRules(padded_one=padded_one)
    assert insert("1. a", "   01. x", "markdown", rules=rules) == "1. a" + separator + "   01. x"


def test_section_after_a_table_follows_the_versions_table_rule() -> None:
    # From BookStack 26.12 "# B | C" is a heading; before, it is a row of the table.
    text = "x | y\n--- | ---\na | b\n# B | C\n"
    with pytest.raises(SectionNotFound):
        insert(text, "Text", "markdown", position="section_end", section="B | C")
    out = insert(
        text,
        "Text",
        "markdown",
        position="section_end",
        section="B | C",
        rules=MarkdownRules("no_block"),
    )
    assert out == text + "\nText\n"


@pytest.mark.parametrize(
    ("text", "before_26_09_3", "from_26_09_3"),
    [
        # Before BookStack 26.09.3 the heading is in the item: one character after the
        # marker puts the item's content one column past it.
        ("-  x\n  ## Install\n", "  New instructions.", "New instructions."),
        ("-\tx\n  ## Install\n", "  New instructions.", "New instructions."),
        ("-  xy\n   ## Install\n", "   New instructions.", "   New instructions."),
    ],
)
def test_after_heading_follows_the_versions_list_item_content_column(
    text: str, before_26_09_3: str, from_26_09_3: str
) -> None:
    for short_items, inserted in ((False, before_26_09_3), (True, from_26_09_3)):
        out = insert(
            text,
            "New instructions.",
            "markdown",
            position="after_heading",
            section="Install",
            rules=MarkdownRules(short_items=short_items),
        )
        assert out == text + "\n" + inserted + "\n"


def test_default_separator_joins_the_list_of_a_section_in_a_list_item() -> None:
    text = "- ## Install\n  - step\n- ## Usage\n"
    out = insert(text, "- new step", "markdown", position="section_end", section="Install")
    assert out == "- ## Install\n  - step\n  - new step\n- ## Usage\n"


def test_given_separator_is_kept_for_a_list_item() -> None:
    assert insert("- a\n- b", "- c", "markdown", separator="\n\n") == "- a\n- b\n\n- c"
    assert insert("<ul><li>a</li></ul>", "<li>b</li>", "html") == (
        "<ul><li>a</li></ul>\n<li>b</li>"
    )


@pytest.mark.parametrize(
    ("text", "content", "expected"),
    [
        # The content's last item goes on in the list right below the heading.
        ("## H\n- old", "- new", "## H\n\n- new\n- old"),
        ("## H\n1. old", "1. new", "## H\n\n1. new\n1. old"),
        # A blank line otherwise.
        ("## H\n- old", "* new", "## H\n\n* new\n\n- old"),
        ("## H\n- old", "Para", "## H\n\nPara\n\n- old"),
        ("## H\n| a | b |\n|---|---|", "| c | d |", "## H\n\n| c | d |\n\n| a | b |\n|---|---|"),
    ],
)
def test_after_heading_joins_the_list_below_the_heading(
    text: str, content: str, expected: str
) -> None:
    assert insert(text, content, "markdown", position="after_heading", section="H") == expected


@pytest.mark.parametrize(
    ("text", "message"),
    [
        (
            MD,
            "No section matches 'Nope'. Available headings: 'Title', 'Setup', 'Details', 'Usage'.",
        ),
        ("Just text.\n", "No section matches 'Nope'. The page has no headings."),
    ],
)
def test_unknown_section_message_is_a_sentence(text: str, message: str) -> None:
    with pytest.raises(SectionNotFound) as err:
        insert(text, "x", "markdown", position="section_end", section="Nope")
    assert str(err.value) == message


@pytest.mark.parametrize("line", ["- {}x\n", "- {}x -\n", "- {}* * *\n"])
def test_appending_an_item_after_a_line_of_many_list_markers_takes_linear_time(
    line: str,
) -> None:
    from .growth import assert_linear

    def page(markers: int) -> str:
        return line.format("- " * markers)

    text = page(1000)
    assert insert(text, "- c", "markdown") == text[:-1] + "\n- c\n"  # the outer list goes on
    # Copying the rest of the line for each nested item only shows from tens of thousands
    # of markers on: start at 50 ms.
    assert_linear(
        page,
        lambda text: insert(text, "- c", "markdown"),
        size=1000,
        max_size=200_000,
        base_seconds=0.05,
    )
