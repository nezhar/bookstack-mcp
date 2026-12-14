"""`Recent`: the values tools keep for their next calls, such as an export read in chunks."""

from __future__ import annotations

import asyncio

from bookstack_mcp.tools._base import Recent

from .virtual_time import on_virtual_time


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


def test_values_unused_too_long_are_forgotten_when_their_time_is_up() -> None:
    async def main() -> list[tuple[float, list[str]]]:
        loop = asyncio.get_running_loop()
        kept: Recent[str, bytes] = Recent(size=2, seconds=10, clock=loop.time)
        seen = []

        def look() -> None:
            seen.append((loop.time(), list(kept._values)))

        kept.put("a", b"x" * 1000)
        await asyncio.sleep(4)
        kept.put("b", b"y")
        await asyncio.sleep(2)
        assert kept.get("a") == b"x" * 1000  # kept until 16 now
        for moment in (9, 13, 15.5, 16.5):
            loop.call_at(moment, look)
        await asyncio.sleep(12)
        return seen

    assert on_virtual_time(main) == [(9, ["b", "a"]), (13, ["b", "a"]), (15.5, ["a"]), (16.5, [])]


def test_dropping_the_last_value_leaves_no_timer() -> None:
    async def main() -> None:
        kept: Recent[str, int] = Recent(size=2, seconds=10, clock=asyncio.get_running_loop().time)
        kept.put("a", 1)
        assert kept._timer is not None
        kept.drop("a")
        assert kept._timer is None

    on_virtual_time(main)
