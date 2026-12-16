"""BookStack version parsing and the API features each version has."""

from __future__ import annotations

import re
from dataclasses import dataclass

from bookstack_mcp.editing.outline import MarkdownRules, TableRows

Version = tuple[int, int, int]

_VERSION_RE = re.compile(r"^\s*v?(\d+)\.(\d+)(?:\.(\d+))?")


def parse_version(value: str) -> Version:
    """``"v26.09.2"`` -> ``(26, 9, 2)``. A missing patch number counts as 0.

    Raises ``ValueError`` for a string that does not start with a version number.
    """
    match = _VERSION_RE.match(value)
    if match is None:
        raise ValueError(f"not a BookStack version: {value!r}")
    major, minor, patch = match.groups()
    return int(major), int(minor), int(patch or 0)


@dataclass(frozen=True)
class Features:
    """API features and behaviour of a BookStack version."""

    changelog: bool
    """Page create/update accept ``changelog`` (26.09+)."""
    scoped_search: bool
    """``/api/search/book/{id}`` and ``/api/search/chapter/{id}`` (26.09+)."""
    tags_api: bool
    """``/api/tags`` (26.05+)."""
    comments_api: bool
    """``/api/comments`` (25.11+)."""
    image_data: bool
    """Image gallery data endpoints (25.11+)."""
    imports_api: bool
    """``/api/imports`` (25.07+)."""
    unique_revision_numbers: bool
    """Revision numbers are unique per page (26.12+). The upgrade to 26.12 renumbers a page's
    duplicate numbers above its ``revision_count``, so the page's next save raises the count
    past them, by more than one (``Page::incrementRevisionCount``)."""
    revisions_api: bool
    """``/api/revisions`` (26.12+)."""
    markdown: MarkdownRules
    """How BookStack reads markdown, by the league/commonmark version it bundles
    (``editing.outline.MarkdownRules``, whose fields say from which version each rule
    holds): 2.8.2 to 2.10.1 in 26.05 to 26.05.5, 2.10.3 or 2.10.4 in 26.09 to 26.09.2,
    2.10.7 in 26.09.3 and 2.10.11 in 26.12. Tables: ``"pipe"`` up to 26.09.2,
    ``"contained"`` in 26.09.3, ``"no_block"`` from 26.12."""

    @classmethod
    def from_version(cls, version: str | Version) -> Features:
        v = parse_version(version) if isinstance(version, str) else version
        tables: TableRows = (
            "no_block" if v >= (26, 12, 0) else "contained" if v >= (26, 9, 3) else "pipe"
        )
        return cls(
            changelog=v >= (26, 9, 0),
            scoped_search=v >= (26, 9, 0),
            tags_api=v >= (26, 5, 0),
            comments_api=v >= (25, 11, 0),
            image_data=v >= (25, 11, 0),
            imports_api=v >= (25, 7, 0),
            unique_revision_numbers=v >= (26, 12, 0),
            revisions_api=v >= (26, 12, 0),
            markdown=MarkdownRules(
                tables=tables,
                padded_one=v >= (26, 12, 0),
                matched_header=v >= (26, 9, 0),
                short_items=v >= (26, 9, 3),
                strict_paren_titles=v >= (26, 9, 3),
                strict_destinations=v >= (26, 12, 0),
                definitions_interrupt=v >= (26, 12, 0),
                long_definitions=v >= (26, 12, 0),
                any_case_tags=v >= (26, 9, 0),
                astral_references=v >= (26, 12, 0),
            ),
        )
