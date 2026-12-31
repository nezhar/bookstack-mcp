"""Retries and rate limiting of BookStackClient, with an injected clock and sleep.

The responses are canned through httpx2.MockTransport: these tests check the client's policy,
never how BookStack answers.
"""

import asyncio
import contextlib
import io
import logging
import random
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

import httpx2
import pytest

from bookstack_mcp.client import (
    BookStackClient,
    BookStackRateLimited,
    BookStackServerError,
    BookStackUnavailable,
    BookStackValidationError,
)
from bookstack_mcp.client.ratelimit import WINDOW_S, TokenBucket
from bookstack_mcp.client.retry import RetryPolicy

from .growth import assert_linear
from .virtual_time import on_virtual_time, stall

Handler = Callable[[httpx2.Request], httpx2.Response]


@pytest.fixture(autouse=True)
async def ends_in_time() -> AsyncIterator[None]:
    """Fail a test that would wait for good, as on a sleep whose waiter is never told it
    ended: the fake clocks here take no real time, so after 10 s every task of the test's
    loop is cancelled. (A test on its own virtual-time loop fails as that loop would wait.)"""
    loop = asyncio.get_running_loop()
    stuck: list[bool] = []

    def cancel_all() -> None:
        stuck.append(True)
        for task in asyncio.all_tasks(loop):
            task.cancel()

    watchdog = loop.call_later(10, cancel_all)
    yield
    watchdog.cancel()
    assert not stuck, "the test did not end within 10 s"


class FakeTime:
    """A clock that only moves when something sleeps."""

    def __init__(self) -> None:
        self.now = 1000.0
        self.sleeps: list[float] = []

    def clock(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


class GatedTime(FakeTime):
    """A clock whose sleeps block until the test opens the gate, so that waiters overlap.

    A sleep the gate stays shut on fails after 10 s, so that a request that never ends (one
    that took its cancel back) fails its test, rather than hanging it or its teardown.
    """

    def __init__(self) -> None:
        super().__init__()
        self.gate = asyncio.Event()

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        async with asyncio.timeout(10):
            await self.gate.wait()


class JumpyTime(FakeTime):
    """Sleeps may overrun, as when the machine is suspended: each sleep moves the clock on by
    the next of `overruns` on top of what was asked."""

    def __init__(self, *overruns: float) -> None:
        super().__init__()
        self.overruns = list(overruns)

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds + (self.overruns.pop(0) if self.overruns else 0.0)


class SteppedTime(FakeTime):
    """Each sleeper wakes once the test moves the clock to its time, or past it as a stalled
    event loop does; those due wake one after the other, earliest first."""

    def __init__(self) -> None:
        super().__init__()
        self.sleepers: list[tuple[float, asyncio.Future[None]]] = []

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        woken = asyncio.get_running_loop().create_future()
        self.sleepers.append((self.now + seconds, woken))
        await woken

    async def move_to(self, now: float) -> None:
        self.now = now
        for sleeper in sorted((s for s in self.sleepers if s[0] <= now), key=lambda s: s[0]):
            self.sleepers.remove(sleeper)
            sleeper[1].set_result(None)
            for _ in range(5):  # let it run on before the next one wakes
                await asyncio.sleep(0)


class Script:
    """Answers with the given responses in order (the last one repeats) and records requests."""

    def __init__(self, *responses: httpx2.Response | Exception) -> None:
        self.responses = list(responses)
        self.requests: list[httpx2.Request] = []

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        request.read()
        self.requests.append(request)
        index = min(len(self.requests) - 1, len(self.responses) - 1)
        response = self.responses[index]
        if isinstance(response, Exception):
            raise response
        return response


def make_client(
    handler: Handler, fake: FakeTime, *, jitter: float = 0.0, **kwargs: Any
) -> BookStackClient:
    return BookStackClient(
        "https://docs.example.com",
        "tid",
        "tsecret",
        transport=httpx2.MockTransport(handler),
        retry=RetryPolicy(random=lambda: jitter),
        clock=fake.clock,
        sleep=fake.sleep,
        **kwargs,
    )


OK = httpx2.Response(200, json={"ok": True})


def status(code: int, **headers: str) -> httpx2.Response:
    return httpx2.Response(code, json={"error": {"message": "nope"}}, headers=headers)


# Retries.


async def test_429_then_200_waits_retry_after() -> None:
    fake = FakeTime()
    script = Script(status(429, **{"Retry-After": "3"}), OK)
    async with make_client(script, fake) as client:
        assert await client.get_json("/pages/1") == {"ok": True}
    assert len(script.requests) == 2
    assert fake.sleeps == [pytest.approx(3.25)]  # Retry-After plus 250 ms margin


async def test_429_is_retried_for_post() -> None:
    fake = FakeTime()
    script = Script(status(429, **{"Retry-After": "1"}), OK)
    async with make_client(script, fake) as client:
        assert await client.post_json("/pages", {"name": "x"}) == {"ok": True}
    assert len(script.requests) == 2
    assert script.requests[0].content == script.requests[1].content


async def test_429_uses_ratelimit_reset_when_no_retry_after() -> None:
    fake = FakeTime()
    script = Script(status(429, **{"X-RateLimit-Reset": "0"}), OK)  # already past
    async with make_client(script, fake) as client:
        await client.get_json("/pages/1")
    assert fake.sleeps == [pytest.approx(0.25)]


async def test_429_without_hint_uses_backoff() -> None:
    fake = FakeTime()
    script = Script(status(429), OK)
    async with make_client(script, fake) as client:
        await client.get_json("/pages/1")
    assert fake.sleeps == [0.5]


async def test_post_503_is_not_retried() -> None:
    fake = FakeTime()
    script = Script(status(503), OK)
    async with make_client(script, fake) as client:
        with pytest.raises(BookStackServerError):
            await client.post_json("/pages", {"name": "x"})
    assert len(script.requests) == 1
    assert fake.sleeps == []


async def test_put_timeout_is_not_retried() -> None:
    fake = FakeTime()
    script = Script(httpx2.ReadTimeout("slow"), OK)
    async with make_client(script, fake) as client:
        with pytest.raises(BookStackUnavailable):
            await client.put_json("/pages/1", {"name": "x"})
    assert len(script.requests) == 1


async def test_get_503_is_tried_4_times_with_doubling_backoff() -> None:
    fake = FakeTime()
    script = Script(status(503))
    async with make_client(script, fake) as client:
        with pytest.raises(BookStackServerError):
            await client.get_json("/pages/1")
    assert len(script.requests) == 4
    assert fake.sleeps == [0.5, 1.0, 2.0]


@pytest.mark.parametrize("code", [500, 502, 503, 504])
async def test_get_5xx_retried(code: int) -> None:
    fake = FakeTime()
    script = Script(status(code), OK)
    async with make_client(script, fake) as client:
        assert await client.get_json("/pages/1") == {"ok": True}
    assert len(script.requests) == 2


async def test_get_501_is_not_retried() -> None:
    fake = FakeTime()
    script = Script(status(501), OK)
    async with make_client(script, fake) as client:
        with pytest.raises(BookStackServerError):
            await client.get_json("/pages/1")
    assert len(script.requests) == 1


@pytest.mark.parametrize(
    "exc", [httpx2.ConnectError("refused"), httpx2.ReadTimeout("slow")], ids=type
)
async def test_get_connection_errors_and_timeouts_retried(exc: Exception) -> None:
    fake = FakeTime()
    script = Script(exc, OK)
    async with make_client(script, fake) as client:
        assert await client.get_text("/pages/1/export/markdown", max_bytes=100) == '{"ok":true}'
    assert len(script.requests) == 2


async def test_client_errors_are_not_retried() -> None:
    fake = FakeTime()
    script = Script(status(422), OK)
    async with make_client(script, fake) as client:
        with pytest.raises(BookStackValidationError):
            await client.get_json("/pages/1")
    assert len(script.requests) == 1


async def test_503_retry_after_is_honoured() -> None:
    fake = FakeTime()
    script = Script(status(503, **{"Retry-After": "2"}), OK)
    async with make_client(script, fake) as client:
        await client.get_json("/pages/1")
    assert fake.sleeps == [pytest.approx(2.25)]


async def test_server_wait_past_the_budget_ends_the_retries() -> None:
    fake = FakeTime()
    script = Script(status(429, **{"Retry-After": "100"}))
    async with make_client(script, fake) as client:
        with pytest.raises(BookStackRateLimited):
            await client.get_json("/pages/1")
    # Asking again before the server's 100 s would only be refused, so the error surfaces.
    assert fake.sleeps == []
    assert len(script.requests) == 1


async def test_budget_stops_early_when_backoff_would_pass_it() -> None:
    fake = FakeTime()
    # 20 s server wait, then backoff of 1 s fits (21 s), then an 8.75 s server wait fits the
    # 9 s left and the 4th attempt succeeds.
    script = Script(
        status(429, **{"Retry-After": "19.75"}),
        status(503),
        status(429, **{"Retry-After": "8.5"}),
        OK,
    )
    async with make_client(script, fake) as client:
        assert await client.get_json("/pages/1") == {"ok": True}
    assert fake.sleeps == [pytest.approx(20.0), 1.0, pytest.approx(8.75)]
    # A 9.5 s server wait would pass the 9 s left: the 429 surfaces instead.
    fake = FakeTime()
    script = Script(
        status(429, **{"Retry-After": "19.75"}),
        status(503),
        status(429, **{"Retry-After": "9.25"}),
        OK,
    )
    async with make_client(script, fake) as client:
        with pytest.raises(BookStackRateLimited):
            await client.get_json("/pages/1")
    assert fake.sleeps == [pytest.approx(20.0), 1.0]
    assert len(script.requests) == 3

    policy = RetryPolicy(random=lambda: 0.0)
    error = BookStackServerError("x", status=503)
    assert policy.delay("GET", error, attempt=1, spent_s=29.0) == 0.5
    # A backoff wait that would pass the budget is not taken.
    assert policy.delay("GET", error, attempt=2, spent_s=29.5) is None
    assert policy.delay("GET", error, attempt=1, spent_s=30.0) is None


async def test_budget_surfaces_error_at_once() -> None:
    fake = FakeTime()
    script = Script(status(429, **{"Retry-After": "29.5"}), status(503))
    async with make_client(script, fake) as client:
        with pytest.raises(BookStackServerError):
            await client.get_json("/pages/1")
    # 29.75 s waited; a 1 s backoff would pass 30 s, so the 503 surfaces without a third try.
    assert fake.sleeps == [pytest.approx(29.75)]
    assert len(script.requests) == 2


class SlowServer:
    """Never answers: each attempt runs out its read timeout on the fake clock."""

    def __init__(self, fake: FakeTime) -> None:
        self.fake = fake
        self.timeouts: list[float] = []

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        timeout = request.extensions["timeout"]["read"]
        self.timeouts.append(timeout)
        self.fake.now += timeout
        raise httpx2.ReadTimeout("slow")


async def test_a_timed_out_read_is_not_retried_past_the_budget() -> None:
    fake = FakeTime()
    server = SlowServer(fake)
    async with make_client(server, fake) as client:
        with pytest.raises(BookStackUnavailable):
            await client.get_json("/pages/1")
    # The first attempt used up the 30 s budget, so the call ends with it.
    assert server.timeouts == [30.0]
    assert fake.now - 1000.0 == pytest.approx(30.0)


async def test_retries_of_timed_out_reads_fit_the_budget() -> None:
    fake = FakeTime()
    server = SlowServer(fake)
    async with make_client(server, fake, timeout=10.0) as client:
        with pytest.raises(BookStackUnavailable):
            await client.get_json("/pages/1")
    # 10 s, 0.5 s backoff, 10 s, 1 s backoff, then only 8.5 s are left of the budget.
    assert server.timeouts == [10.0, 10.0, pytest.approx(8.5)]
    assert fake.now - 1000.0 == pytest.approx(30.0)


class Timeouts(Script):
    """A script that also records each attempt's read timeout."""

    def __init__(self, *responses: httpx2.Response | Exception) -> None:
        super().__init__(*responses)
        self.timeouts: list[float] = []

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        self.timeouts.append(request.extensions["timeout"]["read"])
        return super().__call__(request)


@pytest.mark.parametrize("method", ["POST", "PUT"])
async def test_a_retried_write_keeps_the_full_timeout(method: str) -> None:
    # A 429 is refused before BookStack runs the route, so the write is sent again. The retry
    # may store the page; cutting its timeout to what is left of the budget would report a
    # stored write as failed, and the model might write it again.
    fake = FakeTime()
    script = Timeouts(status(429, **{"Retry-After": "28"}), OK)
    async with make_client(script, fake) as client:
        send = client.post_json if method == "POST" else client.put_json
        assert await send("/pages", {"name": "x"}) == {"ok": True}
    assert script.timeouts == [30.0, 30.0]


@pytest.mark.parametrize("answer", [status(503), status(502), httpx2.ConnectError("refused")])
async def test_a_retried_read_with_its_own_timeout_keeps_it(
    answer: httpx2.Response | Exception,
) -> None:
    # An export gets 120 s: BookStack renders a PDF before it answers. A retry after a quick
    # failure needs as long, not what is left of the 30 s budget.
    fake = FakeTime()
    script = Timeouts(answer, httpx2.Response(200, content=b"%PDF"))
    async with make_client(script, fake) as client:
        pdf = await client.get_bytes("/pages/1/export/pdf", 100, timeout=120, resend_slow=False)
    assert pdf == b"%PDF"
    assert script.timeouts == [120.0, 120.0]


async def test_a_retried_read_gets_what_is_left_of_the_budget() -> None:
    fake = FakeTime()
    script = Timeouts(status(429, **{"Retry-After": "28"}), OK)
    async with make_client(script, fake) as client:
        assert await client.get_json("/pages/1") == {"ok": True}
    assert script.timeouts == [30.0, pytest.approx(1.75)]


def test_backoff_steps_and_cap() -> None:
    policy = RetryPolicy(random=lambda: 0.0)
    assert [policy.backoff(n) for n in range(1, 8)] == [0.5, 1, 2, 4, 8, 8, 8]


@pytest.mark.parametrize("attempt", [1, 2, 3, 4, 5, 6])
def test_jitter_stays_within_25_percent(attempt: int) -> None:
    rng = random.Random(attempt)  # noqa: S311 - jitter, not crypto
    policy = RetryPolicy(random=rng.random)
    base = RetryPolicy(random=lambda: 0.0).backoff(attempt)
    for _ in range(500):
        assert base <= policy.backoff(attempt) <= base * 1.25
    assert RetryPolicy(random=lambda: 1.0).backoff(attempt) == base * 1.25


async def test_retry_is_logged(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger="bookstack_mcp.client.http")
    fake = FakeTime()
    script = Script(status(503), OK)
    async with make_client(script, fake) as client:
        await client.get_json("/pages/1", {"q": "secret_query"})
    retries = [r for r in caplog.records if r.getMessage() == "bookstack retry"]
    [retry] = retries
    assert retry.levelno == logging.INFO
    assert retry.__dict__["method"] == "GET"
    assert retry.__dict__["path"] == "/api/pages/1"
    assert retry.__dict__["status"] == 503
    assert retry.__dict__["attempt"] == 1
    assert retry.__dict__["retry_in_ms"] == 500
    requests = [r for r in caplog.records if r.getMessage() == "bookstack request"]
    assert [r.__dict__["attempt"] for r in requests] == [1, 2]
    assert "secret_query" not in caplog.text


async def test_connection_retry_logged_without_status(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger="bookstack_mcp.client.http")
    fake = FakeTime()
    async with make_client(Script(httpx2.ConnectError("x"), OK), fake) as client:
        await client.get_json("/pages/1")
    [retry] = [r for r in caplog.records if r.getMessage() == "bookstack retry"]
    assert "status" not in retry.__dict__


# Uploads.


async def test_upload_429_rewinds_file_stream() -> None:
    fake = FakeTime()
    script = Script(status(429, **{"Retry-After": "1"}), OK)
    stream = io.BytesIO(b"image-bytes")
    async with make_client(script, fake) as client:
        await client.post_multipart(
            "/image-gallery", {"type": "gallery"}, {"image": ("a.png", stream)}
        )
    assert len(script.requests) == 2
    assert b"image-bytes" in script.requests[1].content


class OneShotStream(io.RawIOBase):
    def __init__(self, data: bytes) -> None:
        self._data = io.BytesIO(data)

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return False

    def readinto(self, buffer: Any) -> int:
        chunk = self._data.read(len(buffer))
        buffer[: len(chunk)] = chunk
        return len(chunk)


async def test_upload_with_unseekable_stream_is_not_retried() -> None:
    fake = FakeTime()
    script = Script(status(429, **{"Retry-After": "1"}), OK)
    async with make_client(script, fake) as client:
        with pytest.raises(BookStackRateLimited):
            await client.post_multipart(
                "/attachments", {"name": "a"}, {"file": ("a.bin", OneShotStream(b"data"))}
            )
    assert len(script.requests) == 1


class ReadOnlyStream:
    """A file object with only read(): no seekable(), tell() or seek()."""

    def __init__(self, data: bytes) -> None:
        self._data = io.BytesIO(data)

    def read(self, size: int = -1) -> bytes:
        return self._data.read(size)


async def test_upload_from_a_read_only_object_is_sent_once() -> None:
    fake = FakeTime()
    script = Script(status(429, **{"Retry-After": "1"}), OK)
    stream: Any = ReadOnlyStream(b"data")
    async with make_client(script, fake) as client:
        with pytest.raises(BookStackRateLimited):
            await client.post_multipart("/attachments", {"name": "a"}, {"file": ("a.bin", stream)})
    assert len(script.requests) == 1
    assert b"data" in script.requests[0].content


async def test_upload_from_bytes_is_retried_on_429() -> None:
    fake = FakeTime()
    script = Script(status(429), OK)
    async with make_client(script, fake) as client:
        await client.post_multipart("/attachments", {"name": "a"}, {"file": ("a.bin", b"data")})
    assert len(script.requests) == 2
    assert b"data" in script.requests[1].content


async def test_upload_503_is_not_retried() -> None:
    fake = FakeTime()
    script = Script(status(503), OK)
    async with make_client(script, fake) as client:
        with pytest.raises(BookStackServerError):
            await client.post_multipart("/attachments", {"name": "a"}, {"file": b"data"})
    assert len(script.requests) == 1


# Rate limiter.


async def ended(*cancelled: asyncio.Future[Any]) -> None:
    """Wait until the cancelled requests end; fail should one take its cancel back and sleep
    on, as on a gate not yet open."""
    _, pending = await asyncio.wait(cancelled, timeout=2)
    assert not pending, f"{len(pending)} cancelled request(s) did not end"


async def test_bucket_allows_burst_of_10_then_one_every_0_4_s() -> None:
    fake = FakeTime()
    bucket = TokenBucket(150, clock=fake.clock, sleep=fake.sleep)
    for _ in range(10):
        assert await bucket.acquire() == 0
    assert fake.sleeps == []
    for _ in range(140):
        await bucket.acquire()
    assert all(s == pytest.approx(0.4) for s in fake.sleeps)


async def test_bucket_never_sends_more_than_the_rate_in_any_minute() -> None:
    # After an idle spell the burst of 10 goes at once; the bucket alone would then let 150
    # more through within the same minute (160 in all, past BookStack's limit when the
    # setting matches it). The rate is a hard cap: at most 150 in any 60 s.
    fake = FakeTime()
    bucket = TokenBucket(150, clock=fake.clock, sleep=fake.sleep)
    sent: list[float] = []
    for _ in range(400):
        await bucket.acquire()
        sent.append(fake.now)
    assert sent[:10] == [sent[0]] * 10
    assert all(later - earlier >= 60.0 for earlier, later in zip(sent, sent[150:], strict=False))
    # The cap costs no throughput: 400 requests take as long as 400 at 150 per minute.
    assert sent[-1] - sent[0] < 160.0


async def test_bucket_refills_continuously_up_to_burst() -> None:
    fake = FakeTime()
    bucket = TokenBucket(60, clock=fake.clock, sleep=fake.sleep)
    for _ in range(10):
        await bucket.acquire()
    fake.now += 3.5  # 3.5 tokens back
    for _ in range(3):
        assert await bucket.acquire() == 0
    assert await bucket.acquire() == pytest.approx(0.5)
    fake.now += 3600  # long idle: capped at the burst of 10
    for _ in range(10):
        assert await bucket.acquire() == 0
    assert await bucket.acquire() == pytest.approx(1.0)


async def test_bucket_sleeps_once_per_request_on_a_clock_that_does_not_move() -> None:
    sleeps: list[float] = []

    async def sleep(seconds: float) -> None:
        sleeps.append(seconds)

    bucket = TokenBucket(150, clock=lambda: 0.0, sleep=sleep)
    for _ in range(12):
        await bucket.acquire()
    # Each request reserves its slot at once and sleeps once; as the clock stands still, the
    # twelfth reserves the slot after the eleventh's.
    assert sleeps == [pytest.approx(0.4), pytest.approx(0.8)]


def test_bucket_rejects_bad_rate() -> None:
    with pytest.raises(ValueError, match="requests_per_minute"):
        TokenBucket(0)


async def test_client_requests_go_through_the_limiter() -> None:
    fake = FakeTime()
    script = Script(OK)
    async with make_client(script, fake, requests_per_minute=60) as client:
        for _ in range(12):
            await client.get_json("/pages/1")
    assert len(script.requests) == 12
    assert fake.sleeps == [pytest.approx(1.0), pytest.approx(1.0)]


async def test_retries_take_tokens_too() -> None:
    fake = FakeTime()
    script = Script(status(503), OK)
    async with make_client(script, fake, requests_per_minute=60) as client:
        for _ in range(9):
            await client.get_json("/pages/1")  # 9 tokens
        await client.get_json("/pages/2")  # 503 (token 10), retry after 0.5 s
    # The retry found half a token after its 0.5 s backoff and waited 0.5 s more.
    assert fake.sleeps == [0.5, pytest.approx(0.5)]


async def test_waiting_for_a_retry_token_counts_against_the_budget() -> None:
    fake = FakeTime()
    script = Script(*[OK] * 9, status(503))
    async with make_client(script, fake, requests_per_minute=10) as client:
        for _ in range(9):
            await client.get_json("/pages/1")  # 9 of the minute's 10 requests
        with pytest.raises(BookStackServerError):
            await client.get_json("/pages/2")  # 503 with the 10th
    # The retry's token would come a minute after the first request, past the 30 s budget:
    # the 503 surfaces after the 0.5 s backoff instead of attempts a minute apart.
    assert fake.sleeps == [0.5]
    assert len(script.requests) == 10


async def test_token_wait_within_the_budget_is_taken() -> None:
    bucket_time = FakeTime()
    bucket = TokenBucket(60, burst=1, clock=bucket_time.clock, sleep=bucket_time.sleep)
    assert await bucket.acquire() == 0
    assert await bucket.acquire(max_wait=0.5) is None  # needs 1 s
    assert bucket_time.sleeps == []
    assert await bucket.acquire(max_wait=1.0) == pytest.approx(1.0)


async def test_a_bounded_token_wait_counts_the_requests_queued_ahead() -> None:
    gated = GatedTime()
    bucket = TokenBucket(60, burst=1, clock=gated.clock, sleep=gated.sleep)
    assert await bucket.acquire() == 0
    queued = [asyncio.create_task(bucket.acquire()) for _ in range(2)]
    await asyncio.sleep(0)  # both wait for their tokens now
    # The next token comes after the two queued requests have theirs, in 3 s: past 1.5 s, so
    # a retry with 1.5 s of budget left gives up at once instead of queueing behind them.
    retry = asyncio.create_task(bucket.acquire(max_wait=1.5))
    await asyncio.sleep(0)
    assert retry.done()
    assert retry.result() is None
    # With more budget it queues, and the wait it reports includes the queue.
    patient = asyncio.create_task(bucket.acquire(max_wait=5.0))
    await asyncio.sleep(0)
    gated.gate.set()
    assert await asyncio.gather(*queued) == [pytest.approx(1.0), pytest.approx(2.0)]
    assert await patient == pytest.approx(3.0)


async def test_cancelled_waiters_give_their_slots_back() -> None:
    gated = GatedTime()
    bucket = TokenBucket(150, clock=gated.clock, sleep=gated.sleep)
    for _ in range(10):
        assert await bucket.acquire() == 0
    waiters = [asyncio.create_task(bucket.acquire()) for _ in range(25)]
    await asyncio.sleep(0)  # all 25 wait for their slots
    for waiter in waiters:
        waiter.cancel()
    await ended(*waiters)
    gated.gate.set()
    # As if they had never queued: the next request waits one interval, not 26.
    assert await bucket.acquire() == pytest.approx(0.4)


async def test_a_slot_freed_inside_the_queue_moves_the_requests_behind_it_forward() -> None:
    gated = GatedTime()
    bucket = TokenBucket(60, burst=1, clock=gated.clock, sleep=gated.sleep)
    assert await bucket.acquire() == 0
    first, second, third = (asyncio.create_task(bucket.acquire()) for _ in range(3))
    await asyncio.sleep(0)  # slots in 1, 2 and 3 s
    second.cancel()
    await ended(second)
    late = asyncio.create_task(bucket.acquire())
    await asyncio.sleep(0)
    gated.gate.set()
    # The third request moves into the cancelled slot in 2 s, and the late one gets the
    # slot in 3 s that this frees, not a new one in 4 s.
    assert await asyncio.gather(first, third, late) == [
        pytest.approx(1.0),
        pytest.approx(2.0),
        pytest.approx(3.0),
    ]


async def test_a_request_behind_a_freed_slot_goes_before_a_new_one() -> None:
    gated = GatedTime()
    bucket = TokenBucket(60, burst=1, clock=gated.clock, sleep=gated.sleep)
    went: list[str] = []

    async def request(name: str) -> None:
        await bucket.acquire()
        went.append(name)

    assert await bucket.acquire() == 0
    first, second, third = (asyncio.create_task(request(n)) for n in ("1st", "2nd", "3rd"))
    await asyncio.sleep(0)  # slots in 1, 2 and 3 s
    second.cancel()
    await ended(second)
    late = asyncio.create_task(request("late"))
    await asyncio.sleep(0)
    gated.gate.set()  # all wake at once
    await asyncio.gather(first, third, late)
    assert went == ["1st", "3rd", "late"]


def test_slots_freed_inside_the_queue_cost_no_time() -> None:
    # 1 request a second; nine wait for their slots at 1 to 9 s, and three of them are
    # cancelled. The six left move forward and go at 1 to 6 s, in their order, rather than
    # at their own slots with gaps between; the next request gets the slot at 7 s.
    async def main() -> tuple[dict[int, float], float]:
        loop = asyncio.get_running_loop()
        bucket = TokenBucket(60, burst=1, clock=loop.time)
        went: dict[int, float] = {}

        async def request(number: int) -> None:
            await bucket.acquire()
            went[number] = loop.time()

        await bucket.acquire()  # goes at 0 s
        waiting = {n: asyncio.create_task(request(n)) for n in range(1, 10)}
        await asyncio.sleep(0.5)
        for number in (2, 5, 6):
            waiting.pop(number).cancel()
        await asyncio.gather(*waiting.values())
        await bucket.acquire()
        return went, loop.time()

    went, next_went = on_virtual_time(main)
    assert list(went) == [1, 3, 4, 7, 8, 9]
    assert list(went.values()) == pytest.approx([1, 2, 3, 4, 5, 6])
    assert next_went == pytest.approx(7)


def test_slots_given_back_one_by_one_cost_few_sleeps() -> None:
    # 1 request a second; 400 wait for their slots at 1 to 400 s, and the first 200 are
    # cancelled one after the other, each in a loop pass of its own. Every cancel moves all
    # the requests behind it one slot forward, but wakes only the first of them, to sleep
    # until its new time; each of the others is woken by the one ahead of it as that one
    # wakes. So the 200 left go at 1 to 200 s, with at most two sleeps per request (waking
    # all of them on every cancel starts some 30,000).
    async def main() -> tuple[list[float], int]:
        loop = asyncio.get_running_loop()
        sleeps = 0

        async def sleep(seconds: float) -> None:
            nonlocal sleeps
            sleeps += 1
            await asyncio.sleep(seconds)

        bucket = TokenBucket(60, burst=1, clock=loop.time, sleep=sleep)
        went: list[float] = []

        async def request() -> None:
            await bucket.acquire()
            went.append(loop.time())

        await bucket.acquire()  # goes at 0 s
        waiting = [asyncio.create_task(request()) for _ in range(400)]
        await asyncio.sleep(0)
        for task in waiting[:200]:
            task.cancel()
            await asyncio.sleep(0)
        async with asyncio.timeout(1000):
            await asyncio.gather(*waiting, return_exceptions=True)
        return went, sleeps

    went, sleeps = on_virtual_time(main)
    assert went == pytest.approx([float(second) for second in range(1, 201)])
    assert sleeps <= 2 * 400


def test_cancelling_the_front_half_of_a_long_queue_takes_time_in_proportion_to_it() -> None:
    # 1 request a second; a queue waits for its slots, and its first half is cancelled one
    # after the other, each in a loop pass of its own. Every cancel moves all the requests
    # behind it one place forward, yet must not take time for each of them: walking them took
    # 50 times as long for 2,000 waiting as for 250, some 0.5 s.
    def cancel_front_half(count: int) -> None:
        async def main() -> None:
            loop = asyncio.get_running_loop()
            bucket = TokenBucket(60, burst=1, clock=loop.time)
            await bucket.acquire()  # goes at 0 s
            waiting = [asyncio.create_task(bucket.acquire()) for _ in range(count)]
            await asyncio.sleep(0)
            for task in waiting[: count // 2]:
                task.cancel()
                await asyncio.sleep(0)
            for task in reversed(waiting):  # the rest from the back, which moves none
                task.cancel()
            await asyncio.gather(*waiting, return_exceptions=True)

        on_virtual_time(main)

    assert_linear(lambda count: count, cancel_front_half, size=250, max_size=250)


def test_a_request_that_stops_a_sleep_leaves_no_sleep_behind() -> None:
    # 1 request a second; four wait for their slots at 1 to 4 s. The first and the fourth
    # are cancelled, so the second and third move forward, to 1 and 2 s, and sleep anew. The
    # sleeps they stopped end with them, rather than run on until the old times: once the
    # third has gone, at 2 s, no task is left but the test's.
    async def main() -> tuple[float, set[asyncio.Task[Any]]]:
        loop = asyncio.get_running_loop()
        bucket = TokenBucket(60, burst=1, clock=loop.time)
        await bucket.acquire()  # goes at 0 s
        waiting = [asyncio.create_task(bucket.acquire()) for _ in range(4)]
        await asyncio.sleep(0.5)
        waiting[0].cancel()
        waiting[3].cancel()
        await asyncio.gather(*waiting, return_exceptions=True)
        went = loop.time()
        await asyncio.sleep(0)  # let the sleeps stopped last end
        return went, asyncio.all_tasks() - {asyncio.current_task()}

    went, left = on_virtual_time(main)
    assert went == pytest.approx(2)
    assert left == set()


@pytest.mark.parametrize("moved_first", [False, True])
async def test_a_request_cancelled_while_its_slot_moves_forward_is_still_cancelled(
    moved_first: bool,
) -> None:
    # The first request is cancelled, so the second and third move forward (the second is
    # woken for it); the third is cancelled too, before or after that move. It must end
    # cancelled, and the second must go in the first one's slot.
    gated = GatedTime()
    bucket = TokenBucket(60, burst=1, clock=gated.clock, sleep=gated.sleep)
    assert await bucket.acquire() == 0
    first, second, third = (asyncio.create_task(bucket.acquire()) for _ in range(3))
    await asyncio.sleep(0)  # slots in 1, 2 and 3 s
    first.cancel()
    if moved_first:
        await ended(first)
    third.cancel()
    await ended(first, third)
    assert first.cancelled()
    assert third.cancelled()
    gated.gate.set()
    assert await second == pytest.approx(1.0)
    assert await bucket.acquire() == pytest.approx(2.0)  # both other slots were given back


async def test_a_request_cancelled_before_its_slot_moves_forward_is_still_cancelled() -> None:
    # A request cancels its own task and then asks for a slot, as code does that cancels
    # itself and awaits once more; before it resumes, the request ahead of it is cancelled
    # too, so it moves into that one's slot. Both cancels reach it as one: moving it must
    # not take its own back and let it go.
    gated = GatedTime()
    bucket = TokenBucket(60, burst=1, clock=gated.clock, sleep=gated.sleep)
    assert await bucket.acquire() == 0
    ahead = asyncio.create_task(bucket.acquire())
    await asyncio.sleep(0)  # its slot is in 1 s

    async def cancelled_then_waits() -> float | None:
        ahead.cancel()  # it gives its slot back before this one resumes
        task = asyncio.current_task()
        assert task is not None
        task.cancel()
        return await bucket.acquire()  # its slot is in 2 s, then in 1 s

    request = asyncio.create_task(cancelled_then_waits())
    for _ in range(3):
        await asyncio.sleep(0)
    gated.gate.set()
    await ended(ahead, request)
    assert ahead.cancelled()
    assert request.cancelled()
    assert await bucket.acquire() == pytest.approx(1.0)  # both slots were given back


async def test_a_slot_held_outside_reserve_keeps_the_requests_behind_it_in_place() -> None:
    # Slots at 0 s (given back), 0 s (reserved, not yet used) and 1 s (waiting). The waiting
    # request does not move past the held slot, and a new request does not take the
    # given-back slot ahead of it either: it queues behind, at 2 s.
    gated = GatedTime()
    bucket = TokenBucket(60, burst=2, clock=gated.clock, sleep=gated.sleep)
    given_back, held = await bucket.reserve(), await bucket.reserve()
    assert given_back is not None and held is not None
    waiting = asyncio.create_task(bucket.acquire())
    await asyncio.sleep(0)
    bucket.release(given_back)
    bucket.release(given_back)  # a second time changes nothing
    new = asyncio.create_task(bucket.acquire())
    await asyncio.sleep(0)
    gated.gate.set()
    bucket.use(held)
    assert await asyncio.gather(waiting, new) == [pytest.approx(1.0), pytest.approx(2.0)]


async def test_a_cancelled_call_gives_its_queued_slots_back() -> None:
    gated = GatedTime()
    script = Script(OK)
    async with make_client(script, gated) as client:
        for _ in range(10):
            await client.get_json("/books")  # the burst
        call = asyncio.gather(*(client.get_json("/books") for _ in range(30)))
        await asyncio.sleep(0)  # all 30 wait for their slots
        call.cancel()
        await ended(call)
        with pytest.raises(asyncio.CancelledError):
            await call
        gated.gate.set()
        gated.sleeps.clear()
        await client.get_json("/books/1")
    assert gated.sleeps == [pytest.approx(0.4)]
    assert len(script.requests) == 11


async def test_a_retry_slot_dropped_past_the_budget_is_given_back() -> None:
    # The retry's token wait overruns by 30 s, past the budget, so the retry is not sent;
    # its slot must not count against the minute.
    fake = JumpyTime(0.0, 30.0)  # the backoff, then the retry's token wait
    script = Script(*[OK] * 9, status(503), OK)
    async with make_client(script, fake, requests_per_minute=11) as client:
        for _ in range(9):
            await client.get_json("/pages/1")
        with pytest.raises(BookStackServerError):
            await client.get_json("/pages/2")
        assert len(fake.sleeps) == 2
        # 10 of the minute's 11 requests went out, so the next one goes at once.
        await client.get_json("/pages/3")
    assert len(fake.sleeps) == 2
    assert len(script.requests) == 11


async def test_a_used_slot_cannot_be_given_back() -> None:
    # Both requests went out; giving their slots back afterwards (a cancel that comes too
    # late) must not free them for the next request, which would then break the minute's cap.
    fake = FakeTime()
    bucket = TokenBucket(2, burst=2, clock=fake.clock, sleep=fake.sleep)
    first, second = await bucket.reserve(), await bucket.reserve()
    assert first is not None and second is not None
    bucket.use(first)
    bucket.use(second)
    bucket.release(second)
    bucket.release(first)
    assert await bucket.acquire() == pytest.approx(60.0)


async def test_the_minute_counts_from_when_a_late_request_went() -> None:
    # The second request's sleep resumes 0.1 s late (a stalled event loop), so it goes at
    # 60.1 s; the third may go 60 s after that, not 60 s after the second's slot.
    fake = JumpyTime(0.1)
    bucket = TokenBucket(1, clock=fake.clock, sleep=fake.sleep)
    sent: list[float] = []
    for _ in range(3):
        await bucket.acquire()
        sent.append(fake.now - 1000)
    assert sent == [0.0, pytest.approx(60.1), pytest.approx(120.1)]


async def test_a_request_queued_behind_a_late_one_checks_the_minute_on_waking() -> None:
    # Both wait for their slots, at 60 s and 120 s. The first wakes 0.1 s late; the second,
    # waking on time, must wait until 60 s after the first really went.
    stepped = SteppedTime()
    bucket = TokenBucket(1, clock=stepped.clock, sleep=stepped.sleep)
    sent: list[float] = []

    async def request() -> None:
        await bucket.acquire()
        sent.append(stepped.now - 1000)

    await request()
    queued = [asyncio.create_task(request()) for _ in range(2)]
    await asyncio.sleep(0)
    await stepped.move_to(1060.1)
    await stepped.move_to(1120.0)
    assert sent == [0.0, pytest.approx(60.1)]
    await stepped.move_to(1120.1)
    await asyncio.gather(*queued)
    assert sent == [0.0, pytest.approx(60.1), pytest.approx(120.1)]


def late_by(*overruns: float) -> Callable[[float], Awaitable[None]]:
    """A sleep on the running loop whose first sleeps resume `overruns` seconds late."""
    pending = list(overruns)

    async def sleep(seconds: float) -> None:
        await asyncio.sleep(seconds + (pending.pop(0) if pending else 0.0))

    return sleep


def test_a_bounded_wait_gives_up_once_a_late_request_ahead_pushes_it_past_its_bound() -> None:
    # 1 request a minute. The request whose slot is at 60 s wakes 50 s late and goes at
    # 110 s. A retry with 30 s of budget asks at 100 s and gets the slot at 120 s, which the
    # minute then moves to 170 s: it gives the slot back at 120 s instead of waiting.
    async def main() -> tuple[Any, float, float]:
        loop = asyncio.get_running_loop()
        bucket = TokenBucket(1, burst=1, clock=loop.time, sleep=late_by(50))
        await bucket.acquire()  # goes at 0 s
        late = asyncio.create_task(bucket.acquire())
        await asyncio.sleep(100)
        retry = await bucket.reserve(max_wait=30)
        gave_up = loop.time()
        await late
        await bucket.acquire()
        return retry, gave_up, loop.time()

    retry, gave_up, next_went = on_virtual_time(main)
    assert retry is None
    assert gave_up <= 130
    assert next_went == pytest.approx(170)  # the slot was given back: not 230 s


def test_a_bounded_wait_gives_up_while_a_request_ahead_still_waits() -> None:
    # The request whose slot is at 60 s wakes only at 160 s. A retry that asks at 10 s with
    # 120 s of budget gets the slot at 120 s; it waits for the one ahead until its budget is
    # spent, at 130 s, not until that one goes and the minute after it.
    async def main() -> tuple[Any, float, float]:
        loop = asyncio.get_running_loop()
        bucket = TokenBucket(1, burst=1, clock=loop.time, sleep=late_by(100))
        await bucket.acquire()  # goes at 0 s
        late = asyncio.create_task(bucket.acquire())
        await asyncio.sleep(10)
        retry = await bucket.reserve(max_wait=120)
        gave_up = loop.time()
        await late
        await bucket.acquire()
        return retry, gave_up, loop.time()

    retry, gave_up, next_went = on_virtual_time(main)
    assert retry is None
    assert gave_up == pytest.approx(130)
    assert next_went == pytest.approx(220)  # a minute after the late one went at 160 s


def test_a_bounded_wait_moved_past_its_bound_gives_up_at_once() -> None:
    # 2 requests a minute; the request with the slot at 30 s wakes 45 s late, so the one at
    # 60 s goes at 75 s too, and the one at 90 s is held to 135 s. A retry with 120 s of
    # budget, asking at 1 s, has the slot at 120 s. When the request held to 135 s is
    # cancelled, the retry moves into its place and time, past its budget: it gives up then,
    # at 100 s, instead of when its own slot comes.
    async def main() -> tuple[Any, float]:
        loop = asyncio.get_running_loop()
        bucket = TokenBucket(2, burst=1, clock=loop.time, sleep=late_by(45))
        await bucket.acquire()  # goes at 0 s
        queued = [asyncio.create_task(bucket.acquire()) for _ in range(3)]  # 30, 60, 90 s
        await asyncio.sleep(1)
        retry = asyncio.create_task(bucket.reserve(max_wait=120))  # 120 s
        await asyncio.sleep(99)
        queued[2].cancel()
        slot = await retry
        gave_up = loop.time()
        await asyncio.gather(*queued, return_exceptions=True)
        return slot, gave_up

    slot, gave_up = on_virtual_time(main)
    assert slot is None
    assert gave_up == pytest.approx(100)


def test_a_request_moved_later_as_it_wakes_late_waits_only_for_what_is_left() -> None:
    # 1 request a minute; slots at 60, 120 and 180 s, and a stall to 150 s: request 1 goes
    # then, and request 2 is held to 210 s. The loop stalls again, to 215 s; in that pass
    # request 2 is cancelled and request 3's sleep, due at 180 s, ends, so request 3 moves
    # into the slot held to 210 s as it wakes. That has passed, and the minute lets it go:
    # it goes at 215 s, not 30 s later (210 s less its old 180 s).
    async def main() -> float:
        loop = asyncio.get_running_loop()
        bucket = TokenBucket(1, burst=1, clock=loop.time)
        await bucket.acquire()  # goes at 0 s
        first, second, third = (asyncio.create_task(bucket.acquire()) for _ in range(3))
        await asyncio.sleep(0)
        stall(150)
        await asyncio.sleep(1)  # request 1 went at 150 s; request 2 is held to 210 s

        async def cancel_second() -> None:
            await asyncio.sleep(179.99 - loop.time())  # due just before request 3's sleep
            second.cancel()

        cancelling = asyncio.create_task(cancel_second())
        await asyncio.sleep(0)
        stall(215 - loop.time())
        await asyncio.gather(first, second, cancelling, return_exceptions=True)
        await third
        return loop.time()

    assert on_virtual_time(main) == pytest.approx(215)


def test_an_awake_request_is_not_overtaken_when_the_one_ahead_is_cancelled() -> None:
    # 1 request a minute, and a stall to 250 s: request 1 goes, request 2 is held to 310 s,
    # and request 3, awake, waits for request 2. Request 2 is cancelled, and a new request
    # comes: request 3 moves into the freed slot and goes at 310 s, the new one after it.
    async def main() -> dict[str, float]:
        loop = asyncio.get_running_loop()
        bucket = TokenBucket(1, burst=1, clock=loop.time)
        went: dict[str, float] = {}

        async def request(name: str) -> None:
            await bucket.acquire()
            went[name] = loop.time()

        await request("0")
        waiting = {n: asyncio.create_task(request(n)) for n in ("1", "2", "3")}
        await asyncio.sleep(0)  # slots at 60, 120 and 180 s
        stall(250)
        await asyncio.sleep(5)
        waiting.pop("2").cancel()
        await asyncio.sleep(0)
        new = asyncio.create_task(request("new"))
        await asyncio.gather(new, *waiting.values())
        return went

    went = on_virtual_time(main)
    assert list(went) == ["0", "1", "3", "new"]
    assert went == pytest.approx({"0": 0, "1": 250, "3": 310, "new": 370})


def test_a_request_moved_twice_past_a_stall_reports_its_wait_from_when_it_asked() -> None:
    # 1 request a minute; slots at 60, 120, 180 and 240 s, and a stall to 200 s: request 1
    # goes then, request 2 is held to 260 s, request 3, awake, waits for it, and request 4
    # still sleeps. Requests 3 and 2 are cancelled at once: request 4 moves into the slot at
    # 180 s, already past, and then into the one held to 260 s. It goes at 260 s, and waited
    # 260 s since it asked, which is what a retry counts against its budget.
    async def main() -> tuple[float, float | None]:
        loop = asyncio.get_running_loop()
        bucket = TokenBucket(1, burst=1, clock=loop.time)
        await bucket.acquire()  # goes at 0 s
        queued = [asyncio.create_task(bucket.acquire()) for _ in range(4)]
        await asyncio.sleep(0)
        stall(200)
        await asyncio.sleep(1)
        queued[2].cancel()
        queued[1].cancel()
        await asyncio.gather(*queued[1:3], return_exceptions=True)
        waited = await queued[3]
        return loop.time(), waited

    went, waited = on_virtual_time(main)
    assert went == pytest.approx(260)
    assert waited == pytest.approx(260)


@pytest.mark.parametrize("ticks", [0, 1, 2])
def test_a_bounded_wait_is_not_overtaken_by_a_new_request_when_the_one_ahead_is_cancelled(
    ticks: int,
) -> None:
    # 1 request a minute, and a stall to 250 s: request 1 goes, request 2 is held to 310 s,
    # and a request with a long budget waits for request 2. Request 2 is cancelled, and a
    # new request comes before the waiting one resumes, or after: the waiting one takes the
    # freed slot and goes at 310 s, instead of giving up or queueing behind the new one.
    async def main() -> tuple[Any, dict[str, float]]:
        loop = asyncio.get_running_loop()
        bucket = TokenBucket(1, burst=1, clock=loop.time)
        went: dict[str, float] = {}

        async def request(name: str) -> None:
            await bucket.acquire()
            went[name] = loop.time()

        async def bounded() -> Any:
            slot = await bucket.reserve(max_wait=1000)
            if slot is not None:
                bucket.use(slot)
                went["bounded"] = loop.time()
            return slot

        await request("0")
        first = asyncio.create_task(request("1"))  # its slot is at 60 s
        second = asyncio.create_task(request("2"))  # 120 s
        waiting = asyncio.create_task(bounded())  # 180 s
        await asyncio.sleep(0)
        stall(250)
        await asyncio.sleep(5)
        second.cancel()
        for _ in range(ticks):
            await asyncio.sleep(0)
        new = asyncio.create_task(request("new"))
        slot = await waiting
        await asyncio.gather(first, new)
        await asyncio.gather(second, return_exceptions=True)
        return slot, went

    slot, went = on_virtual_time(main)
    assert slot is not None
    assert went == pytest.approx({"0": 0, "1": 250, "bounded": 310, "new": 370})


@pytest.mark.parametrize(("rpm", "burst"), [(5, 10), (12, 3), (60, 1), (150, 10)])
async def test_given_back_slots_never_break_the_limits(rpm: int, burst: int) -> None:
    # Requests arrive faster than the rate; a third of the waiting ones are cancelled at
    # random. Whatever is given back and taken again, the requests that go out stay within
    # the burst, the rate and the cap on any 60 s.
    rng = random.Random(rpm * 100 + burst)  # noqa: S311 - test data, not crypto
    now = [0.0]

    async def no_sleep(_seconds: float) -> None:
        return None

    bucket = TokenBucket(rpm, burst=burst, clock=lambda: now[0], sleep=no_sleep)
    waiting: list[Any] = []
    sent: list[float] = []
    for _ in range(3000):
        arrival = now[0] + rng.expovariate(rpm / 60 * 2)
        for slot in sorted((s for s in waiting if s.at <= arrival), key=lambda s: s.at):
            waiting.remove(slot)
            now[0] = slot.at  # each request goes when its slot comes
            bucket.use(slot)
            sent.append(slot.at)
        now[0] = arrival
        waiting.append(await bucket.reserve())
        if rng.random() < 0.3:
            cancelled = rng.choice(waiting)
            waiting.remove(cancelled)
            bucket.release(cancelled)
    sent.sort()
    assert len(sent) > 1000
    assert all(b - a >= 60.0 - 1e-6 for a, b in zip(sent, sent[rpm:], strict=False))
    tokens, last = float(burst), 0.0
    for at in sent:
        tokens = min(float(burst), tokens + (at - last) * rpm / 60)
        tokens -= 1
        assert tokens >= -1e-6
        last = at


DAY_S = 24 * 3600.0


def busy_hour(seed: int, rpm: int, burst: int, workers: int) -> list[float]:
    """When the requests of `workers` went, each sending at random faster than the rate, on
    an event loop that stalls now and then and whose sleeps resume up to 3 s late one time in
    five. A fifth of the requests are cancelled while they wait; three in ten reserve a slot
    for a retry with a budget, and give back a third of those."""
    rng = random.Random(seed)  # noqa: S311 - test data, not crypto
    sent: list[float] = []

    async def main() -> None:
        loop = asyncio.get_running_loop()

        async def late_sleep(seconds: float) -> None:
            await asyncio.sleep(seconds + (rng.uniform(0, 3) if rng.random() < 0.2 else 0.0))

        bucket = TokenBucket(rpm, burst=burst, clock=loop.time, sleep=late_sleep)

        async def request() -> None:
            await bucket.acquire()
            sent.append(loop.time())

        async def worker() -> None:
            for _ in range(max(20, rpm * 3 // workers + 5)):
                await asyncio.sleep(rng.expovariate(rpm / 60 * 3 / workers))
                kind = rng.random()
                if kind < 0.5:
                    await request()
                elif kind < 0.7:
                    waiting = asyncio.create_task(request())
                    await asyncio.sleep(rng.uniform(0, 30))
                    waiting.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await waiting
                else:
                    slot = await bucket.reserve(max_wait=rng.uniform(0, 120))
                    if slot is None:
                        continue
                    if rng.random() < 0.3:
                        bucket.release(slot)
                    else:
                        bucket.use(slot)
                        sent.append(loop.time())

        async def stalls() -> None:
            while True:
                await asyncio.sleep(rng.expovariate(1 / 7))
                stall(rng.uniform(0, 4))

        stalling = asyncio.create_task(stalls())
        async with asyncio.timeout(DAY_S):  # virtual time: a request stuck for good fails
            await asyncio.gather(*(worker() for _ in range(workers)))
        stalling.cancel()

    on_virtual_time(main)
    return sorted(sent)


@pytest.mark.parametrize("seed", [0, 1])
@pytest.mark.parametrize(
    ("rpm", "burst", "workers"),
    [(1, 1, 3), (3, 2, 5), (5, 10, 20), (12, 3, 8), (60, 1, 30), (150, 10, 60)],
)
def test_no_minute_holds_more_than_the_rate_through_stalls_and_late_wakeups(
    seed: int, rpm: int, burst: int, workers: int
) -> None:
    sent = busy_hour(seed, rpm, burst, workers)
    assert len(sent) > 2 * rpm
    assert all(b - a >= WINDOW_S - 1e-6 for a, b in zip(sent, sent[rpm:], strict=False))


@pytest.mark.parametrize("cancelled", [0.0, 0.2])
@pytest.mark.parametrize("seed", range(4))
def test_requests_leave_in_the_order_they_came_through_stalls(seed: int, cancelled: float) -> None:
    # After a stall, the requests held back by the minute's cap all wake at once; the
    # earliest must still go first, and a request that comes meanwhile must queue behind,
    # also when some of those waiting are cancelled and give their slots back.
    rng = random.Random(seed)  # noqa: S311 - test data, not crypto
    order: list[int] = []
    sent: list[float] = []

    async def main() -> None:
        loop = asyncio.get_running_loop()
        bucket = TokenBucket(150, burst=10, clock=loop.time)

        async def request(number: int) -> None:
            await bucket.acquire()
            order.append(number)
            sent.append(loop.time())

        async def cancel_later(waiting: asyncio.Task[None]) -> None:
            await asyncio.sleep(rng.uniform(0, 40))
            waiting.cancel()

        async def stalls() -> None:
            while True:
                await asyncio.sleep(rng.expovariate(1 / 5))
                stall(rng.uniform(0, 4))

        stalling = asyncio.create_task(stalls())
        requests, cancels = [], []
        for number in range(600):
            await asyncio.sleep(rng.expovariate(150 / 60 * 1.5))  # faster than the rate
            requests.append(asyncio.create_task(request(number)))
            if rng.random() < cancelled:
                cancels.append(asyncio.create_task(cancel_later(requests[-1])))
        async with asyncio.timeout(DAY_S):
            await asyncio.gather(*requests, *cancels, return_exceptions=True)
        stalling.cancel()

    on_virtual_time(main)
    assert len(order) > 400
    assert order == sorted(order)
    assert all(b - a >= WINDOW_S - 1e-6 for a, b in zip(sent, sent[150:], strict=False))


# -- requests BookStack may still be working on ---------------------------------------------


@pytest.mark.parametrize(
    "answer",
    [httpx2.ReadTimeout("slow"), httpx2.WriteTimeout("slow"), status(504)],
    ids=["read-timeout", "write-timeout", "504"],
)
async def test_slow_export_is_sent_once(answer: httpx2.Response | Exception) -> None:
    # A PDF that takes longer than the timeout to render, or a proxy that gives up first.
    fake = FakeTime()
    script = Script(answer)
    async with make_client(script, fake) as client:
        with pytest.raises((BookStackUnavailable, BookStackServerError)) as raised:
            await client.get_bytes("/pages/1/export/pdf", 1000, timeout=120, resend_slow=False)
        with pytest.raises((BookStackUnavailable, BookStackServerError)):
            await client.get_text("/pages/1/export/html", 1000, timeout=120, resend_slow=False)
    assert len(script.requests) == 2
    assert fake.sleeps == []
    if isinstance(raised.value, BookStackUnavailable):
        assert raised.value.timed_out


@pytest.mark.parametrize(
    "answer",
    [httpx2.ConnectError("refused"), httpx2.ConnectTimeout("slow"), status(503), status(502)],
    ids=["connect-error", "connect-timeout", "503", "502"],
)
async def test_export_not_yet_started_is_still_retried(answer: httpx2.Response | Exception) -> None:
    fake = FakeTime()
    script = Script(answer, httpx2.Response(200, content=b"%PDF"))
    async with make_client(script, fake) as client:
        pdf = await client.get_bytes("/pages/1/export/pdf", 1000, timeout=120, resend_slow=False)
    assert pdf == b"%PDF"
    assert len(script.requests) == 2


async def test_connect_timeout_is_not_marked_as_timed_out() -> None:
    fake = FakeTime()
    script = Script(httpx2.ConnectTimeout("slow"))
    async with make_client(script, fake) as client:
        with pytest.raises(BookStackUnavailable) as raised:
            await client.get_json("/pages/1")
    assert raised.value.timed_out is False


async def test_a_queue_emptied_by_cancels_keeps_nothing() -> None:
    fake = GatedTime()
    bucket = TokenBucket(60, burst=1, clock=fake.clock, sleep=fake.sleep)
    for _ in range(20):  # requests sent already, fewer than are dropped on their own
        slot = bucket._book(None)
        assert slot is not None
        bucket.use(slot)
    waiting = [asyncio.create_task(bucket.reserve()) for _ in range(30)]
    await asyncio.sleep(0)
    for task in waiting:
        task.cancel()
    await ended(*waiting)
    kept = (bucket._times, bucket._undo, bucket._kept, bucket._waiters)
    assert [len(each) for each in kept] == [0, 0, 0, 0] and bucket._head == 0
    assert bucket._taken.total == bucket._held.total == bucket._waiting.total == 0
