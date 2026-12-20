"""ShelfIndex: one shelf cache per process, shared by the env grant and request grants."""

from __future__ import annotations

from collections.abc import AsyncIterator

import httpx2
import pytest

from bookstack_mcp.client import BookStackClient, RetryPolicy
from bookstack_mcp.scope import SHELF_REFRESH_S, SHELF_RETRY_S, ShelfIndex

from .test_scope import BASE_URL, Clock, Shelves


@pytest.fixture
async def made() -> AsyncIterator[tuple[ShelfIndex, Shelves, Clock]]:
    shelves, clock = Shelves(s7=[1], s8=[2], s9=[3]), Clock()
    async with BookStackClient(
        BASE_URL,
        "id",
        "secret",
        transport=httpx2.MockTransport(shelves.handler),
        retry=RetryPolicy(max_attempts=1),
    ) as client:
        yield ShelfIndex(client, clock=clock), shelves, clock


async def test_pinned_shelves_are_read_together(made: tuple[ShelfIndex, Shelves, Clock]) -> None:
    index, shelves, _ = made
    index.pin(frozenset({7, 8}))
    assert await index.books(frozenset({7})) == {7: frozenset({1})}
    assert sorted(shelves.requests) == ["/api/shelves/7", "/api/shelves/8"]


async def test_a_new_shelf_is_read_once_on_first_use(
    made: tuple[ShelfIndex, Shelves, Clock],
) -> None:
    index, shelves, clock = made
    index.pin(frozenset({7}))
    await index.books(frozenset({7}))
    await index.books(frozenset({9}))
    await index.books(frozenset({9}))
    assert shelves.requests == ["/api/shelves/7", "/api/shelves/9"]
    clock.now += SHELF_REFRESH_S
    await index.books(frozenset({7}))  # due: pinned and recently asked shelves, together
    assert sorted(shelves.requests[2:]) == ["/api/shelves/7", "/api/shelves/9"]


async def test_shelves_not_asked_for_are_dropped_at_the_next_refresh(
    made: tuple[ShelfIndex, Shelves, Clock],
) -> None:
    index, shelves, clock = made
    await index.books(frozenset({9}))
    clock.now += SHELF_REFRESH_S
    await index.books(frozenset({8}))
    clock.now += SHELF_REFRESH_S
    shelves.requests.clear()
    await index.books(frozenset({8}))
    assert shelves.requests == ["/api/shelves/8"]


async def test_a_failed_new_shelf_waits_for_the_retry(
    made: tuple[ShelfIndex, Shelves, Clock],
) -> None:
    index, shelves, clock = made
    shelves.shelves[9] = 503
    assert await index.books(frozenset({9})) == {}
    assert await index.books(frozenset({9})) == {}
    assert shelves.requests == ["/api/shelves/9"]
    shelves.shelves[9] = [3]
    clock.now += SHELF_RETRY_S
    assert await index.books(frozenset({9})) == {9: frozenset({3})}


async def test_a_refresh_of_some_shelves_is_no_full_read(
    made: tuple[ShelfIndex, Shelves, Clock],
) -> None:
    index, shelves, clock = made
    index.pin(frozenset({7, 8}))
    await index.books(frozenset({7}))
    shelves.shelves[8] = 503
    statuses = await index.refresh([8])
    assert [(s.shelf_id, s.books) for s in statuses] == [(8, None)]
    assert await index.books(frozenset({7, 8})) == {7: frozenset({1})}
    shelves.shelves[8] = [2]
    clock.now += SHELF_RETRY_S
    shelves.requests.clear()
    assert await index.books(frozenset({8})) == {8: frozenset({2})}
    assert sorted(shelves.requests) == ["/api/shelves/7", "/api/shelves/8"]
