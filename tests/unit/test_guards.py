import html
import textwrap

import pytest

from bookstack_mcp.editing.errors import PageStale, ShrinkRefused
from bookstack_mcp.editing.guards import check_shrink, check_stale
from bookstack_mcp.editing.source import SourceField

from .growth import assert_linear


def test_shrink_below_half_is_refused_with_sizes() -> None:
    with pytest.raises(ShrinkRefused) as err:
        check_shrink("x" * 100, "x" * 49, allow_shrink=False)
    assert (err.value.chars_before, err.value.chars_after) == (100, 49)
    assert "allow_shrink" in str(err.value)


def test_shrink_to_exactly_half_or_allowed_passes() -> None:
    check_shrink("x" * 100, "x" * 50, allow_shrink=False)
    check_shrink("x" * 100, "", allow_shrink=True)
    check_shrink("", "", allow_shrink=False)


_HTML = (
    '<h2 id="bkmrk-setup">Setup</h2>\n<p id="bkmrk-run-the-installer" class="callout info">'
    'Run the <a href="https://example.com/downloads/installer">installer</a>.</p>\n'
    '<ul id="bkmrk-linux-macos"><li>Linux</li><li>macOS</li></ul>'
)
_MARKDOWN = "## Setup\n\nRun the installer.\n\n- Linux\n- macOS"
_LINKS = "[docs](https://example.com/a/long/path/to/the/documentation) " * 5


@pytest.mark.parametrize(
    ("before", "before_field", "after", "after_field"),
    [
        (_HTML, "html", _MARKDOWN, "markdown"),
        (_LINKS, "markdown", "<p>docs docs docs docs docs</p>", "html"),
    ],
)
def test_format_change_compares_the_text_without_markup(
    before: str, before_field: SourceField, after: str, after_field: SourceField
) -> None:
    assert len(after) < len(before) / 2
    check_shrink(before, after, before_field=before_field, after_field=after_field)
    with pytest.raises(ShrinkRefused):
        check_shrink(before, after, before_field=before_field, after_field=before_field)


def test_format_change_that_loses_the_text_is_refused() -> None:
    with pytest.raises(ShrinkRefused) as err:
        check_shrink(_HTML, "## Setup", before_field="html", after_field="markdown")
    assert (err.value.chars_before, err.value.chars_after) == (35, 8)
    assert "text would shrink from 35 to 8 characters" in str(err.value)


_XML = "<config>\n" + "".join(f'  <entry key="k{i}">{i}</entry>\n' for i in range(20)) + "</config>"
_TAGS = [f'<tag{i} name="n{i}">' for i in range(20)]
_URLS = [f"https://example.com/docs/page-{i}" for i in range(20)]


@pytest.mark.parametrize(
    ("markdown", "page_html"),
    [
        (
            f"## Config\n\n```xml\n{_XML}\n```",
            f"<h2>Config</h2><pre><code>{html.escape(_XML)}</code></pre>",
        ),
        (
            f"## Config\n\n~~~\n{_XML}\n~~~",
            f"<h2>Config</h2><pre><code>{html.escape(_XML)}</code></pre>",
        ),
        (
            "## Config\n\n" + textwrap.indent(_XML, "    "),
            f"<h2>Config</h2><pre><code>{html.escape(_XML)}</code></pre>",
        ),
        (
            "- Config:\n\n  ```\n" + textwrap.indent(_XML, "  ") + "\n  ```",
            f"<ul><li><p>Config:</p><pre><code>{html.escape(_XML)}</code></pre></li></ul>",
        ),
        (
            " ".join(f"`{tag}`" for tag in _TAGS) + " and ``a ` <b>``",
            "<p>"
            + " ".join(f"<code>{html.escape(tag)}</code>" for tag in _TAGS)
            + " and <code>a ` &lt;b&gt;</code></p>",
        ),
        (" ".join(f"<{url}>" for url in _URLS), " ".join(f'<a href="{u}">{u}</a>' for u in _URLS)),
    ],
)
def test_format_change_counts_markdown_code_and_autolinks_as_text(
    markdown: str, page_html: str
) -> None:
    check_shrink(page_html, markdown, before_field="html", after_field="markdown")
    check_shrink(markdown, page_html, before_field="markdown", after_field="html")
    # Converting to HTML without the code or the links loses most of the text.
    with pytest.raises(ShrinkRefused):
        check_shrink(markdown, "<h2>Config</h2>", before_field="markdown", after_field="html")


@pytest.mark.parametrize(
    "unit",
    [
        "x <a",  # tags that never close
        "<a:",  # autolinks that never close
        "x](",  # link destinations that never close
    ],
)
def test_format_change_measures_the_text_in_linear_time(unit: str) -> None:
    def check(page: str) -> None:
        check_shrink(page, page, before_field="html", after_field="markdown")
        check_shrink(page, page, before_field="markdown", after_field="html")

    assert_linear(lambda count: unit * count, check, size=1000, max_size=1_000_000)


def test_stale_compares_strings_exactly() -> None:
    check_stale("2026-10-30T10:00:00.000000Z", "2026-10-30T10:00:00.000000Z")
    check_stale("2026-10-30T10:00:00.000000Z", None)
    with pytest.raises(PageStale) as err:
        # Same instant, different spelling: still a mismatch.
        check_stale("2026-10-30T10:00:00.000000Z", "2026-10-30T10:00:00Z")
    assert err.value.page_updated_at == "2026-10-30T10:00:00.000000Z"
    assert err.value.expected_updated_at == "2026-10-30T10:00:00Z"
