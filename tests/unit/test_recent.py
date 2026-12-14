"""`Recent`: the values tools keep for their next calls, such as an export read in chunks."""

from __future__ import annotations

from bookstack_mcp.tools._base import Recent


class Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


def test_a_value_is_kept_until_it_goes_unused_for_the_time_given() -> None:
    clock = Clock()
    kept: Recent[str, int] = Recent(size=2, seconds=10, clock=clock)
    kept.put("a", 1)
    clock.now = 9.9
    assert kept.get("a") == 1
    clock.now = 19.8  # read at 9.9, so kept until 19.9
    assert kept.get("a") == 1
    clock.now = 29.8
    assert kept.get("a") is None
    assert kept.get("b") is None


def test_putting_a_value_again_replaces_it() -> None:
    kept: Recent[str, int] = Recent(size=2, seconds=10, clock=Clock())
    kept.put("a", 1)
    kept.put("a", 2)
    assert kept.get("a") == 2


def test_the_value_used_longest_ago_makes_room() -> None:
    kept: Recent[str, int] = Recent(size=2, seconds=10, clock=Clock())
    kept.put("a", 1)
    kept.put("b", 2)
    assert kept.get("a") == 1
    kept.put("c", 3)
    assert (kept.get("a"), kept.get("b"), kept.get("c")) == (1, None, 3)


def test_values_unused_too_long_are_forgotten_without_being_asked_for() -> None:
    clock = Clock()
    kept: Recent[str, bytes] = Recent(size=2, seconds=10, clock=clock)
    kept.put("a", b"x" * 1000)
    clock.now = 10
    kept.put("b", b"y")
    assert list(kept._values) == ["b"]


def test_a_dropped_value_is_gone() -> None:
    kept: Recent[str, int] = Recent(size=2, seconds=10, clock=Clock())
    kept.put("a", 1)
    kept.drop("a")
    kept.drop("b")
    assert kept.get("a") is None
