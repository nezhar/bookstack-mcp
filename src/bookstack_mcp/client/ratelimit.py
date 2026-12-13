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

DEFAULT_REQUESTS_PER_MINUTE = 150
DEFAULT_BURST = 10
WINDOW_S = 60.0

Clock = Callable[[], float]
Sleep = Callable[[float], Awaitable[None]]


class TokenBucket:
    """Holds up to ``burst`` tokens, refilled continuously at ``requests_per_minute``, and
    lets no more than ``requests_per_minute`` requests go in any 60 s.

    Each request reserves the time its token comes, in arrival order, and then sleeps until
    then. The reservation is made at once, without a lock, so a request knows its whole wait,
    including the requests queued ahead of it, before it starts waiting.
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

    def _reserve(self, max_wait: float | None) -> float | None:
        now = self._clock()
        at = max(now, self._last, self._next - (self.burst - 1) * self._interval)
        if len(self._sent) == self._sent.maxlen:  # the minute's quota: wait for its oldest
            at = max(at, self._sent[0] + WINDOW_S)
        wait = at - now
        if max_wait is not None and wait > max_wait:
            return None
        self._next = max(self._next, at) + self._interval
        self._last = at
        self._sent.append(at)
        return wait

    async def acquire(self, max_wait: float | None = None) -> float | None:
        """Take one token, waiting for it if the bucket is empty. Returns the seconds waited.

        With ``max_wait``, returns ``None`` at once, without a token, when the token would come
        later than that: the wait counts the requests already waiting ahead of this one.
        """
        wait = self._reserve(max_wait)
        if wait:
            await self._sleep(wait)
        return wait
