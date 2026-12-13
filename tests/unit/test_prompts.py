"""The calendar arithmetic of the find-stale-pages prompt."""

from datetime import date

import pytest

from bookstack_mcp.prompts import months_before


@pytest.mark.parametrize(
    ("day", "months", "expected"),
    [
        (date(2026, 12, 13), 12, date(2025, 12, 13)),
        (date(2026, 1, 15), 1, date(2025, 12, 15)),
        (date(2026, 12, 1), 11, date(2026, 1, 1)),
        (date(2026, 3, 31), 1, date(2026, 2, 28)),
        (date(2024, 3, 31), 1, date(2024, 2, 29)),
        (date(2026, 5, 31), 6, date(2025, 11, 30)),
        (date(2026, 12, 13), 240, date(2006, 12, 13)),
    ],
)
def test_months_before(day: date, months: int, expected: date) -> None:
    assert months_before(day, months) == expected
