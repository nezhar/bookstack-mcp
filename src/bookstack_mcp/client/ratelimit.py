"""Client-side rate limit: a token bucket shared by all requests of one client.

BookStack's own limit defaults to 180 requests per minute per user (``API_REQUESTS_PER_MIN``),
counted in windows of one minute; the default of 150 leaves headroom for people using the same
account. ``requests_per_minute`` is a hard cap: no 60 s holds more requests than that, so a
burst after an idle spell does not add to the minute's requests. A request waits for a token
rather than failing.
"""

from __future__ import annotations

import asyncio
import time
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

DEFAULT_REQUESTS_PER_MINUTE = 150
DEFAULT_BURST = 10
WINDOW_S = 60.0
_NEGLIGIBLE_S = 1e-6

Clock = Callable[[], float]
Sleep = Callable[[float], Awaitable[None]]


@dataclass(eq=False)
class Reservation:
    """A request's slot: it may go at ``at``, after waiting ``wait`` seconds."""

    at: float
    wait: float
    undo: tuple[float, float, float | None]
    """The schedule before this slot was added: ``_next``, ``_last``, and the send time the
    slot pushed out of the minute's record, if any."""
    released: bool = False


class TokenBucket:
    """Holds up to ``burst`` tokens, refilled continuously at ``requests_per_minute``, and
    lets no more than ``requests_per_minute`` requests go in any 60 s.

    Each request reserves the time its token comes, in arrival order, and then sleeps until
    then. The reservation is made at once, without a lock, so a request knows its whole wait,
    including the requests queued ahead of it, before it starts waiting. A slot that goes
    unused (its waiter was cancelled, or a retry was dropped) is given back: the next request
    takes it if it is still to come, and slots at the end of the queue are removed.
    """

    def __init__(
        self,
        requests_per_minute: int = DEFAULT_REQUESTS_PER_MINUTE,
        *,
        burst: int = DEFAULT_BURST,
        clock: Clock = time.monotonic,
        sleep: Sleep = asyncio.sleep,
    ) -> None:
        if requests_per_minute < 1:
            raise ValueError("requests_per_minute must be at least 1")
        if burst < 1:
            raise ValueError("burst must be at least 1")
        self.rate_per_s = requests_per_minute / 60.0
        self.burst = burst
        self._clock = clock
        self._sleep = sleep
        self._interval = 1 / self.rate_per_s
        # The bucket as a schedule (GCRA): a request may go once the clock reaches
        # `_next - (burst - 1) * _interval`, and moves `_next` on by one interval from when it
        # goes. `_next` at or before now is a full bucket.
        self._next = clock()
        self._last = self._next
        """When the latest reservation goes; later ones never go before it."""
        self._sent: deque[float] = deque(maxlen=requests_per_minute)
        """When the latest `requests_per_minute` reservations go."""
        self._open: list[Reservation] = []
        """Reservations not yet used, oldest first; only these can be given back."""

    def _book(self, max_wait: float | None) -> Reservation | None:
        now = self._clock()
        for slot in self._open:  # a slot given back and still to come goes first
            if slot.released and slot.at >= now:
                if max_wait is not None and slot.at - now > max_wait:
                    break  # the later ones come later still
                slot.released = False
                slot.wait = slot.at - now
                return slot
        at = max(now, self._last, self._next - (self.burst - 1) * self._interval)
        if len(self._sent) == self._sent.maxlen:  # the minute's quota: wait for its oldest
            at = max(at, self._sent[0] + WINDOW_S)
        wait = at - now
        if wait < _NEGLIGIBLE_S:  # rounding in the schedule, not a wait
            wait = 0.0
        if max_wait is not None and wait > max_wait:
            return None
        pushed_out = self._sent[0] if len(self._sent) == self._sent.maxlen else None
        slot = Reservation(at, wait, (self._next, self._last, pushed_out))
        self._next = max(self._next, at) + self._interval
        self._last = at
        self._sent.append(at)
        self._open.append(slot)
        return slot

    async def reserve(self, max_wait: float | None = None) -> Reservation | None:
        """Wait for a slot and return it; the caller then calls ``use`` or ``release``.

        With ``max_wait``, returns ``None`` at once, without a slot, when the slot would come
        later than that: the wait counts the requests already waiting ahead of this one. A
        waiter that is cancelled gives its slot back.
        """
        slot = self._book(max_wait)
        if slot is None:
            return None
        if slot.wait:
            try:
                await self._sleep(slot.wait)
            except BaseException:
                self.release(slot)
                raise
        return slot

    def use(self, slot: Reservation) -> None:
        """The request went out in ``slot``: it, and every older slot, can no longer be given
        back."""
        for index, open_slot in enumerate(self._open):
            if open_slot is slot:
                del self._open[: index + 1]
                return

    def release(self, slot: Reservation) -> None:
        """Give back a slot no request went out in."""
        if not any(open_slot is slot for open_slot in self._open):
            return
        slot.released = True
        while self._open and self._open[-1].released:  # undo the end of the schedule
            last = self._open.pop()
            self._next, self._last, pushed_out = last.undo
            self._sent.pop()
            if pushed_out is not None:
                self._sent.appendleft(pushed_out)

    async def acquire(self, max_wait: float | None = None) -> float | None:
        """Take one token, waiting for it if the bucket is empty. Returns the seconds waited.

        With ``max_wait``, returns ``None`` at once, without a token, when the token would come
        later than that: the wait counts the requests already waiting ahead of this one.
        """
        slot = await self.reserve(max_wait)
        if slot is None:
            return None
        self.use(slot)
        return slot.wait
