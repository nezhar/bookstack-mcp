"""Scopes over several grants: a request's rights are the intersection of its grant, its
issuer's allowance and the env ceiling, each resolved with the most specific entry."""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from typing import Any

import httpx2
import pytest

from bookstack_mcp.client import BookStackClient, BookStackNotFound, RetryPolicy
from bookstack_mcp.config import parse_grant
from bookstack_mcp.scope import BookRights, GrantLayer, Scope, ScopeError

from .test_scope import BASE_URL, Shelves

R, RU, RCU, RCUD = (frozenset(x) for x in ("r", "ru", "rcu", "rcud"))


def layer(raw: str, source: str = "grant", label: str = "grant 7") -> GrantLayer:
    return GrantLayer(parse_grant(raw), source=source, label=label)  # type: ignore[arg-type]


@pytest.fixture
async def env_scope() -> AsyncIterator[Callable[..., Scope]]:
    clients: list[BookStackClient] = []

    def factory(raw: str | None, shelves: Shelves | None = None, **kwargs: Any) -> Scope:
        fake = shelves or Shelves()
        client = BookStackClient(
            BASE_URL,
            "id",
            "secret",
            transport=httpx2.MockTransport(fake.handler),
            retry=RetryPolicy(max_attempts=1),
        )
        clients.append(client)
        return Scope(parse_grant(raw) if raw else None, client, **kwargs)

    yield factory
    for client in clients:
        await client.aclose()


def page(page_id: int, book_id: int, chapter_id: int = 0) -> dict[str, Any]:
    return {"id": page_id, "book_id": book_id, "chapter_id": chapter_id}


async def test_rights_are_the_intersection(env_scope: Callable[..., Scope]) -> None:
    scope = env_scope("book:1=rcud").narrowed(
        [layer("book:1=rcu"), layer("book:1=ru", "allowance", "")]
    )
    assert await scope.book_rights(1) == RU


async def test_outside_any_layer_is_outside(env_scope: Callable[..., Scope]) -> None:
    scope = env_scope("book:1=rcud").narrowed([layer("book:2=r")])
    assert await scope.book_rights(1) is None
    assert await scope.book_rights(2) is None
    with pytest.raises(BookStackNotFound):
        await scope.require(2, via="book")


async def test_carve_out_in_the_allowance_hides_a_page(env_scope: Callable[..., Scope]) -> None:
    scope = env_scope(None).narrowed(
        [layer("book:1=rcu"), layer("book:1=rcu,page:5=", "allowance", "")]
    )
    assert await scope.item_rights("page", page(5, 1)) == frozenset()
    assert await scope.item_rights("page", page(6, 1)) == RCU


async def test_without_an_env_grant_the_ceiling_is_the_unscoped_rights(
    env_scope: Callable[..., Scope],
) -> None:
    plain = env_scope(None).narrowed([layer("book:1=rcud")])
    assert await plain.book_rights(1) == RCU
    assert not plain.grants_delete
    deleting = env_scope(None, allow_delete=True).narrowed([layer("book:1=rcud")])
    assert await deleting.book_rights(1) == RCUD
    assert deleting.grants_delete
    read_only = env_scope(None, read_only=True, allow_delete=True).narrowed([layer("book:1=rcud")])
    assert await read_only.book_rights(1) == R
    assert not read_only.grants_write


async def test_refusal_blames_the_outermost_layer_lacking_the_right(
    env_scope: Callable[..., Scope],
) -> None:
    scope = env_scope("book:1=r").narrowed([layer("book:1=ru"), layer("book:1=r", "allowance", "")])
    with pytest.raises(ScopeError, match="the server does not allow this"):
        await scope.require(1, need="u")
    scope = env_scope("book:1=rcu").narrowed(
        [layer("book:1=ru"), layer("book:1=r", "allowance", "")]
    )
    with pytest.raises(ScopeError, match="allowance"):
        await scope.require(1, need="u")
    scope = env_scope("book:1=rcu").narrowed(
        [layer("book:1=r"), layer("book:1=ru", "allowance", "")]
    )
    with pytest.raises(ScopeError, match="grant 7"):
        await scope.require(1, need="u")


async def test_shelves_resolve_per_layer(env_scope: Callable[..., Scope]) -> None:
    shelves = Shelves(s3=[1, 2], s4=[2])
    scope = env_scope("shelf:3=rcu", shelves).narrowed([layer("shelf:4=r")])
    assert await scope.book_rights(1) is None
    assert await scope.book_rights(2) == R
    assert scope.shelf_ids == frozenset({3, 4})


async def test_request_scopes_share_the_shelf_cache(env_scope: Callable[..., Scope]) -> None:
    shelves = Shelves(s3=[1])
    env = env_scope("shelf:3=rcu", shelves)
    await env.refresh()
    for _ in range(3):
        await env.narrowed([layer("shelf:3=r")]).book_rights(1)
    assert shelves.requests == ["/api/shelves/3"]


async def test_book_rights_map_and_rows(env_scope: Callable[..., Scope]) -> None:
    scope = env_scope("book:1=rcu,book:2=r").narrowed([layer("book:1=r,page:9=r")])
    books = await scope.book_rights_map()
    assert dict(books) == {1: R}
    assert scope.row_readable("page", page(5, 1), books)
    assert not scope.row_readable("page", page(9, 3), books)  # the env ceiling hides book 3
    assert scope.row_readable("page", page(9, 2), books)
    assert scope.readable_shelf_ids == frozenset()


async def test_a_move_may_not_widen_any_layer(env_scope: Callable[..., Scope]) -> None:
    # Narrower in the allowance (rc), the same in the grant: allowed.
    scope = env_scope(None).narrowed(
        [layer("book:1=rcu,book:2=rcu"), layer("book:1=rcu,book:2=rc", "allowance", "")]
    )
    await scope.require_move_item("page", page(5, 1), to_book=2, to_chapter=None)  # no widening
    narrow = env_scope(None).narrowed(
        [layer("book:1=ru,book:2=rcu"), layer("book:1=rcu,book:2=rcu", "allowance", "")]
    )
    with pytest.raises(ScopeError, match="grant 7"):
        await narrow.require_move_item("page", page(5, 1), to_book=2, to_chapter=None)


async def test_container_delete_checks_items_with_entries_in_any_layer(
    env_scope: Callable[..., Scope],
) -> None:
    scope = env_scope(None, allow_delete=True).narrowed(
        [layer("book:1=rcud"), layer("book:1=rcud,page:5=ru", "allowance", "")]
    )
    await scope.require(1, need="d")
    with pytest.raises(ScopeError, match="page 5"):
        await scope.require_contents(
            "book", 1, [{"type": "page", "id": 5, "book_id": 1, "chapter_id": 0}], need="d"
        )


async def test_visibility_needs_every_layer(env_scope: Callable[..., Scope]) -> None:
    assert not env_scope("book:1=rcud").narrowed([layer("book:1=r")]).grants_write
    assert not env_scope("book:1=r").narrowed([layer("book:1=rcud")]).grants_delete
    assert env_scope("book:1=rcud").narrowed([layer("book:2=rd")]).grants_delete


async def test_the_shorthand_stays_visible_as_the_variable(
    env_scope: Callable[..., Scope],
) -> None:
    shorthand = env_scope("shelf:3=rcu", variable="BOOKSTACK_MCP_SCOPE")
    assert shorthand.narrowed([layer("shelf:3=rcu")]).variable == "BOOKSTACK_MCP_SCOPE"


# -- beyond the plan: messages, shelves, joins, lists ----------------------------------


async def test_refusals_name_who_can_widen_each_layer(env_scope: Callable[..., Scope]) -> None:
    env = env_scope("book:1=rcu")
    capped = env.narrowed([layer("book:1=rcu"), layer("book:1=r", "allowance", "")])
    with pytest.raises(ScopeError) as info:
        await capped.require(1, need="u")
    assert str(info.value) == (
        "Book 1 does not allow update through this grant: the allowance of the grant's issuer "
        "gives r, not u. Nothing was written; an admin can widen that allowance (an entry such "
        "as book:1=ru) if that should be allowed."
    )
    assert "issued this grant" not in str(info.value)
    granted = env.narrowed([layer("book:1=r"), layer("book:1=rcu", "allowance", "")])
    with pytest.raises(ScopeError) as info:
        await granted.require(1, need="u")
    assert str(info.value) == (
        "Book 1 does not allow update through this grant: grant 7 gives r, not u. Nothing was "
        "written; ask whoever issued this grant (grant 7) to add an entry such as book:1=ru if "
        "that should be allowed."
    )
    ceiling = env_scope("book:1=r").narrowed([layer("book:1=rcu")])
    with pytest.raises(ScopeError) as info:
        await ceiling.require(1, need="u")
    # The env grant is the operator's: a grant holder hears neither its name nor an entry.
    assert str(info.value) == (
        "Book 1 does not allow update: the server does not allow this. Nothing was written."
    )
    assert "issued this grant" not in str(info.value)


async def test_the_unscoped_ceiling_refuses_deletes_as_the_operators_choice(
    env_scope: Callable[..., Scope],
) -> None:
    scope = env_scope(None).narrowed([layer("book:1=rcud")])
    with pytest.raises(ScopeError) as info:
        await scope.require(1, need="d")
    message = str(info.value)
    assert message == (
        "Book 1 does not allow delete: the server does not allow this. Nothing was deleted."
    )
    unnamed = env_scope("book:1=rcud").narrowed([layer("book:1=r", label="")])
    with pytest.raises(ScopeError, match=r"this grant gives r, not u"):
        await unnamed.require(1, need="u")


async def test_outside_a_narrowed_scope_blames_the_outermost_layer_leaving_it_out(
    env_scope: Callable[..., Scope],
) -> None:
    scope = env_scope("book:1=rcu,book:2=rcu,book:3=rcu").narrowed(
        [
            layer("book:1=rcu,book:3=rcu,book:4=rcu"),
            layer("book:1=rcu,book:2=rcu,book:4=rcu", "allowance", ""),
        ]
    )
    with pytest.raises(ScopeError) as info:
        await scope.require(2, need="c")
    assert str(info.value) == (
        "Book 2 is not in this grant (grant 7), so it cannot create there. Nothing was created; "
        "use a book the grant allows create in, or ask whoever issued this grant (grant 7) to "
        "add this one."
    )
    with pytest.raises(ScopeError) as info:
        await scope.require(3, need="c")
    assert str(info.value) == (
        "Book 3 is not in the allowance of the grant's issuer, so it cannot create there. "
        "Nothing was created; use a book the grant allows create in, or ask an admin to add "
        "this one to that allowance."
    )
    with pytest.raises(ScopeError) as info:
        await scope.require(4, need="c")
    assert str(info.value) == (
        "Book 4 is not available through this grant, so it cannot create there: the server "
        "does not allow this. Nothing was created; use a book the grant allows create in."
    )
    with pytest.raises(ScopeError, match=r"^Shelf 3 is not available through this grant, so"):
        scope.require_shelf(3, need="u")
    with pytest.raises(ScopeError, match=r"^Shelf 3 is not in this grant, so it cannot update"):
        env_scope(None).narrowed([layer("book:1=r", label="")]).require_shelf(3, need="u")


async def test_shelves_need_every_layer(env_scope: Callable[..., Scope]) -> None:
    scope = env_scope("shelf:3=rcu,shelf:4=r").narrowed([layer("shelf:3=r,shelf:4=rcu,shelf:5=r")])
    assert scope.shelf_rights(3) == R
    assert scope.shelf_rights(4) == R
    assert scope.shelf_rights(5) is None
    scope.require_shelf(3)
    with pytest.raises(ScopeError, match=r"grant 7 gives r, not u"):
        scope.require_shelf(3, need="u")
    with pytest.raises(ScopeError, match=r"^Shelf 4 does not allow update: the server does not"):
        scope.require_shelf(4, need="u")
    with pytest.raises(BookStackNotFound):
        scope.require_shelf(5)
    assert scope.readable_shelf_ids == frozenset({3, 4})
    unscoped = env_scope(None, allow_delete=True)
    assert unscoped.shelf_rights(9) == RCUD
    assert env_scope(None).narrowed([layer("shelf:3=rcud")]).shelf_rights(3) == RCU


async def test_a_join_may_not_widen_any_layer(env_scope: Callable[..., Scope]) -> None:
    shelves = Shelves(s6=[1], s7=[2])
    env = env_scope(None, shelves, allow_delete=True)
    scope = env.narrowed([layer("shelf:6=rcu,shelf:7=rcud")])
    with pytest.raises(ScopeError) as info:
        await scope.require_join(1, 7)
    assert str(info.value) == (
        "Book 1 cannot join shelf 7: on it, grant 7 would allow rcud in the book, where it "
        "allows only rcu now. Nothing was written; leave the book off this shelf, or ask whoever "
        "issued this grant (grant 7) to add an entry such as book:1=rcu if that should be "
        "allowed."
    )
    await scope.require_join(2, 6)
    capped = env.narrowed(
        [layer("shelf:6=rcud,shelf:7=rcud"), layer("shelf:6=rcu,shelf:7=rcud", "allowance", "")]
    )
    with pytest.raises(ScopeError, match=r"the allowance of the grant's issuer would allow"):
        await capped.require_join(1, 7)
    decided = env.narrowed([layer("shelf:6=rcu,shelf:7=rcud,book:1=rcu")])
    await decided.require_join(1, 7)  # a book entry decides whatever the shelf


async def test_a_move_widening_the_allowance_names_it(env_scope: Callable[..., Scope]) -> None:
    scope = env_scope(None, allow_delete=True).narrowed(
        [layer("book:1=rcud,book:2=rcud"), layer("book:1=rcu,book:2=rcud", "allowance", "")]
    )
    with pytest.raises(ScopeError) as info:
        await scope.require_move_item("page", page(5, 1), to_book=2, to_chapter=None)
    message = str(info.value)
    assert message.startswith(
        "Page 5 cannot move from book 1 to book 2: the allowance of the grant's issuer allows d "
        "more in book 2 than in book 1. Nothing was written"
    )
    assert "an admin can widen that allowance (an entry such as page:5=ru)" in message
    ceiling = env_scope("book:1=rcu,book:2=rcud").narrowed([layer("book:1=rcud,book:2=rcud")])
    with pytest.raises(ScopeError, match=r"^Page 5 cannot move .*: the server does not allow"):
        await ceiling.require_move_item("page", page(5, 1), to_book=2, to_chapter=None)


async def test_container_delete_refuses_items_a_layer_hides(
    env_scope: Callable[..., Scope],
) -> None:
    scope = env_scope(None, allow_delete=True).narrowed(
        [layer("book:1=rcud"), layer("book:1=rcud,page:5=", "allowance", "")]
    )
    rows = [{"type": "page", "id": 5, "book_id": 1, "chapter_id": 0}]
    with pytest.raises(ScopeError) as info:
        await scope.require_contents("book", 1, rows, need="d")
    assert "5" not in str(info.value).replace("Book 1", "")
    allowed = env_scope(None, allow_delete=True).narrowed(
        [layer("book:1=rcud,page:5=rud"), layer("book:1=rcud", "allowance", "")]
    )
    await allowed.require_contents("book", 1, rows, need="d")
    granted = env_scope(None, allow_delete=True).narrowed(
        [layer("book:1=rcud,page:5=ru"), layer("book:1=rcud", "allowance", "")]
    )
    with pytest.raises(ScopeError) as info:
        await granted.require_contents("book", 1, rows, need="d")
    assert str(info.value) == (
        "Book 1 cannot be deleted: page 5 inside it has an entry without d in grant 7 "
        "(page:5=ru). Nothing was deleted; delete the other items one by one, or ask whoever "
        "issued this grant (grant 7) to add an entry such as page:5=rud."
    )


async def test_a_fresh_delete_reads_the_delete_shelves_of_every_layer(
    env_scope: Callable[..., Scope],
) -> None:
    shelves = Shelves(s6=[1], s7=[1])
    scope = env_scope(None, shelves, allow_delete=True).narrowed(
        [layer("shelf:6=rcud"), layer("shelf:7=rcud", "allowance", "")]
    )
    await scope.require(1, need="d")
    shelves.requests.clear()
    await scope.require(1, need="d", fresh=True)
    assert shelves.requests == ["/api/shelves/6", "/api/shelves/7"]
    shelves.requests.clear()
    await scope.require_item("page", page(5, 1), need="d", fresh=True)
    assert shelves.requests == ["/api/shelves/6", "/api/shelves/7"]


async def test_rows_need_every_layer(env_scope: Callable[..., Scope]) -> None:
    scope = env_scope("shelf:3=r,book:1=rcu,chapter:4=r").narrowed(
        [layer("shelf:3=r,book:1=r"), layer("shelf:3=r,book:1=r,page:8=", "allowance", "")]
    )
    books = await scope.book_rights_map()
    assert isinstance(books, BookRights)
    assert scope.row_readable("bookshelf", {"id": 3}, books)
    assert scope.row_readable("book", {"id": 1}, books)
    assert not scope.row_readable("book", {"id": 2}, books)
    assert not scope.row_readable("attachment", {"id": 1, "book_id": 1}, books)
    assert not scope.row_readable("page", page(8, 1), books)
    assert not scope.row_readable("page", {"id": 9, "book_id": 1}, books)  # no chapter_id
    assert scope.search_hit_in_scope({"type": "page", **page(9, 1)}, books)
    with pytest.raises(TypeError):
        scope.row_readable("book", {"id": 1}, {1: R})
    assert scope.has_item_entries
    assert scope.describe() == ["shelf:3=r", "book:1=r"]
    assert scope.book_entry(1) == R
    assert scope.book_entry(2) is None
    assert await scope.readable_books() == frozenset({1})
    single = env_scope(None).narrowed([layer("book:1=r")])
    assert single.row_readable("book", {"id": 1}, {1: R})
    assert not single.has_item_entries


async def test_layers_apply_read_only_mode(env_scope: Callable[..., Scope]) -> None:
    scope = env_scope("book:1=rcud", read_only=True).narrowed([layer("book:1=rcud")])
    assert await scope.book_rights(1) == R
    assert scope.describe() == ["book:1=r"]
    assert scope.active


async def test_the_read_only_ceiling_names_read_only_mode(
    env_scope: Callable[..., Scope],
) -> None:
    scope = env_scope(None, read_only=True).narrowed(
        [GrantLayer(parse_grant("book:1=rcu"), source="grant", label="grant 7")]
    )
    # Entries are read-only already; the universal ceiling is too.
    assert scope.shelf_rights(4) is None
    with pytest.raises(ScopeError, match=r"^Book 1 does not allow update: the server does not"):
        await scope.require(1, need="u")


async def test_a_ceiling_without_deletes_blocks_contents_as_the_operators_choice(
    env_scope: Callable[..., Scope],
) -> None:
    scope = env_scope(None).narrowed([layer("book:1=rcud,page:5=rud")])
    rows = [{"type": "page", "id": 5, "book_id": 1, "chapter_id": 0}]
    with pytest.raises(ScopeError) as info:
        await scope.require_contents("book", 1, rows, need="d")
    assert str(info.value) == (
        "Book 1 cannot be deleted: page 5 inside it does not allow delete: the server does not "
        "allow this. Nothing was deleted; delete the other items one by one."
    )
    hidden = env_scope(None, allow_delete=True).narrowed([layer("book:1=rcud,page:5=")])
    with pytest.raises(
        ScopeError, match=r"ask whoever issued this grant \(grant 7\) to change it\.$"
    ):
        await hidden.require_contents("book", 1, rows, need="d")


async def test_a_refused_join_pins_the_books_rights_in_the_layer(
    env_scope: Callable[..., Scope],
) -> None:
    shelves = Shelves(s6=[1], s7=[2])
    scope = env_scope(None, shelves, allow_delete=True).narrowed(
        [layer("shelf:6=rcu,shelf:7=rcud"), layer("book:1=rcu,shelf:7=rcud", "allowance", "")]
    )
    with pytest.raises(ScopeError) as info:
        await scope.require_join(1, 7)
    assert "an entry such as book:1=rcu if" in str(info.value)
    assert "book:1=rcud" not in str(info.value)


async def test_a_suggestion_holds_only_rights_the_outer_layers_give(
    env_scope: Callable[..., Scope],
) -> None:
    scope = env_scope(None, allow_delete=True).narrowed(
        [layer("book:1=rd"), layer("book:1=ru", "allowance", "")]
    )
    with pytest.raises(ScopeError) as info:
        await scope.require(1, need="u")
    assert "grant 7 gives rd, not u" in str(info.value)
    assert "an entry such as book:1=ru if" in str(info.value)
    contents = env_scope(None, allow_delete=True).narrowed(
        [layer("book:1=rcud,chapter:4=rc"), layer("book:1=rcud,chapter:4=rud", "allowance", "")]
    )
    rows = [{"type": "page", "id": 5, "book_id": 1, "chapter_id": 4}]
    with pytest.raises(ScopeError) as info:
        await contents.require_contents("book", 1, rows, need="d")
    assert "grant 7 (chapter:4=rc)" in str(info.value)
    assert "an entry such as chapter:4=rd." in str(info.value)


async def test_hidden_contents_name_who_can_change_the_hiding_layer(
    env_scope: Callable[..., Scope],
) -> None:
    rows = [{"type": "page", "id": 5, "book_id": 1, "chapter_id": 0}]
    by_allowance = env_scope(None, allow_delete=True).narrowed(
        [layer("book:1=rcud"), layer("book:1=rcud,page:5=", "allowance", "")]
    )
    with pytest.raises(ScopeError, match=r"ask an admin to change the allowance of the grant's"):
        await by_allowance.require_contents("book", 1, rows, need="d")
    by_env = env_scope("book:1=rcud,page:5=").narrowed([layer("book:1=rcud")])
    with pytest.raises(ScopeError) as info:
        await by_env.require_contents("book", 1, rows, need="d")
    assert "the server does not allow this. Nothing was deleted" in str(info.value)
    assert "page" not in str(info.value).lower().replace("pages", "")


async def test_a_universal_layer_without_read_reads_no_shelf(
    env_scope: Callable[..., Scope],
) -> None:
    scope = env_scope("shelf:3=r").narrowed(
        [layer("shelf:3=r"), GrantLayer(None, source="allowance", everything=frozenset())]
    )
    assert scope.readable_shelf_ids == frozenset()


async def _refuse(scope: Scope, what: str) -> None:
    if what == "update book":
        await scope.require(1, need="u")
    elif what == "create in missing book":
        await scope.require(4, need="c")
    elif what == "update shelf":
        scope.require_shelf(4, need="u")
    else:
        scope.require_shelf(5, need="u")


@pytest.mark.parametrize("variable", ["BOOKSTACK_MCP_GRANT", "BOOKSTACK_MCP_SCOPE"])
@pytest.mark.parametrize(
    ("env", "grant", "what"),
    [
        ("book:1=r", "book:1=rcu", "update book"),
        ("book:1=r", "book:1=rcu,book:4=rcu", "create in missing book"),
        ("shelf:4=r", "shelf:4=rcu", "update shelf"),
        ("shelf:4=r", "shelf:4=rcu,shelf:5=rcu", "update missing shelf"),
    ],
)
async def test_a_narrowed_scope_never_names_the_env_settings(
    env_scope: Callable[..., Scope], variable: str, env: str, grant: str, what: str
) -> None:
    # A refusal by the env layer, for a grant token's request: no variable, no operator, no
    # entry to ask for. Without a grant token the same refusal keeps naming them.
    base = env_scope(env, variable=variable)
    with pytest.raises(ScopeError) as plain:
        await _refuse(base, what)
    assert variable in str(plain.value)
    with pytest.raises(ScopeError) as info:
        await _refuse(base.narrowed([layer(grant)]), what)
    message = str(info.value)
    assert "the server does not allow this" in message
    for word in ("BOOKSTACK_MCP", "operator", "entry such as"):
        assert word not in message
