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
