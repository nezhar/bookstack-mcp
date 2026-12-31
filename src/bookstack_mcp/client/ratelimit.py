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
import bisect
import time
from collections import deque
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, field

DEFAULT_REQUESTS_PER_MINUTE = 150
DEFAULT_BURST = 10
WINDOW_S = 60.0
_NEGLIGIBLE_S = 1e-6
_SPARE = 64
"""Places used, and numbers of requests no longer waiting, kept before the lists drop them."""

Clock = Callable[[], float]
Sleep = Callable[[float], Awaitable[None]]


@dataclass(eq=False)
class Reservation:
    """A request's slot: it may go at ``at``, after waiting ``wait`` seconds."""

    at: float
    """While the request sleeps in the queue, it goes at the time of the place it has come to
    instead (``TokenBucket._at``); ``at`` is brought up to date when it wakes."""
    wait: float
    asked: float
    """When the request asked for the slot, by the bucket's clock."""
    released: bool = False
    through: asyncio.Event = field(default_factory=asyncio.Event, repr=False)
    """Set once the request stops waiting in ``reserve``: its turn came, or it gave up."""
    wake: asyncio.Future[bool] | None = field(default=None, repr=False)
    """Set while the request sleeps until ``until``: done once it slept that long (``True``),
    or once it is woken to sleep until another time (``False``)."""
    until: float = field(default=0.0, repr=False)
    """When the sleeping request's sleep ends. Should its place's time be earlier, ``release``
    moved it forward meanwhile: the request asleep ahead of it wakes it when it wakes itself
    (``TokenBucket._wake_next``)."""
    number: int = field(default=-1, repr=False)
    """While the request waits in ``reserve``: its number in the order the waiting ones came."""
    place: int = field(default=-1, repr=False)
    """While the slot is held outside ``reserve``, or given back: its place in the queue."""


class _Marks:
    """Positions 0, 1, 2, ..., each marked or not. It counts the marks before a position and
    finds the n-th mark in time in proportion to the logarithm of their number (a Fenwick
    tree)."""

    def __init__(self, marks: Iterable[bool] = ()) -> None:
        self._marked = bytearray(marks)
        self._tree = [0, *self._marked]  # entry i (from 1) counts i & -i positions to i - 1
        for index in range(1, len(self._tree)):  # each entry adds into the next covering it
            parent = index + (index & -index)
            if parent < len(self._tree):
                self._tree[parent] += self._tree[index]
        self.total = sum(self._marked)

    def __getitem__(self, position: int) -> bool:
        return bool(self._marked[position])

    def __setitem__(self, position: int, mark: bool) -> None:
        if self._marked[position] == mark:
            return
        self._marked[position] = mark
        change = 1 if mark else -1
        self.total += change
        index = position + 1
        while index < len(self._tree):
            self._tree[index] += change
            index += index & -index

    def append(self, mark: bool) -> None:
        index = len(self._tree)
        count = int(mark)
        child = index - 1
        while child > index - (index & -index):
            count += self._tree[child]
            child -= child & -child
        self._tree.append(count)
        self._marked.append(mark)
        self.total += mark

    def pop(self) -> None:
        self._tree.pop()
        self.total -= self._marked.pop()

    def count(self, end: int) -> int:
        """The marks before position ``end``."""
        count, index = 0, min(end, len(self._marked))
        while index > 0:
            count += self._tree[index]
            index -= index & -index
        return count

    def find(self, rank: int, *, marked: bool = True) -> int:
        """The position of the mark with ``rank`` marks before it, or with ``marked=False`` of
        the unmarked position with ``rank`` unmarked ones before it; the length when there
        are not that many."""
        position, step = 0, 1 << len(self._marked).bit_length()
        while step:
            index = position + step
            if index < len(self._tree):
                here = self._tree[index] if marked else step - self._tree[index]
                if here <= rank:
                    position = index
                    rank -= here
            step >>= 1
        return position


class TokenBucket:
    """Holds up to ``burst`` tokens, refilled continuously at ``requests_per_minute``, and
    lets no more than ``requests_per_minute`` requests go in any 60 s.

    Each request reserves the time its token comes, in arrival order, and then sleeps until
    then. The reservation is made at once, without a lock, so a request knows its whole wait,
    including the requests queued ahead of it, before it starts waiting. A slot that goes
    unused (its waiter was cancelled, or a retry was dropped) is given back: the requests
    still waiting behind it each move one place forward, so none is overtaken by a newer one
    and no time is lost, and the place this frees at the end of the queue is removed. (Only a
    place before a slot held outside ``reserve`` stays given back, for the next request to
    take if it is still to come.)

    The queue is a list of places, one for each slot reserved and not yet used, each with its
    slot's time and the schedule from before it. A slot held outside ``reserve``, or given
    back, keeps its place; the requests still waiting in ``reserve`` have the other places, in
    the order they came: the n-th of them the n-th such place, and one asleep goes at its
    place's time. So a slot given back moves the requests behind it without touching them: it
    leaves their order, and the last of their places is marked given back. Which places and
    which requests are which is counted in trees (``_Marks``), so a release takes time in
    proportion to the logarithm of the queue's length, not to the requests behind the slot.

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
        # The queue's places, from `_head` on, oldest first; those before `_head` were used.
        self._head = 0
        self._times: list[float] = []
        """When each place's slot comes: never earlier than the place's before it."""
        self._undo: list[tuple[float, float]] = []
        """The schedule before each place was added: ``_next`` and ``_last``."""
        self._kept: list[Reservation | None] = []
        """The slot keeping each place, held outside ``reserve`` or given back; ``None`` for
        the places of the requests waiting in ``reserve``."""
        self._taken = _Marks()
        """The places of the requests waiting in ``reserve``."""
        self._held = _Marks()
        """The places of the slots held outside ``reserve``."""
        # The requests waiting in `reserve`, by number, in the order they came.
        self._waiters: list[Reservation | None] = []
        """``None`` for a number whose request no longer waits."""
        self._waiting = _Marks()
        """The numbers of the requests waiting in ``reserve``."""
        self._asleep = _Marks()
        """The numbers of those asleep until their places' times."""

    def _book(self, max_wait: float | None) -> Reservation | None:
        now = self._clock()
        place = self._given_back(now)  # goes first, if it comes in time
        if place is not None and (max_wait is None or self._times[place] - now <= max_wait):
            if (given_back := self._kept[place]) is not None:
                given_back.place = -1  # out of the queue: a new slot takes its place
            self._kept[place] = None
            self._taken[place] = True
            at = self._times[place]
            return self._join(Reservation(at, at - now, now))
        at = max(now, self._last, self._next - (self.burst - 1) * self._interval)
        ahead = self._minute_ahead()
        if ahead is not None:  # the minute's quota: wait until a minute after that request
            at = max(at, ahead + WINDOW_S)
        wait = at - now
        if wait < _NEGLIGIBLE_S:  # rounding in the schedule, not a wait
            wait = 0.0
        if max_wait is not None and wait > max_wait:
            return None
        self._times.append(at)
        self._undo.append((self._next, self._last))
        self._kept.append(None)
        self._taken.append(True)
        self._held.append(False)
        self._next = max(self._next, at) + self._interval
        self._last = at
        return self._join(Reservation(at, wait, now))

    def _join(self, slot: Reservation) -> Reservation:
        """Add ``slot``'s request to the end of those waiting in ``reserve``: no request waits
        behind its place."""
        slot.number = len(self._waiters)
        self._waiters.append(slot)
        self._waiting.append(True)
        self._asleep.append(False)
        return slot

    def _given_back(self, now: float) -> int | None:
        """The first place given back and still to come that no request waits behind: a new
        request in it would go before those. (``release`` moves the waiting ones forward, so
        only places before a slot held outside ``reserve`` stay given back.)"""
        start = self._head
        if self._taken.total:
            start = self._taken.find(self._taken.total - 1) + 1  # past the last waiting one
        if start == len(self._times):  # what follows the requests waiting is all used
            return None
        start = bisect.bisect_left(self._times, now, start)
        # From `start` on, places are held or given back: the first not held.
        place = self._held.find(start - self._held.count(start), marked=False)
        return place if place < len(self._times) else None

    def _minute_ahead(self) -> float | None:
        """When the request ``requests_per_minute`` places ahead of a new one went, or is to go,
        counting the requests that went and then the places still in the queue; ``None``
        while there are fewer."""
        places = len(self._times) - self._head
        if places >= self._quota:
            place = len(self._times) - self._quota
            kept = self._kept[place]
            return self._at(kept if kept is not None else self._waiter(self._taken.count(place)))
        back = self._quota - places
        return self._sent[-back] if len(self._sent) >= back else None

    def _waiter(self, rank: int) -> Reservation:
        """The request waiting in ``reserve`` with ``rank`` such requests ahead of it."""
        waiter = self._waiters[self._waiting.find(rank)]
        assert waiter is not None  # noqa: S101 - a number marked waiting has its request
        return waiter

    def _place(self, slot: Reservation) -> int:
        """The place of ``slot``, whose request waits in ``reserve``."""
        return self._taken.find(self._waiting.count(slot.number))

    def _at(self, slot: Reservation) -> float:
        """When ``slot``'s request may go: for one asleep in the queue, its place's time."""
        if slot.number >= 0 and self._asleep[slot.number]:
            return self._times[self._place(slot)]
        return slot.at

    def _waiting_ahead(self, slot: Reservation) -> Reservation | None:
        """The nearest slot before ``slot`` whose request still waits in ``reserve``."""
        if slot.number < 0:  # a later slot was used, and took this one out of the queue
            return None
        rank = self._waiting.count(slot.number)
        return self._waiter(rank - 1) if rank else None

    def _next_asleep(self, number: int) -> Reservation | None:
        """The first request asleep in the queue whose number is ``number`` or more."""
        found = self._asleep.find(self._asleep.count(number))
        return self._waiters[found] if found < len(self._waiters) else None

    def _leave(self, slot: Reservation) -> None:
        """Take ``slot``'s request out of those waiting in ``reserve``; its place is left
        to the caller."""
        slot.at = self._at(slot)
        self._waiters[slot.number] = None
        self._waiting[slot.number] = False
        self._asleep[slot.number] = False
        slot.number = -1
        if len(self._waiters) > _SPARE and 2 * self._waiting.total < len(self._waiters):
            self._renumber()

    def _renumber(self) -> None:
        """Number the requests waiting anew from 0, dropping the numbers of the others."""
        waiters: list[Reservation | None] = []
        asleep: list[bool] = []
        for waiter in self._waiters:
            if waiter is not None:
                asleep.append(self._asleep[waiter.number])
                waiter.number = len(waiters)
                waiters.append(waiter)
        self._waiters = waiters
        self._waiting = _Marks([True] * len(waiters))
        self._asleep = _Marks(asleep)

    def _compact(self) -> None:
        """Drop the used places once they are as many as the places left."""
        cut = self._head
        if cut <= _SPARE or 2 * cut < len(self._times):
            return
        del self._times[:cut], self._undo[:cut], self._kept[:cut]
        for kept in self._kept:
            if kept is not None:
                kept.place -= cut
        self._taken = _Marks(kept is None for kept in self._kept)
        self._held = _Marks(kept is not None and not kept.released for kept in self._kept)
        self._head = 0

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
        waits. A waiter that is cancelled gives its slot back.
        """
        slot = self._book(max_wait)
        if slot is None:
            return None
        deadline = None if max_wait is None else self._clock() + max_wait
        try:
            if slot.wait:
                await self._nap(slot)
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
            self._keep(slot)
        except BaseException:
            self.release(slot)
            raise
        finally:
            slot.through.set()
        return slot

    def _keep(self, slot: Reservation) -> None:
        """Hold ``slot``'s place for it outside ``reserve``, until it is used or given back:
        the requests behind it no longer move past it."""
        if slot.number < 0:  # a later slot was used, and took this one out of the queue
            return
        place = self._place(slot)
        self._leave(slot)
        self._kept[place] = slot
        slot.place = place
        self._taken[place] = False
        self._held[place] = True

    async def _nap(self, slot: Reservation) -> None:
        """Sleep until the slot comes. Should ``release`` move the request forward meanwhile,
        the request is woken through ``slot.wake`` (by ``release``, or by the request asleep
        ahead of it), and then sleeps until its new place's time instead.

        The sleep runs in a task of its own, raced against ``slot.wake`` (as in
        ``_wait_through``), so waking the request never touches its task: a cancel of the
        request reaches it as in any other wait. That task starts at once, so the sleep starts
        in the same step as it would in this task.
        """
        loop = asyncio.get_running_loop()
        seconds, until = slot.wait, slot.at
        reserved = noticed = slot.at
        self._asleep[slot.number] = True
        try:
            while True:
                slot.until = until
                wake = slot.wake = loop.create_future()
                alarm = asyncio.Task(self._alarm(seconds, wake), loop=loop, eager_start=True)
                try:
                    slept = await wake
                finally:
                    alarm.cancel()
                    slot.wake = None
                now, at = self._clock(), self._at(slot)
                if at != until:  # moved forward meanwhile
                    noticed = now
                seconds = at - now
                if slept or seconds < _NEGLIGIBLE_S:  # a move only ever brings its time on
                    self._wake_next(slot)
                    return
                until = at
        finally:
            slot.at = self._at(slot)
            if slot.number >= 0:
                self._asleep[slot.number] = False
            if slot.at != reserved:  # moved: it waited until then, or until it found the move
                slot.wait = max(slot.at, noticed) - slot.asked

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
        an earlier place and left it asleep: it cannot go before this one, so it is woken in
        time. Each of those sleeping behind it is woken in turn as the one ahead wakes."""
        if slot.number < 0:  # a later slot was used, and took this one out of the queue
            return
        later = self._next_asleep(slot.number + 1)
        if later is not None and self._at(later) < later.until:
            _rouse(later)

    async def _wait_through(self, ahead: Reservation, deadline: float | None) -> bool:
        """Wait until the request in ``ahead`` stops waiting in ``reserve``, but not past
        ``deadline``: ``False`` when it would not be through by then."""
        through = ahead.through
        if deadline is None:
            await through.wait()
            return True
        left = deadline - self._clock()
        if left <= 0 or _past(self._at(ahead), deadline):  # this slot goes after that one's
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
        self._sent.append(max(self._clock(), self._at(slot)))
        if slot.place >= 0:
            end = slot.place + 1
        elif slot.number >= 0:
            end = self._place(slot) + 1
        else:  # used already, or taken out of the queue by a later slot's use
            return
        for place in range(self._head, end):
            if (kept := self._kept[place]) is not None:
                kept.place = -1
                self._kept[place] = None
                self._held[place] = False
            else:  # a request still waiting in `reserve` goes on outside the queue
                self._leave(self._waiter(0))
                self._taken[place] = False
        self._head = end
        self._compact()

    def release(self, slot: Reservation) -> None:
        """Give back a slot no request went out in.

        Each request still waiting behind it, up to a slot held outside ``reserve``, moves one
        place forward in the queue, the first into this slot's place; one still asleep goes
        at its new place's time. (One already awake goes when the requests ahead of it and the
        minute let it, whatever the time.) The last of their places is the one given back; at
        the end of the queue it is removed, and the schedule goes back to before that place.

        The requests are not touched for it: the slot leaves their order, and that last place
        is marked given back. Of the sleeping requests moved, only the first is woken here, to
        sleep until its new time; each of the others is woken by the one asleep ahead of it
        when that one wakes (``_wake_next``), so a long queue costs no more sleeps. A release
        takes time in proportion to the logarithm of the queue's length.
        """
        if slot.released:
            return
        if slot.number >= 0:  # waiting in `reserve`
            place = self._place(slot)
            self._leave(slot)
        elif slot.place >= 0:  # held outside `reserve`: the requests behind it move in
            place = slot.place
            self._kept[place] = None
            self._held[place] = False
            self._taken[place] = True
        else:  # used, or taken out of the queue by a later slot's use
            return
        slot.released = True
        end = self._held.find(self._held.count(place))  # the next slot held, or the end
        last = self._taken.find(self._taken.count(end) - 1)
        self._kept[last] = slot
        self._taken[last] = False
        slot.place = last
        slot.at = self._times[last]
        self._wake_first(place, end)
        while len(self._times) > self._head and (kept := self._kept[-1]) is not None:
            if not kept.released:
                break
            kept.place = -1  # the end of the queue: undo the schedule
            self._next, self._last = self._undo.pop()
            self._times.pop()
            self._kept.pop()
            self._taken.pop()
            self._held.pop()
        if self._head == len(self._times):
            self._clear()

    def _clear(self) -> None:
        """Drop the used places and the numbers no longer waiting: the queue is empty, so
        nothing refers to them."""
        self._head = 0
        self._times, self._undo, self._kept, self._waiters = [], [], [], []
        self._taken, self._held, self._waiting, self._asleep = (_Marks() for _ in range(4))

    def _wake_first(self, place: int, end: int) -> None:
        """Wake the first request asleep in the places from ``place`` up to ``end``, if it
        moved to an earlier time than it sleeps until."""
        rank = self._taken.count(place)
        if rank == self._waiting.total:
            return
        first = self._next_asleep(self._waiting.find(rank))
        if first is None:
            return
        moved_to = self._place(first)
        if moved_to < end and self._times[moved_to] < first.until:
            _rouse(first)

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
    """Wake the request asleep in ``slot`` to sleep until its place's time as it is now."""
    if slot.wake is not None and not slot.wake.done():
        slot.wake.set_result(False)


def _past(at: float, deadline: float | None) -> bool:
    return deadline is not None and at - deadline > _NEGLIGIBLE_S
