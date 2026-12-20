from __future__ import annotations

import asyncio
import threading
import time

import pytest

from bookstack_mcp.accounts.passwords import (
    PasswordProblem,
    check_password_policy,
    check_username,
    generate_initial_password,
    hash_password,
    verify_password,
)


async def test_hash_is_argon2id_and_verifies() -> None:
    hashed = await hash_password("correct horse battery")
    assert hashed.startswith("$argon2id$")
    assert await verify_password(hashed, "correct horse battery")
    assert not await verify_password(hashed, "correct horse batterx")


async def test_unknown_user_is_verified_against_a_dummy_hash() -> None:
    assert not await verify_password(None, "anything at all")


@pytest.mark.parametrize(
    ("password", "problem"),
    [("short", "at least 12"), ("x" * 257, "at most 256"), ("alice-alice!", None)],
)
def test_policy(password: str, problem: str | None) -> None:
    if problem is None:
        check_password_policy(password, username="bob")
    else:
        with pytest.raises(PasswordProblem, match=problem):
            check_password_policy(password, username="bob")


def test_password_may_not_be_the_user_name() -> None:
    with pytest.raises(PasswordProblem, match="user name"):
        check_password_policy("alice-in-wonderland", username="alice-in-wonderland")


@pytest.mark.parametrize("name", ["Alice", "bob.smith", "x1"])
def test_usernames_are_lowered(name: str) -> None:
    assert check_username(name) == name.lower()


@pytest.mark.parametrize("name", ["", "a", "-bob", "bob smith", "bob@x", "b" * 65])
def test_bad_usernames(name: str) -> None:
    with pytest.raises(PasswordProblem):
        check_username(name)


def test_initial_passwords_are_random_and_long() -> None:
    first, second = generate_initial_password(), generate_initial_password()
    assert first != second and len(first) == 20
    check_password_policy(first, username="bob")


async def test_passwords_are_nfkc_normalised() -> None:
    hashed = await hash_password(
        "\uff46\uff55\uff4c\uff4c\uff57\uff49\uff44\uff54\uff48-pass"
    )  # full-width letters
    assert await verify_password(hashed, "fullwidth-pass")


def test_dummy_hash_is_computed_lazily() -> None:
    from bookstack_mcp.accounts import passwords

    passwords._dummy.cache_clear()
    assert passwords._dummy.cache_info().currsize == 0
    assert passwords._dummy().startswith("$argon2id$")


class SlowHasher:
    """Stands in for argon2: counts how many hashes or verifications run at once."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.running = 0
        self.most = 0

    def _work(self) -> None:
        with self.lock:
            self.running += 1
            self.most = max(self.most, self.running)
        time.sleep(0.02)
        with self.lock:
            self.running -= 1

    def verify(self, hashed: str, password: str) -> bool:
        self._work()
        return False

    def hash(self, password: str) -> str:
        self._work()
        return "$argon2id$fake"


async def test_argon2_work_is_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    from bookstack_mcp.accounts import passwords

    slow = SlowHasher()
    monkeypatch.setattr(passwords, "_HASHER", slow)
    monkeypatch.setattr(passwords, "_dummy", lambda: "$argon2id$dummy")
    await asyncio.gather(
        *(verify_password("$argon2id$x", "guess") for _ in range(12)),
        *(verify_password(None, "guess") for _ in range(6)),
        *(hash_password("a long password!") for _ in range(6)),
    )
    assert slow.most == passwords.MAX_ARGON2_AT_ONCE == 4
