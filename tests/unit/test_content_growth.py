"""The page checks take time in proportion to the content, whatever an editor stores.

Each check runs on a repeated piece of content, long enough to take two milliseconds of the
thread's CPU time, and on content eight times as long; the time may grow about eight times, not
sixty-four, as it would if every opening `<`, `<!--` or `/*` scanned to the end of the text.
Comparing the two sizes, rather than holding to a fixed limit, keeps this independent of the
machine's speed, and CPU time leaves out the other processes of a busy machine.
"""

from __future__ import annotations

import gc
import time
from collections.abc import Callable

import pytest

from bookstack_mcp.content.images import find_images
from bookstack_mcp.content.includes import may_hold_include

BASE_SECONDS = 0.002  # long enough to measure well, short enough to stay in the cache
MAX_SIZE = 1_000_000
GROWTH = 8
ALLOWED = 24  # times longer, for content GROWTH times as long


def _seconds(check: Callable[[str], object], content: str) -> float:
    started = time.thread_time()
    check(content)
    return time.thread_time() - started


def _fastest(check: Callable[[str], object], content: str) -> float:
    return min(_seconds(check, content) for _ in range(3))


def _base(check: Callable[[str], object], unit: str) -> str:
    """`unit` repeated until a check of it takes `BASE_SECONDS`."""
    content = unit * (1000 // len(unit))
    while len(content) < MAX_SIZE and _fastest(check, content) < BASE_SECONDS:
        content *= 2
    return content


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
    ],
)
def test_time_grows_with_the_content(check: Callable[[str], object], unit: str) -> None:
    gc.disable()  # a collection could land in any one run
    try:
        small = _base(check, unit)
        large = small * GROWTH
        # A run can be slow on a busy machine; one of a few attempts within bounds will do.
        assert any(_seconds(check, large) < ALLOWED * _fastest(check, small) for _ in range(5))
    finally:
        gc.enable()
