"""The page checks take time in proportion to the content, whatever an editor stores.

Each check runs on a repeated piece of content and on content eight times as long
(`growth.assert_linear`); the time may grow about eight times, not sixty-four, as it would if
every opening `<`, `<!--` or `/*` scanned to the end of the text.
"""

from __future__ import annotations

from collections.abc import Callable

import pytest

from bookstack_mcp.content.images import find_images
from bookstack_mcp.content.includes import may_hold_include, may_hold_include_tag

from .growth import assert_linear

MAX_SIZE = 1_000_000  # characters


@pytest.mark.parametrize(
    ("check", "unit"),
    [
        (find_images, "<!--"),
        (find_images, "<"),
        (find_images, "<a "),
        (find_images, "&lt;"),
        (find_images, "/*"),
        (find_images, "/*url("),
        (find_images, 'url("/*'),
        (may_hold_include, "<!--"),
        (may_hold_include, "&#"),
        (may_hold_include, "&a"),
        (may_hold_include, "<meta"),
        (may_hold_include_tag, "{<"),
        (may_hold_include_tag, ">{<"),
        (may_hold_include_tag, "{{<"),
        (may_hold_include_tag, "&#"),
        (may_hold_include, "</"),
        (may_hold_include_tag, "<</?"),
        (may_hold_include, "{</b></"),
        (may_hold_include_tag, "{<?</i>"),
    ],
)
def test_time_grows_with_the_content(check: Callable[[str], object], unit: str) -> None:
    assert_linear(
        lambda count: unit * count,
        check,
        size=1000 // len(unit),
        max_size=MAX_SIZE // len(unit),
    )


@pytest.mark.parametrize("check", [may_hold_include, may_hold_include_tag])
def test_markup_that_vanishes_in_nested_runs_takes_linear_time(
    check: Callable[[str], object],
) -> None:
    # Removing each `</` brings the next together: `<<<///` reads as nothing.
    assert_linear(lambda count: "<" * count + "/" * count, check, size=500, max_size=MAX_SIZE // 2)
