"""The growth check tells linear work from quadratic work, whatever slows single runs down."""

import pytest

from . import growth
from .growth import GROWTH, assert_linear


def _timed(monkeypatch: pytest.MonkeyPatch, power: int, slow: dict[int, float]) -> list[int]:
    """Make a run on `n` take `n ** power` time units, times `slow[i]` for the i-th run."""
    runs: list[int] = []

    def seconds(_check: object, n: int) -> float:
        runs.append(n)
        return n**power * 1e-3 * slow.get(len(runs) - 1, 1.0)

    monkeypatch.setattr(growth, "seconds", seconds)
    monkeypatch.setattr(growth, "PAUSE_S", 0.0)
    return runs


def _check() -> None:
    assert_linear(lambda n: n, lambda n: None, size=10, max_size=10)


def test_linear_work_passes_though_its_first_large_runs_are_slow(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Each round runs the small input three times, then the large one.
    runs = _timed(monkeypatch, 1, {3: 9.0, 7: 9.0})
    _check()
    assert runs.count(10 * GROWTH) == 3


def test_quadratic_work_fails_though_small_runs_are_slow(monkeypatch: pytest.MonkeyPatch) -> None:
    # In the second round alone the ratio looks linear.
    _timed(monkeypatch, 2, dict.fromkeys((4, 5, 6), 9.0))
    with pytest.raises(AssertionError, match="took 64 times as long"):
        _check()
