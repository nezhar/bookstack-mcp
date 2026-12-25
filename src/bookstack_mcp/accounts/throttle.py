"""Sign-in limits and the UI's BookStack read budget, in memory: lost on restart, per
process."""

from __future__ import annotations

import ipaddress
import time
from collections import OrderedDict, deque
from collections.abc import Callable

__all__ = ["LoginThrottle", "ReadLimit", "address_key"]

_KEY_MAX = 256
"""Characters of a user name kept as its key: a longer name is no user's anyway."""


def address_key(address: str) -> str:
    """The key a client address counts under: an IPv4 address (also one mapped into IPv6) as
    itself, an IPv6 address by its /64, which one host or network usually holds whole; anything
    else as given, cut to `_KEY_MAX` characters."""
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return address[:_KEY_MAX]
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            return str(ip.ipv4_mapped)
        return str(ipaddress.IPv6Network((ip, 64), strict=False))
    return str(ip)


class _Failures:
    """Failure times per key within the window; at most `max_keys` keys. Past that the least
    recently failed key that is not over its limit goes first, so keys made up in bulk cannot
    push out one that is blocked; only when every key is over its limit does the oldest go."""

    def __init__(self, limit: int, max_keys: int) -> None:
        self.limit = limit
        self.max_keys = max_keys
        self.times: OrderedDict[str, deque[float]] = OrderedDict()

    @staticmethod
    def _live(times: deque[float], since: float) -> int:
        return sum(1 for at in times if at > since)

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

    def add(self, key: str, now: float, since: float) -> None:
        times = self.times.pop(key, None) or deque(maxlen=self.limit)
        times.append(now)
        self.times[key] = times
        while len(self.times) > self.max_keys:
            victim = next(
                (
                    k
                    for k, kept in self.times.items()
                    if k != key and self._live(kept, since) < self.limit
                ),
                next(iter(self.times)),
            )
            del self.times[victim]

    def take_back(self, key: str) -> None:
        times = self.times.get(key)
        if times:
            times.pop()
            if not times:
                del self.times[key]


class LoginThrottle:
    """In-memory sign-in limits: `per_name` failures per user name and `per_address` per client
    address (IPv6 by /64) within `window_s`; at most `max_keys` keys of each.

    Callers `reserve` an attempt before checking a password, which counts it as a failure at
    once, so attempts running at the same time cannot all pass a check made before any of them
    failed; a successful one is given back with `release`."""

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
            or self._addresses.count(address_key(address), since) >= self._addresses.limit
        )

    def failed(self, name: str, address: str) -> None:
        now = self._clock()
        since = now - self._window_s
        self._names.add(self._name(name), now, since)
        self._addresses.add(address_key(address), now, since)

    def reserve(self, name: str, address: str) -> bool:
        """Whether an attempt may be checked; if so it counts as a failure from now on (no
        await between the check and the count)."""
        if self.blocked(name, address):
            return False
        self.failed(name, address)
        return True

    def release(self, name: str, address: str) -> None:
        """A reserved attempt succeeded: clear the name's failures and give the address back
        the attempt."""
        self.succeeded(name)
        self._addresses.take_back(address_key(address))

    def succeeded(self, name: str) -> None:
        """Clear the name's failures; the address keeps its own."""
        self._names.times.pop(self._name(name), None)

    def __len__(self) -> int:
        return len(self._names.times) + len(self._addresses.times)


class ReadLimit:
    """At most `per_window` BookStack reads per UI user within `window_s` (for the grant
    pages' item reads), so one user's adds and saves cannot use up the service account's rate
    limit for everyone; at most `max_keys` users kept."""

    def __init__(
        self,
        *,
        per_window: int = 60,
        window_s: float = 60,
        max_keys: int = 10_000,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._reads = _Failures(per_window, max_keys)
        self._window_s = window_s
        self._clock = clock

    def take(self, user_id: int | str) -> bool:
        """Whether user `user_id` (or another key) may read once more now; if so, the read
        counts."""
        now = self._clock()
        since = now - self._window_s
        key = str(user_id)
        if self._reads.count(key, since) >= self._reads.limit:
            return False
        self._reads.add(key, now, since)
        return True
