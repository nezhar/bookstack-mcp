"""Sign-in limits, in memory: lost on restart, per process."""

from __future__ import annotations

import time
from collections import OrderedDict, deque
from collections.abc import Callable

__all__ = ["LoginThrottle"]

_KEY_MAX = 256
"""Characters of a user name kept as its key: a longer name is no user's anyway."""


class _Failures:
    """Failure times per key within the window; at most `max_keys` keys, the least recently
    failed dropped first."""

    def __init__(self, limit: int, max_keys: int) -> None:
        self.limit = limit
        self.max_keys = max_keys
        self.times: OrderedDict[str, deque[float]] = OrderedDict()

    def count(self, key: str, since: float) -> int:
        times = self.times.get(key)
        if times is None:
            return 0
        while times and times[0] <= since:
            times.popleft()
        if not times:
            del self.times[key]
            return 0
        return len(times)

    def add(self, key: str, now: float) -> None:
        times = self.times.pop(key, None) or deque(maxlen=self.limit)
        times.append(now)
        self.times[key] = times
        while len(self.times) > self.max_keys:
            self.times.popitem(last=False)


class LoginThrottle:
    """In-memory sign-in limits: `per_name` failures per user name and `per_address` per client
    address within `window_s`; at most `max_keys` keys of each, oldest dropped."""

    def __init__(
        self,
        *,
        per_name: int = 5,
        per_address: int = 20,
        window_s: float = 900,
        max_keys: int = 10_000,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._names = _Failures(per_name, max_keys)
        self._addresses = _Failures(per_address, max_keys)
        self._window_s = window_s
        self._clock = clock

    @staticmethod
    def _name(name: str) -> str:
        return name.casefold()[:_KEY_MAX]

    def blocked(self, name: str, address: str) -> bool:
        since = self._clock() - self._window_s
        return (
            self._names.count(self._name(name), since) >= self._names.limit
            or self._addresses.count(address, since) >= self._addresses.limit
        )

    def failed(self, name: str, address: str) -> None:
        now = self._clock()
        self._names.add(self._name(name), now)
        self._addresses.add(address, now)

    def succeeded(self, name: str) -> None:
        """Clear the name's failures; the address keeps its own."""
        self._names.times.pop(self._name(name), None)

    def __len__(self) -> int:
        return len(self._names.times) + len(self._addresses.times)
