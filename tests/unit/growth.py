"""Telling work that takes time in proportion to its input from work that takes more.

A check runs on input of a base size, doubled until one run takes `base_seconds` of the
thread's CPU time, and on input `GROWTH` times as large: the time may grow about `GROWTH`
times, not `GROWTH` squared as it would if the work were quadratic. Comparing the two sizes,
rather than holding to a fixed limit, keeps this independent of the machine's speed, and CPU
time leaves out the other processes of a busy machine.
"""

from __future__ import annotations

import gc
import time
from collections.abc import Callable

BASE_SECONDS = 0.002  # long enough to measure well, short enough to stay in the cache
GROWTH = 8
ALLOWED = 24  # times longer, for input GROWTH times as large
ATTEMPTS = 8  # rounds of runs
PAUSE_S = 0.1  # before the second round, and as much more before each later one


def seconds[T](check: Callable[[T], object], data: T) -> float:
    started = time.thread_time()
    check(data)
    return time.thread_time() - started


def fastest[T](check: Callable[[T], object], data: T) -> float:
    return min(seconds(check, data) for _ in range(3))


def assert_linear[T](
    make: Callable[[int], T],
    check: Callable[[T], object],
    *,
    size: int,
    max_size: int,
    base_seconds: float = BASE_SECONDS,
) -> None:
    """Assert that ``check(make(n))`` takes time in proportion to ``n``.

    ``n`` starts at ``size`` and doubles, up to ``max_size``, until a check takes
    ``base_seconds``; a larger ``base_seconds`` lets a quadratic part with a small factor
    outweigh the linear work around it.
    """
    gc.disable()  # a collection could land in any one run
    try:
        small = make(size)
        while size < max_size and fastest(check, small) < base_seconds:
            size *= 2
            small = make(size)
        large = make(size * GROWTH)
        # Other work on the machine only ever adds to a run's time, so the fastest of all runs
        # so far is the best measure of each size; more runs bring both closer to the truth.
        # The runs come in rounds apart, so that one slow spell does not hold them all.
        fast_small = fast_large = float("inf")
        for attempt in range(ATTEMPTS):
            time.sleep(PAUSE_S * attempt)
            fast_small = min(fast_small, fastest(check, small))
            fast_large = min(fast_large, seconds(check, large))
            if fast_large < ALLOWED * fast_small:
                return
        raise AssertionError(
            f"input {GROWTH} times as large ({size} to {size * GROWTH}) took "
            f"{fast_large / max(fast_small, 1e-9):.0f} times as long, not about {GROWTH}"
        )
    finally:
        gc.enable()
