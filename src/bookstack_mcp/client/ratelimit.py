"""Client-side rate limit: a token bucket shared by all requests of one client.

BookStack's own limit defaults to 180 requests per minute per user (``API_REQUESTS_PER_MIN``),
counted in windows of one minute; the default of 150 leaves headroom for people using the same
account. ``requests_per_minute`` is a hard cap: no 60 s holds more requests than that, so a
burst after an idle spell does not add to the minute's requests. The cap counts when requests
really went, which is later than planned when a sleep resumes late (a stalled event loop). A
request waits for a token rather than failing.
"""

from __future__ import annotations

import asyncio
import itertools
import time
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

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
    undo: tuple[float, float]
    """The schedule before this slot was added: ``_next`` and ``_last``."""
    asked: float
    """When the request asked for the slot, by the bucket's clock."""
    released: bool = False
    through: asyncio.Event = field(default_factory=asyncio.Event, repr=False)
    """Set once the request stops waiting in ``reserve``: its turn came, or it gave up."""
    wake: asyncio.Future[bool] | None = field(default=None, repr=False)
    """Set while the request sleeps until ``at``: done once it slept that long (``True``),
    or once it is woken to sleep until another time (``False``)."""
    early: bool = field(default=False, repr=False)
    """``release`` moved the sleeping request to an earlier slot and left it asleep: the
    request asleep ahead of it wakes it when it wakes itself (``_wake_next``)."""


class TokenBucket:
    """Holds up to ``burst`` tokens, refilled continuously at ``requests_per_minute``, and
    lets no more than ``requests_per_minute`` requests go in any 60 s.

    Each request reserves the time its token comes, in arrival order, and then sleeps until
    then. The reservation is made at once, without a lock, so a request knows its whole wait,
    including the requests queued ahead of it, before it starts waiting. A slot that goes
    unused (its waiter was cancelled, or a retry was dropped) is given back: the requests
    still waiting behind it each move one slot forward, so none is overtaken by a newer one
    and no time is lost, and the slot this frees at the end of the queue is removed. (Only a
    slot before one held outside ``reserve`` stays given back, for the next request to take
    if it is still to come.)

    The minute's record holds when requests really went (``use``), not when their slots were:
    a sleep that resumes late sends its request late. So a request checks the record again
    when it wakes, and waits on if a request ahead of it went later than planned. A request
    with a bounded wait gives its slot back instead once that would take it past its bound.

    Requests go in the order they reserved in: one that wakes while a request ahead of it
    still waits (after a stall, many wake at once, and the event loop orders equal times as it
    likes) waits for that one first, and a new request never takes a slot ahead of one that
    waits.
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
        self._quota = requests_per_minute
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
        """When the latest `requests_per_minute` requests went, oldest first."""
        self._open: list[Reservation] = []
        """Reservations not yet used, oldest first; only these can be given back."""

    def _book(self, max_wait: float | None) -> Reservation | None:
        now = self._clock()
        slot = self._given_back(now)  # goes first, if it comes in time
        if slot is not None and (max_wait is None or slot.at - now <= max_wait):
            slot.released = False
            slot.wait = slot.at - now
            slot.asked = now
            slot.through = asyncio.Event()
            return slot
        at = max(now, self._last, self._next - (self.burst - 1) * self._interval)
        ahead = self._minute_ahead()
        if ahead is not None:  # the minute's quota: wait until a minute after that request
            at = max(at, ahead + WINDOW_S)
        wait = at - now
        if wait < _NEGLIGIBLE_S:  # rounding in the schedule, not a wait
            wait = 0.0
        if max_wait is not None and wait > max_wait:
            return None
        slot = Reservation(at, wait, (self._next, self._last), now)
        self._next = max(self._next, at) + self._interval
        self._last = at
        self._open.append(slot)
        return slot

    def _given_back(self, now: float) -> Reservation | None:
        """The first slot given back and still to come that no request waits behind: a new
        request in it would go before those. (``release`` moves the waiting ones forward, so
        only slots before one held outside ``reserve`` stay given back.) It looks from the
        end of the queue, where a request that waits usually is."""
        found = None
        for slot in reversed(self._open):
            if slot.released:
                if slot.at >= now:
                    found = slot
            elif not slot.through.is_set():  # still waiting in `reserve`, behind any before
                break
        return found

    def _minute_ahead(self) -> float | None:
        """When the request ``requests_per_minute`` places ahead of a new one went, or is to go,
        counting the requests that went and then the slots still open; ``None`` while there
        are fewer."""
        if len(self._open) >= self._quota:
            return self._open[-self._quota].at
        back = self._quota - len(self._open)
        return self._sent[-back] if len(self._sent) >= back else None

    def _waiting_ahead(self, slot: Reservation) -> Reservation | None:
        """The nearest slot before ``slot`` whose request still waits in ``reserve``."""
        found = None
        for open_slot in self._open:
            if open_slot is slot:
                return found
            if not open_slot.released and not open_slot.through.is_set():
                found = open_slot
        return None

    def _hold(self, slot: Reservation) -> float:
        """How much longer ``slot`` must wait for the minute's quota, by when the requests
        before it really went: more than planned if one of them went late. Moves the slot on
        by that much."""
        if len(self._sent) < self._quota:
            return 0.0
        free_at = self._sent[0] + WINDOW_S
        late = free_at - max(self._clock(), slot.at)
        if late < _NEGLIGIBLE_S:
            return 0.0
        slot.at = free_at
        slot.wait += late
        return late

    async def reserve(self, max_wait: float | None = None) -> Reservation | None:
        """Wait for a slot and return it; the caller then calls ``use`` or ``release``.

        With ``max_wait``, returns ``None`` at once, without a slot, when the slot would come
        later than that: the wait counts the requests already waiting ahead of this one. It
        also returns ``None``, giving the slot back, as soon as the slot is pushed past that
        bound while it waits: by a request ahead of it that went late, or one that still
        waits, or by moving into the place of a slot given back ahead of it that comes later
        (one held back by the minute). A waiter that is cancelled gives its slot back.
        """
        slot = self._book(max_wait)
        if slot is None:
            return None
        deadline = None if max_wait is None else self._clock() + max_wait
        through = slot.through  # a slot given back and taken again gets a new one
        try:
            if slot.wait and not await self._nap(slot, deadline):
                self.release(slot)
                return None
            while True:
                if (ahead := self._waiting_ahead(slot)) is not None:
                    if not await self._wait_through(ahead, deadline):
                        self.release(slot)
                        return None
                elif late := self._hold(slot):  # a request ahead went later than planned
                    if _past(slot.at, deadline):
                        self.release(slot)
                        return None
                    await self._sleep(late)
                else:
                    break
        except BaseException:
            self.release(slot)
            raise
        finally:
            through.set()
        return slot

    async def _nap(self, slot: Reservation, deadline: float | None) -> bool:
        """Sleep until the slot comes. Should ``release`` move the request to another slot
        meanwhile, the request is woken through ``slot.wake`` (by ``release``, or by the
        request asleep ahead of it), and then sleeps until that slot's time instead; ``False``
        when that is past ``deadline``.

        The sleep runs in a task of its own, raced against ``slot.wake`` (as in
        ``_wait_through``), so waking the request never touches its task: a cancel of the
        request reaches it as in any other wait. That task starts at once, so the sleep starts
        in the same step as it would in this task.
        """
        loop = asyncio.get_running_loop()
        seconds, until = slot.wait, slot.at
        while True:
            slot.early = False
            wake = slot.wake = loop.create_future()
            alarm = asyncio.Task(self._alarm(seconds, wake), loop=loop, eager_start=True)
            try:
                slept = await wake
            finally:
                alarm.cancel()
                slot.wake = None
            if _past(slot.at, deadline):
                return False
            # After its sleep, only a move to a later slot meanwhile leaves time to wait, from
            # its old slot's time or from now if it woke later (a stall); after a move, the
            # time left is until the new slot's.
            seconds = slot.at - (max(until, self._clock()) if slept else self._clock())
            if seconds < _NEGLIGIBLE_S:
                self._wake_next(slot)
                return True
            until = slot.at

    async def _alarm(self, seconds: float, wake: asyncio.Future[bool]) -> None:
        """Sleep ``seconds``, then set ``wake``, unless the request was woken meanwhile."""
        try:
            await self._sleep(seconds)
        except Exception as error:  # the request fails with it, as it would sleeping itself
            if not wake.done():
                wake.set_exception(error)
            return
        if not wake.done():
            wake.set_result(True)

    def _wake_next(self, slot: Reservation) -> None:
        """Wake the next request asleep behind ``slot``, now awake, if ``release`` moved it to
        an earlier slot and left it asleep: it cannot go before this one, so it is woken in
        time. Each of those sleeping behind it is woken in turn as the one ahead wakes."""
        try:
            index = self._open.index(slot)
        except ValueError:  # a later slot was used, and took this one along
            return
        for later in itertools.islice(self._open, index + 1, None):
            if later.wake is not None:
                if later.early:
                    _rouse(later)
                return

    async def _wait_through(self, ahead: Reservation, deadline: float | None) -> bool:
        """Wait until the request in ``ahead`` stops waiting in ``reserve``, but not past
        ``deadline``: ``False`` when it would not be through by then.

        It waits on that request's event as it is now: should the slot be given back and
        taken again before this resumes, it has a new event, which tells about the new request
        instead.
        """
        through = ahead.through
        if deadline is None:
            await through.wait()
            return True
        left = deadline - self._clock()
        if left <= 0 or _past(ahead.at, deadline):  # this slot goes after that one's
            return False
        waiting = asyncio.ensure_future(through.wait())
        timer = asyncio.ensure_future(self._sleep(left))
        try:
            await asyncio.wait((waiting, timer), return_when=asyncio.FIRST_COMPLETED)
        finally:
            waiting.cancel()
            timer.cancel()
        return through.is_set()

    def use(self, slot: Reservation) -> None:
        """The request goes out in ``slot`` now: the minute's record counts it from now (or
        from its slot, on a clock behind it), and it, and every older slot, can no longer be
        given back."""
        self._sent.append(max(self._clock(), slot.at))
        for index, open_slot in enumerate(self._open):
            if open_slot is slot:
                del self._open[: index + 1]
                return

    def release(self, slot: Reservation) -> None:
        """Give back a slot no request went out in.

        Each request still waiting behind it moves one place forward in the queue, the first
        into this slot's place; one still asleep until its slot takes that place's time too.
        (One already awake goes when the requests ahead of it and the minute let it, whatever
        the time.) The given-back slot ends up behind them; at the end of the queue it is
        removed, and the schedule goes back to before that place.

        Of the sleeping requests moved to an earlier time, only the first is woken here, to
        sleep until its new time; each of the others is woken by the one asleep ahead of it
        when that one wakes (``_wake_next``), so a long queue costs no more sleeps. One moved
        to a later time (into a slot the minute held back) is woken at once, as it may have to
        give up. A release takes time in proportion to the requests waiting behind the slot,
        some 0.3 microseconds each.
        """
        index = next((i for i, open_slot in enumerate(self._open) if open_slot is slot), None)
        if index is None or slot.released:
            return
        slot.released = True
        now = self._clock()
        asleep_ahead = False
        for later in range(index + 1, len(self._open)):
            waiter = self._open[later]
            if waiter.released:
                continue
            if waiter.through.is_set():  # out of `reserve`: it may go in its slot at once
                break
            self._open[index], self._open[later] = waiter, slot
            slot.undo, waiter.undo = waiter.undo, slot.undo  # the schedule stays with places
            index = later
            if waiter.wake is None:  # awake
                continue
            if waiter.at != slot.at:
                slot.at, waiter.at = waiter.at, slot.at
                waiter.wait = max(waiter.at, now) - waiter.asked
                if waiter.at > slot.at:
                    _rouse(waiter)
                else:
                    waiter.early = True
            if waiter.early and not asleep_ahead:
                _rouse(waiter)
            asleep_ahead = True
        while self._open and self._open[-1].released:  # undo the end of the schedule
            self._next, self._last = self._open.pop().undo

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


def _rouse(slot: Reservation) -> None:
    """Wake the request asleep in ``slot`` to sleep until its slot's time as it is now."""
    if slot.wake is not None and not slot.wake.done():
        slot.wake.set_result(False)


def _past(at: float, deadline: float | None) -> bool:
    return deadline is not None and at - deadline > _NEGLIGIBLE_S
