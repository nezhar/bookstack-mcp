"""How read_page pairs an HTML page's sections with its markdown view, on long outlines."""

from __future__ import annotations

import time

from bookstack_mcp.editing.outline import Heading
from bookstack_mcp.tools.read_page import _view_section


def _heading(level: int, text: str, offset: int) -> Heading:
    return Heading(level=level, text=text, anchor=None, offset=offset, length=1, section_length=1)


def test_long_outlines_are_paired_in_linear_time() -> None:
    # 2,500 endpoints with the same three subheadings; every 50th heading is no heading in
    # the view (in a quote or a collapsible block).
    stored: list[Heading] = []
    for endpoint in range(2_500):
        stored.append(_heading(2, f"GET /api/thing{endpoint}", len(stored)))
        for sub in ("Parameters", "Example", "Response"):
            stored.append(_heading(3, sub, len(stored)))
    view = [h for i, h in enumerate(stored) if i % 50 != 7]

    started = time.perf_counter()
    wanted, heading = _view_section(stored, view, "GET /api/thing1200 > Example")
    elapsed = time.perf_counter() - started

    assert wanted.offset == heading.offset == 1200 * 4 + 2  # type: ignore[union-attr]
    assert elapsed < 1.0, f"{len(stored)} headings took {elapsed:.1f} s"
