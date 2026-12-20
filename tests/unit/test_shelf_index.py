"""ShelfIndex: one shelf cache per process, shared by the env grant and request grants."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator

import httpx2
import pytest

from bookstack_mcp.client import BookStackClient, RetryPolicy
from bookstack_mcp.config import parse_grant
from bookstack_mcp.scope import SHELF_REFRESH_S, SHELF_RETRY_S, Scope, ShelfIndex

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
    assert shelves.requests == ["/api/shelves/8"]  # the failed shelf alone


async def test_a_failed_shelf_is_retried_alone(made: tuple[ShelfIndex, Shelves, Clock]) -> None:
    index, shelves, clock = made
    index.pin(frozenset({7, 8}))
    shelves.shelves[8] = 503
    assert await index.books(frozenset({7, 8})) == {7: frozenset({1})}
    shelves.shelves[8] = [2]
    clock.now += SHELF_RETRY_S - 1
    assert await index.books(frozenset({7, 8})) == {7: frozenset({1})}  # fail closed meanwhile
    clock.now += 1
    shelves.requests.clear()
    assert await index.books(frozenset({7, 8})) == {7: frozenset({1}), 8: frozenset({2})}
    assert shelves.requests == ["/api/shelves/8"]  # shelf 7 waits for its own refresh
    clock.now += SHELF_REFRESH_S - SHELF_RETRY_S
    shelves.requests.clear()
    await index.books(frozenset({7}))
    assert sorted(shelves.requests) == ["/api/shelves/7", "/api/shelves/8"]


async def test_a_failed_update_is_retried_alone(made: tuple[ShelfIndex, Shelves, Clock]) -> None:
    index, shelves, clock = made
    index.pin(frozenset({7, 8}))
    await index.books(frozenset({7, 8}))
    await index.update(8, None)
    assert await index.books(frozenset({7, 8})) == {7: frozenset({1})}
    clock.now += SHELF_RETRY_S
    shelves.requests.clear()
    assert await index.books(frozenset({8})) == {8: frozenset({2})}
    assert shelves.requests == ["/api/shelves/8"]


async def test_changes_to_a_shelf_the_index_never_saw_are_ignored(
    made: tuple[ShelfIndex, Shelves, Clock],
) -> None:
    index, shelves, _ = made
    await index.update(9, {"id": 9, "books": [{"id": 6}]})
    await index.forget(8)
    assert index.cached == {}
    assert await index.books(frozenset({8, 9})) == {8: frozenset({2}), 9: frozenset({3})}
    assert sorted(shelves.requests) == ["/api/shelves/8", "/api/shelves/9"]


class Gate:
    """Holds the next request for one shelf until `open` is set."""

    def __init__(self, shelves: Shelves, shelf_id: int) -> None:
        self.shelves, self.path = shelves, f"/api/shelves/{shelf_id}"
        self.waiting, self.open = asyncio.Event(), asyncio.Event()

    async def handler(self, request: httpx2.Request) -> httpx2.Response:
        if request.url.path == self.path and not self.open.is_set():
            self.waiting.set()
            await self.open.wait()
        return self.shelves.handler(request)


@pytest.fixture
async def gated() -> AsyncIterator[tuple[Gate, BookStackClient, Clock]]:
    shelves, clock = Shelves(s6=[1], s7=[], s8=[2], s9=[3]), Clock()
    gate = Gate(shelves, 7)
    async with BookStackClient(
        BASE_URL,
        "id",
        "secret",
        transport=httpx2.MockTransport(gate.handler),
        retry=RetryPolicy(max_attempts=1),
    ) as client:
        yield gate, client, clock


async def test_a_shelf_asked_again_during_a_full_read_stays_asked(
    gated: tuple[Gate, BookStackClient, Clock],
) -> None:
    gate, client, clock = gated
    gate.open.set()
    index = ShelfIndex(client, clock=clock)
    await index.books(frozenset({9}))
    clock.now += SHELF_REFRESH_S
    gate.open.clear()
    full = asyncio.create_task(index.books(frozenset({7})))  # reads 7 and 9, held on 7
    await gate.waiting.wait()
    again = asyncio.create_task(index.books(frozenset({9})))
    await asyncio.sleep(0)
    gate.open.set()
    await asyncio.gather(full, again)
    clock.now += SHELF_REFRESH_S
    gate.shelves.requests.clear()
    await index.books(frozenset({7}))
    assert sorted(gate.shelves.requests) == ["/api/shelves/7", "/api/shelves/9"]


async def test_delete_shelves_are_picked_under_the_lock(
    gated: tuple[Gate, BookStackClient, Clock],
) -> None:
    gate, client, clock = gated
    gate.open.set()
    scope = Scope(
        parse_grant("shelf:6=rcud,shelf:7=rcud"),
        client,
        clock=clock,
        variable="BOOKSTACK_MCP_GRANT",
    )
    await scope.refresh()
    gate.open.clear()
    gate.shelves.shelves[7] = [1]  # book 1 joins shelf 7
    refresh = asyncio.create_task(scope.refresh())  # held on shelf 7
    await gate.waiting.wait()
    delete = asyncio.create_task(scope.require(1, need="d", fresh=True))
    await asyncio.sleep(0)
    gate.shelves.requests.clear()
    gate.open.set()
    await asyncio.gather(refresh, delete)
    # Shelf 7 holds book 1 once the refresh is done: the delete reads it again too.
    assert gate.shelves.requests == [
        "/api/shelves/7",
        "/api/shelves/6",
        "/api/shelves/7",
    ]


def shared_scopes(
    client: BookStackClient, clock: Clock, a: str, b: str
) -> tuple[ShelfIndex, Scope, Scope]:
    index = ShelfIndex(client, clock=clock)
    scopes = [Scope(parse_grant(raw), client, shelves=index) for raw in (a, b)]
    index.pin(scopes[0].shelf_ids | scopes[1].shelf_ids)
    return index, scopes[0], scopes[1]


async def test_a_change_through_one_scope_reaches_another(
    gated: tuple[Gate, BookStackClient, Clock],
) -> None:
    gate, client, clock = gated
    gate.open.set()
    _, a, b = shared_scopes(client, clock, "book:5=rcu", "shelf:8=rcud")
    assert await b.book_rights(4) is None
    gate.shelves.shelves[8] = [2, 4]
    await a.refresh_shelf(8, {"id": 8, "books": [{"id": 2}, {"id": 4}]})
    gate.shelves.requests.clear()
    assert await b.book_rights(4) == frozenset("rcud")
    assert gate.shelves.requests == []
    await a.shelf_deleted(8)
    assert await b.book_rights(4) is None


async def test_a_fresh_delete_after_another_scope_changed_the_shelf(
    gated: tuple[Gate, BookStackClient, Clock],
) -> None:
    gate, client, clock = gated
    gate.open.set()
    _, a, b = shared_scopes(client, clock, "book:5=rcu", "shelf:8=rcud")
    await b.refresh()
    gate.shelves.shelves[8] = [2, 4]
    await a.refresh_shelf(8, {"id": 8, "books": [{"id": 2}, {"id": 4}]})
    gate.shelves.requests.clear()
    await b.require(4, need="d", fresh=True)
    assert gate.shelves.requests == ["/api/shelves/8"]
