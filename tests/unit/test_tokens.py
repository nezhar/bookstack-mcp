"""Grant tokens: their format, the hash the store keeps, and `GrantTokenVerifier`, which sends a
`bsmcp_gt_` token to the store and any other token to the Keycloak verifier, never the other
way round."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from fastmcp.server.auth import AccessToken, TokenVerifier

from bookstack_mcp.accounts.store import ActiveGrant, Store, StoreError
from bookstack_mcp.accounts.tokens import (
    GRANT_TOKEN_PREFIX,
    LAST_USED_EVERY_S,
    REFUSAL_LOG_EVERY_S,
    GrantAccessToken,
    GrantTokenVerifier,
    new_grant_token,
    request_grant,
    token_hash,
)
from bookstack_mcp.config import parse_grant

SCOPES = ["openid", "mcp"]


def test_tokens_have_a_prefix_and_256_random_bits() -> None:
    token = new_grant_token()
    assert re.fullmatch(r"bsmcp_gt_[A-Za-z0-9_-]{43}", token)
    assert token.startswith(GRANT_TOKEN_PREFIX)
    assert new_grant_token() != token


def test_the_store_keeps_the_sha256() -> None:
    token = new_grant_token()
    assert token_hash(token) == hashlib.sha256(token.encode()).digest()


class Fallback(TokenVerifier):
    """The Keycloak verifier's stand-in: records what it is asked, accepts `jwt-ok`."""

    def __init__(self) -> None:
        super().__init__(required_scopes=SCOPES)
        self.asked: list[str] = []

    async def verify_token(self, token: str) -> AccessToken | None:
        self.asked.append(token)
        if token != "jwt-ok":  # noqa: S105 - a fake token
            return None
        return AccessToken(
            token=token,
            client_id="desktop",
            scopes=SCOPES,
            expires_at=None,
            claims={"sub": "kc-user", "azp": "desktop", "active": "forged"},
        )

    @property
    def scopes_supported(self) -> list[str]:
        return ["openid", "mcp", "extra"]

    def get_challenge_scopes(self, required_scopes: list[str] | None = None) -> list[str]:
        return ["challenge"]


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class StoreClock:
    def __init__(self) -> None:
        self.now = 1_800_000_000

    def __call__(self) -> int:
        return self.now


@pytest.fixture
def store_clock() -> StoreClock:
    return StoreClock()


@pytest.fixture
async def store(tmp_path: Path, store_clock: StoreClock) -> AsyncIterator[Store]:
    opened = await Store.open(tmp_path / "store.sqlite3", clock=store_clock)
    yield opened
    await opened.close()


async def issued(store: Store, *, role: str = "user", days: int = 30) -> tuple[str, int]:
    """An issued grant of a new user `bob`: its token and id."""
    user = await store.create_user(
        "bob",
        "h",
        role=role,  # type: ignore[arg-type]
        must_change_password=False,
    )
    await store.set_allowance(user.id, parse_grant("book:1=rcu"), {}, by=None)
    grant = await store.create_grant(user.id, "laptop")
    await store.set_grant_entries(grant.id, parse_grant("book:1=r"), {})
    token = new_grant_token()
    await store.issue_token(grant.id, token_hash(token), expires_at=store.now() + days * 86400)
    return token, grant.id


def verifier(store: Any, fallback: Fallback, clock: Clock | None = None) -> GrantTokenVerifier:
    return GrantTokenVerifier(fallback, store, required_scopes=SCOPES, clock=clock or Clock())


async def test_a_grant_token_becomes_a_grant_access_token(store: Store) -> None:
    token, grant_id = await issued(store)
    fallback = Fallback()

    access = await verifier(store, fallback).verify_token(token)

    assert isinstance(access, GrantAccessToken)
    assert fallback.asked == []
    assert access.client_id == f"grant:{grant_id}"
    assert access.scopes == SCOPES
    assert access.expires_at == store.now() + 30 * 86400
    user = await store.user_by_name("bob")
    assert user is not None
    assert access.claims == {"sub": f"user:{user.id}", "azp": f"grant:{grant_id}"}
    assert access.active.grant_id == grant_id
    assert [str(e) for e in access.active.entries] == ["book:1=r"]
    assert token not in access.token  # the hash, never the token itself
    assert access.token == token_hash(token).hex()


@pytest.mark.parametrize("token", ["bsmcp_gt_" + "A" * 43, "bsmcp_gt_", "bsmcp_gt_x"])
async def test_an_unknown_grant_token_never_reaches_the_fallback(store: Store, token: str) -> None:
    fallback = Fallback()
    assert await verifier(store, fallback).verify_token(token) is None
    assert fallback.asked == []


class NoStore:
    """A store that must not be asked."""

    async def active_grant(self, token_hash: bytes) -> ActiveGrant | None:
        raise AssertionError("the store was asked")


async def test_other_tokens_never_reach_the_store() -> None:
    fallback = Fallback()
    check = verifier(NoStore(), fallback)

    access = await check.verify_token("jwt-ok")
    assert access is not None and not isinstance(access, GrantAccessToken)
    assert await check.verify_token("Bsmcp_gt_" + "A" * 43) is None
    assert fallback.asked == ["jwt-ok", "Bsmcp_gt_" + "A" * 43]


class BrokenStore:
    async def active_grant(self, token_hash: bytes) -> ActiveGrant | None:
        raise StoreError("the store is closed")


async def test_a_store_failure_refuses_the_token_without_logging_it(
    caplog: pytest.LogCaptureFixture,
) -> None:
    token = new_grant_token()
    fallback = Fallback()
    with caplog.at_level(logging.DEBUG):
        assert await verifier(BrokenStore(), fallback).verify_token(token) is None
    assert fallback.asked == []
    assert "could not be read" in caplog.text
    assert token not in caplog.text
    assert token_hash(token).hex() not in caplog.text


async def test_refusals_never_log_the_token(store: Store, caplog: pytest.LogCaptureFixture) -> None:
    token, _ = await issued(store)
    unknown = new_grant_token()
    with caplog.at_level(logging.DEBUG):
        check = verifier(store, Fallback())
        await check.verify_token(token)
        await check.verify_token(unknown)
    for secret in (token, unknown, token_hash(token).hex(), token_hash(unknown).hex()):
        assert secret not in caplog.text
        assert secret.removeprefix(GRANT_TOKEN_PREFIX) not in caplog.text


async def test_every_request_reads_the_store_again(store: Store, store_clock: StoreClock) -> None:
    token, grant_id = await issued(store, days=1)
    check = verifier(store, Fallback())
    assert await check.verify_token(token) is not None
    await store.revoke_grant(grant_id, by=None)
    assert await check.verify_token(token) is None


async def test_an_expired_grant_is_refused(store: Store, store_clock: StoreClock) -> None:
    token, _ = await issued(store, days=1)
    check = verifier(store, Fallback())
    store_clock.now += 86400
    assert await check.verify_token(token) is None


async def test_last_used_is_written_at_most_once_a_minute(store: Store) -> None:
    token, grant_id = await issued(store)
    clock = Clock()
    check = verifier(store, Fallback(), clock)
    touches: list[int] = []
    touch = store.touch_grant

    async def counting(grant: int, connection: int | None = None) -> None:
        touches.append(grant)
        await touch(grant, connection)

    store.touch_grant = counting  # type: ignore[method-assign]

    await check.verify_token(token)
    await check.drain()
    grant = await store.grant(grant_id)
    assert grant is not None and grant.last_used_at == store.now()
    await check.verify_token(token)
    clock.now += LAST_USED_EVERY_S - 1
    await check.verify_token(token)
    await check.drain()
    assert touches == [grant_id]
    clock.now += 1
    await check.verify_token(token)
    await check.drain()
    assert touches == [grant_id, grant_id]


async def test_a_failed_last_used_write_does_not_refuse_the_token(
    store: Store, caplog: pytest.LogCaptureFixture
) -> None:
    token, _ = await issued(store)

    async def failing(grant: int, connection: int | None = None) -> None:
        raise StoreError("database is locked")

    store.touch_grant = failing  # type: ignore[method-assign]
    check = verifier(store, Fallback())
    with caplog.at_level(logging.WARNING):
        assert await check.verify_token(token) is not None
        await check.drain()
    [warning] = [r for r in caplog.records if "last use" in r.getMessage()]
    assert warning.levelno == logging.WARNING
    assert warning.grant_id == (await store.all_grants())[0].id  # type: ignore[attr-defined]


async def test_accepting_a_token_never_waits_for_the_last_used_write(store: Store) -> None:
    token, grant_id = await issued(store)
    release = asyncio.Event()
    started: list[int] = []

    async def slow(grant: int, connection: int | None = None) -> None:
        started.append(grant)
        await release.wait()

    store.touch_grant = slow  # type: ignore[method-assign]
    check = verifier(store, Fallback())

    access = await asyncio.wait_for(check.verify_token(token), timeout=1)

    assert isinstance(access, GrantAccessToken)
    await asyncio.sleep(0)
    assert started == [grant_id]  # running in the background
    release.set()
    await check.drain()


@pytest.mark.parametrize(
    "token",
    [
        "bsmcp_gt_",
        "bsmcp_gt_x",
        "bsmcp_gt_" + "A" * 42,
        "bsmcp_gt_" + "A" * 44,
        "bsmcp_gt_" + "A" * 42 + "=",
        "bsmcp_gt_" + "A" * 42 + "+",
        "bsmcp_gt_" + "A" * 42 + "\n",
        "bsmcp_gt_" + "A" * 42 + "\u00e9",
        "bsmcp_gt_" + "A" * 43 + " ",
        "bsmcp_gt_" + "A" * 10_000,
    ],
)
async def test_malformed_grant_tokens_are_refused_without_the_store(
    token: str, caplog: pytest.LogCaptureFixture
) -> None:
    fallback = Fallback()
    with caplog.at_level(logging.DEBUG):
        assert await verifier(NoStore(), fallback).verify_token(token) is None
    assert fallback.asked == []
    assert all(r.levelno <= logging.DEBUG for r in caplog.records)
    assert any("malformed" in r.getMessage() for r in caplog.records)


async def test_refusals_of_well_formed_tokens_are_logged_at_most_once_a_minute(
    store: Store, caplog: pytest.LogCaptureFixture
) -> None:
    clock = Clock()
    check = verifier(store, Fallback(), clock)

    def refusals() -> list[logging.LogRecord]:
        return [r for r in caplog.records if r.getMessage().startswith("grant token refused")]

    with caplog.at_level(logging.INFO):
        for _ in range(5):
            assert await check.verify_token(new_grant_token()) is None
        assert len(refusals()) == 1
        assert refusals()[0].levelno == logging.INFO
        clock.now += REFUSAL_LOG_EVERY_S
        assert await check.verify_token(new_grant_token()) is None
    first, second = refusals()
    assert first.count == 1  # type: ignore[attr-defined]
    assert second.count == 5  # type: ignore[attr-defined]  # this one and the 4 held back


def test_scopes_and_challenge_come_from_the_fallback() -> None:
    check = verifier(NoStore(), Fallback())
    assert check.required_scopes == SCOPES
    assert check.scopes_supported == ["openid", "mcp", "extra"]
    assert check.get_challenge_scopes() == ["challenge"]


def test_request_grant_is_none_outside_a_request() -> None:
    assert request_grant() is None


def test_a_keycloak_token_cannot_pass_as_a_grant_token(monkeypatch: pytest.MonkeyPatch) -> None:
    import bookstack_mcp.accounts.tokens as tokens

    forged = AccessToken(
        token="jwt",  # noqa: S106 - a fake token
        client_id="grant:1",
        scopes=SCOPES,
        claims={"sub": "user:1", "azp": "grant:1", "active": {"grant_id": 1}},
    )
    monkeypatch.setattr(tokens, "get_access_token", lambda: forged)
    assert request_grant() is None


def test_request_grant_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    # None would mean "run on the env grant": a token that cannot be read must not give it.
    import bookstack_mcp.accounts.tokens as tokens

    def broken() -> AccessToken | None:
        raise TypeError("an access token FastMCP could not convert")

    monkeypatch.setattr(tokens, "get_access_token", broken)
    with pytest.raises(TypeError):
        request_grant()


async def test_shutdown_waits_a_bounded_time_for_last_use_writes(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    import asyncio

    from fastmcp.server.auth.providers.keycloak import KeycloakAuthProvider

    import bookstack_mcp.http_transport as http_transport

    class Stuck:
        async def touch_grant(self, grant_id: int, connection_id: int | None = None) -> None:
            await asyncio.Event().wait()

    check = verifier(Stuck(), Fallback())
    check._touch(3, None)
    auth = KeycloakAuthProvider(
        realm_url="https://id.example.com/realms/r",
        base_url="https://mcp.example.com",
        token_verifier=check,
    )
    monkeypatch.setattr(http_transport, "DRAIN_TIMEOUT_S", 0.05)
    with caplog.at_level(logging.WARNING):
        await http_transport.drain_grant_writes(auth)
    assert "could not all be written" in caplog.text
    await http_transport.drain_grant_writes(None)  # stdio, or no store: nothing to wait for
