"""Client-side rate limit: a token bucket shared by all requests of one client.

BookStack's own limit defaults to 180 requests per minute per user (``API_REQUESTS_PER_MIN``);
the default of 150 leaves headroom for people using the same account. A request waits for a
token rather than failing.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable

DEFAULT_REQUESTS_PER_MINUTE = 150
DEFAULT_BURST = 10

Clock = Callable[[], float]
Sleep = Callable[[float], Awaitable[None]]


class TokenBucket:
    """Holds up to ``burst`` tokens, refilled continuously at ``requests_per_minute``.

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
        # The bucket as a schedule: request n may go once the clock reaches
        # `_next - (burst - 1) * _interval`, then `_next` moves on by one interval. A full
        # bucket has `_next` at or before now.
        self._next = clock()
        self._last = self._next
        """When the latest reservation goes; later ones never go before it."""

    def _reserve(self, max_wait: float | None) -> float | None:
        now = self._clock()
        at = max(now, self._last, self._next - (self.burst - 1) * self._interval)
        wait = at - now
        if max_wait is not None and wait > max_wait:
            return None
        self._next = max(self._next, at) + self._interval
        self._last = at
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
