"""How read_page pairs an HTML page's sections with its markdown view, on long outlines."""

from __future__ import annotations

import time

from bookstack_mcp.editing.outline import build_outline
from bookstack_mcp.tools.read_page import _view_section


def test_long_outlines_are_paired_in_linear_time() -> None:
    # 2,500 endpoints with the same three subheadings; every 50th heading is no heading in
    # the view (in a quote or a collapsible block).
    html: list[str] = []
    markdown: list[str] = []
    for endpoint in range(2_500):
        for level, text in (
            (2, f"GET /api/thing{endpoint}"),
            (3, "Parameters"),
            (3, "Example"),
            (3, "Response"),
        ):
            if len(html) % 50 != 7:
                markdown.append(f"{'#' * level} {text}\n\n{text} {endpoint}\n\n")
            html.append(f"<h{level}>{text}</h{level}><p>{text} {endpoint}</p>")
    stored_html, view_markdown = "".join(html), "".join(markdown)
    stored = build_outline(stored_html, "html")
    view = build_outline(view_markdown, "markdown")

    started = time.perf_counter()
    wanted, heading = _view_section(
        stored_html, stored, view_markdown, view, "GET /api/thing1200 > Example"
    )
    elapsed = time.perf_counter() - started

    assert wanted is stored[1200 * 4 + 2]
    assert heading is not None
    section = view_markdown[heading.offset : heading.offset + heading.section_length]
    assert section == "### Example\n\nExample 1200\n\n"
    assert elapsed < 1.0, f"{len(stored)} headings took {elapsed:.1f} s"
