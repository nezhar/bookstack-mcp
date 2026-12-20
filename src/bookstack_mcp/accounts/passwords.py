"""Password hashing (argon2id) and the rules for user names and passwords.

Never log or put into an error a password or its hash."""

from __future__ import annotations

import asyncio
import functools
import re
import secrets
import unicodedata
import weakref
from collections.abc import Callable

import argon2
import argon2.exceptions

__all__ = [
    "MAX_ARGON2_AT_ONCE",
    "MAX_PASSWORD",
    "MIN_PASSWORD",
    "PasswordProblem",
    "check_password_policy",
    "check_username",
    "generate_initial_password",
    "hash_password",
    "needs_rehash",
    "normalize_password",
    "verify_password",
]

_HASHER = argon2.PasswordHasher()  # argon2id, RFC 9106 low-memory profile (t=3, m=64 MiB, p=4)
USERNAME = re.compile(r"[a-z0-9][a-z0-9._-]{1,63}")
MIN_PASSWORD, MAX_PASSWORD = 12, 256
_ALPHABET = "abcdefghijkmnpqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ23456789"
"""Letters and digits without look-alikes (0 O o, 1 l I)."""


MAX_ARGON2_AT_ONCE = 4
"""Hashes and verifications running at once (64 MiB each); more wait their turn, so a flood of
sign-ins cannot take all memory or every worker thread."""
_SLOTS: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore] = (
    weakref.WeakKeyDictionary()
)


async def _argon2[T](fn: Callable[..., T], *args: str) -> T:
    """Run `fn` on a worker thread, at most `MAX_ARGON2_AT_ONCE` at a time per event loop."""
    loop = asyncio.get_running_loop()
    slots = _SLOTS.get(loop)
    if slots is None:
        slots = _SLOTS[loop] = asyncio.Semaphore(MAX_ARGON2_AT_ONCE)
    async with slots:
        return await asyncio.to_thread(fn, *args)


@functools.cache
def _dummy() -> str:
    """The hash an unknown user name is verified against, computed on first use."""
    return _HASHER.hash("dummy password for unknown users")


def normalize_password(password: str) -> str:
    """NFKC, so the same characters typed in another form hash alike."""
    return unicodedata.normalize("NFKC", password)


class PasswordProblem(ValueError):
    """A user name or password the rules refuse; the message says why, never what it was."""


def check_username(name: str) -> str:
    """The user name in lower case, or `PasswordProblem` when it does not fit the rules."""
    lowered = name.lower()
    if USERNAME.fullmatch(lowered) is None:
        raise PasswordProblem(
            "a user name has 2 to 64 characters: lower-case letters, digits, '.', '_' and "
            "'-', starting with a letter or digit"
        )
    return lowered


def check_password_policy(password: str, *, username: str) -> None:
    password = normalize_password(password)
    if len(password) < MIN_PASSWORD:
        raise PasswordProblem(f"the password must have at least {MIN_PASSWORD} characters")
    if len(password) > MAX_PASSWORD:
        raise PasswordProblem(f"the password must have at most {MAX_PASSWORD} characters")
    if password.lower() == username.lower():
        raise PasswordProblem("the password must not be the user name")


async def hash_password(password: str) -> str:
    return await _argon2(_HASHER.hash, normalize_password(password))


async def verify_password(hashed: str | None, password: str) -> bool:
    """Whether `password` matches `hashed`. `None` (no such user) is checked against a dummy
    hash, so the time taken does not tell which user names exist."""
    target = await _argon2(_dummy) if hashed is None else hashed
    try:
        matched = await _argon2(_HASHER.verify, target, normalize_password(password))
    except (argon2.exceptions.VerificationError, argon2.exceptions.InvalidHashError):
        return False
    return matched and hashed is not None


def needs_rehash(hashed: str) -> bool:
    return _HASHER.check_needs_rehash(hashed)


def generate_initial_password() -> str:
    return "".join(secrets.choice(_ALPHABET) for _ in range(20))
