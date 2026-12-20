from bookstack_mcp.accounts.throttle import LoginThrottle


class Clock:
    now = 0.0

    def __call__(self) -> float:
        return self.now


def test_five_failures_block_the_name_for_the_window() -> None:
    clock = Clock()
    throttle = LoginThrottle(clock=clock)
    for _ in range(5):
        assert not throttle.blocked("bob", "10.0.0.1")
        throttle.failed("bob", "10.0.0.1")
    assert throttle.blocked("bob", "10.0.0.2")
    assert not throttle.blocked("eve", "10.0.0.2")
    clock.now += 900
    assert not throttle.blocked("bob", "10.0.0.2")


def test_twenty_failures_block_the_address() -> None:
    throttle = LoginThrottle(clock=Clock())
    for n in range(20):
        throttle.failed(f"user{n}", "10.0.0.9")
    assert throttle.blocked("someone", "10.0.0.9")
    assert not throttle.blocked("someone", "10.0.0.8")


def test_failures_count_within_the_window_only() -> None:
    clock = Clock()
    throttle = LoginThrottle(clock=clock)
    for _ in range(4):
        throttle.failed("bob", "a")
    clock.now += 600
    throttle.failed("bob", "a")
    assert throttle.blocked("bob", "b")
    clock.now += 300  # the first four are out of the window
    assert not throttle.blocked("bob", "b")


def test_names_are_counted_without_letter_case() -> None:
    throttle = LoginThrottle(clock=Clock())
    for name in ("Bob", "BOB", "bob", "bOb", "boB"):
        throttle.failed(name, "a")
    assert throttle.blocked("bob", "b")


def test_success_clears_the_name_and_keys_are_bounded() -> None:
    throttle = LoginThrottle(clock=Clock(), max_keys=3)
    throttle.failed("bob", "a")
    throttle.succeeded("bob")
    for n in range(10):
        throttle.failed(f"n{n}", f"a{n}")
    assert len(throttle) <= 6  # names and addresses, three each


def test_success_clears_only_the_name() -> None:
    throttle = LoginThrottle(clock=Clock(), per_name=50)
    for _ in range(20):
        throttle.failed("bob", "a")
    throttle.succeeded("bob")
    assert throttle.blocked("eve", "a")


def test_reserve_counts_the_attempt_before_it_is_checked() -> None:
    throttle = LoginThrottle(clock=Clock())
    assert all(throttle.reserve("bob", "a") for _ in range(5))
    assert not throttle.reserve("bob", "b")  # the sixth, while five are still being checked
    assert throttle.blocked("bob", "c")


def test_release_gives_back_the_attempt_and_clears_the_name() -> None:
    throttle = LoginThrottle(clock=Clock())
    for _ in range(4):
        throttle.failed("bob", "a")
    for _ in range(15):
        throttle.failed("eve", "a")  # 19 failures from "a" in all
    assert throttle.reserve("bob", "a")
    throttle.release("bob", "a")  # signed in
    assert not throttle.blocked("bob", "b")
    assert not throttle.blocked("carol", "a")  # 19 failures, not 20
    assert throttle.reserve("carol", "a")
    assert throttle.blocked("carol", "a")


def test_ipv6_addresses_count_per_64() -> None:
    throttle = LoginThrottle(clock=Clock())
    for n in range(20):
        throttle.failed(f"user{n}", f"2001:db8:1:2::{n + 1:x}")
    assert throttle.blocked("someone", "2001:db8:1:2:ffff:ffff:ffff:ffff")
    assert not throttle.blocked("someone", "2001:db8:1:3::1")


def test_ipv4_mapped_addresses_count_as_ipv4() -> None:
    throttle = LoginThrottle(clock=Clock())
    for n in range(20):
        throttle.failed(f"user{n}", "::ffff:10.0.0.9")
    assert throttle.blocked("someone", "10.0.0.9")
    assert not throttle.blocked("someone", "10.0.0.8")


def test_junk_names_cannot_flush_a_blocked_name() -> None:
    throttle = LoginThrottle(clock=Clock(), max_keys=3)
    for _ in range(5):
        throttle.failed("bob", "a")
    for n in range(50):
        throttle.failed(f"junk{n}", f"10.0.{n}.1")
    assert throttle.blocked("bob", "10.9.9.9")
    assert len(throttle) <= 6


def test_junk_addresses_cannot_flush_a_blocked_address() -> None:
    throttle = LoginThrottle(clock=Clock(), max_keys=3)
    for n in range(20):
        throttle.failed(f"user{n}", "10.0.0.9")
    for n in range(50):
        throttle.failed("someone", f"10.1.{n}.1")
    assert throttle.blocked("nobody", "10.0.0.9")
