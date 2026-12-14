"""An event loop on a virtual clock: time moves only when the loop would wait, and then jumps
to the next timer at once, so times come out exact however busy the machine is."""

from __future__ import annotations

import asyncio
import selectors
from collections.abc import Callable, Coroutine
from typing import Any


class VirtualTimeLoop(asyncio.SelectorEventLoop):
    def __init__(self) -> None:
        self.virtual_now = 0.0
        super().__init__(JumpingSelector(self))

    def time(self) -> float:
        return self.virtual_now


class JumpingSelector(selectors.DefaultSelector):  # type: ignore[misc,valid-type]
    def __init__(self, loop: VirtualTimeLoop) -> None:
        super().__init__()
        self.loop = loop

    def select(self, timeout: float | None = None) -> list[Any]:
        events: list[Any] = super().select(0)
        if not events:
            if timeout is None:
                raise RuntimeError("the loop would wait for ever")
            self.loop.virtual_now += timeout
        return events


def on_virtual_time[T](main: Callable[[], Coroutine[Any, Any, T]]) -> T:
    """Run `main()` on a new `VirtualTimeLoop`, which starts at time 0."""
    loop = VirtualTimeLoop()
    try:
        return loop.run_until_complete(main())
    finally:
        loop.close()


def stall(seconds: float) -> None:
    """Move the running loop's clock on, as if the loop had been stuck for `seconds`: timers
    due meanwhile all fire at once, late."""
    loop = asyncio.get_running_loop()
    assert isinstance(loop, VirtualTimeLoop)
    loop.virtual_now += seconds
