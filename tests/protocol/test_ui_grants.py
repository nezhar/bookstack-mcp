"""The grant pages: list, draft, edit by id, issue, rotate and revoke, on the real HTTP app
with BookStack reads through `fake_bookstack`."""

from __future__ import annotations

import asyncio
import re
from typing import Any

import pytest

from bookstack_mcp.accounts.grants import MAX_ENTRIES, MAX_OPEN_GRANTS
from bookstack_mcp.accounts.store import User
from bookstack_mcp.accounts.throttle import ReadLimit
from bookstack_mcp.accounts.tokens import token_hash
from bookstack_mcp.config import parse_grant

from .conftest import FakeBookStack, IssueGrant, StoreClock
from .http_helpers import jwks_client, jwks_requests, realm_key  # noqa: F401 - fixtures by name
from .ui_helpers import ORIGIN, UiClient, make_user, ui  # noqa: F401 - fixtures by name

PASSWORD = "a long password!"  # noqa: S105 - a test value
TOKEN = re.compile(r"bsmcp_gt_[A-Za-z0-9_-]{43}")


async def signed_in(
    ui: UiClient, *, role: str = "user", allowance: str | None = "book:1=rcu", name: str = "bob"
) -> User:
    user = await make_user(ui.store, name, PASSWORD, role=role)  # type: ignore[arg-type]
    if allowance is not None:
        await ui.store.set_allowance(user.id, parse_grant(allowance), {}, by=None)
    await ui.login(name, PASSWORD)
    return user


async def new_grant(ui: UiClient, name: str = "laptop") -> int:
    response = await ui.post("/admin/grants", {"name": name}, from_page="/admin/grants")
    assert response.status_code == 303
    return int(response.headers["location"].rsplit("/", 1)[1])


def book(fake: FakeBookStack, book_id: int, name: str = "Handbook") -> None:
    fake.add("GET", f"/api/books/{book_id}", {"id": book_id, "name": name, "contents": []})


async def version(ui: UiClient, grant_id: int) -> str:
    """The grant's version as the store has it now, which the editor's forms carry."""
    grant = await ui.store.grant(grant_id)
    return str(grant.version if grant else 1)


async def add(ui: UiClient, grant_id: int, kind: str, item_id: int | str) -> Any:
    return await ui.post(
        f"/admin/grants/{grant_id}/add",
        {"kind": kind, "id": str(item_id), "version": await version(ui, grant_id)},
        from_page=f"/admin/grants/{grant_id}",
    )


def rights_form(**entries: str) -> dict[str, str]:
    """The entries form: `book_1="ru"` lists book 1 with r and u ticked; `remove` removes."""
    form: dict[str, str] = {}
    for key, letters in entries.items():
        kind, item_id = key.split("_")
        form[f"entry:{kind}:{item_id}"] = "1"
        if letters == "remove":
            form[f"remove:{kind}:{item_id}"] = "1"
            continue
        for letter in letters:
            form[f"right:{kind}:{item_id}:{letter}"] = "1"
    return form


async def save(ui: UiClient, grant_id: int, **entries: str) -> Any:
    return await ui.post(
        f"/admin/grants/{grant_id}/entries",
        {**rights_form(**entries), "version": await version(ui, grant_id)},
        from_page=f"/admin/grants/{grant_id}",
    )


async def entries(ui: UiClient, grant_id: int) -> list[str]:
    grant = await ui.store.grant(grant_id)
    assert grant is not None
    return [str(entry) for entry in grant.entries]


async def issue(ui: UiClient, grant_id: int, days: str = "30", *, verb: str = "issue") -> Any:
    return await ui.post(
        f"/admin/grants/{grant_id}/{verb}",
        {"days": days, "version": await version(ui, grant_id)},
        from_page=f"/admin/grants/{grant_id}",
    )


async def test_a_new_draft_is_listed(ui: UiClient) -> None:
    user = await signed_in(ui)
    grant_id = await new_grant(ui, "laptop")
    listed = await ui.http.get("/admin/grants")
    assert "laptop" in listed.text and "draft" in listed.text
    assert f"/admin/grants/{grant_id}" in listed.text
    [grant] = await ui.store.grants_of(user.id)
    assert (grant.id, grant.name, grant.entries) == (grant_id, "laptop", ())


async def test_issue_shows_the_token_once(ui: UiClient, fake_bookstack: FakeBookStack) -> None:
    await signed_in(ui)
    book(fake_bookstack, 1)
    grant_id = await new_grant(ui)
    await add(ui, grant_id, "book", 1)
    issued = await issue(ui, grant_id)
    assert issued.status_code == 200 and issued.headers["cache-control"] == "no-store"
    token = TOKEN.search(issued.text)
    assert token
    assert token.group(0) not in issued.headers.get("location", "")
    assert await ui.store.active_grant(token_hash(token.group(0))) is not None
    again = await ui.http.get(f"/admin/grants/{grant_id}")
    assert token.group(0) not in again.text
    listed = await ui.http.get("/admin/grants")
    assert token.group(0) not in listed.text and "issued until" in listed.text
    assert token.group(0).encode() not in ui.db_path.read_bytes()


async def test_the_token_lives_as_long_as_chosen(
    ui: UiClient, fake_bookstack: FakeBookStack, store_clock: StoreClock
) -> None:
    await signed_in(ui)
    book(fake_bookstack, 1)
    grant_id = await new_grant(ui)
    await add(ui, grant_id, "book", 1)
    await issue(ui, grant_id, "7")
    grant = await ui.store.grant(grant_id)
    assert grant is not None and grant.expires_at == store_clock.now + 7 * 86400


async def test_the_token_and_names_are_not_logged(
    ui: UiClient, fake_bookstack: FakeBookStack, json_logs: Any
) -> None:
    await signed_in(ui)
    book(fake_bookstack, 1, "Secret handbook")
    grant_id = await new_grant(ui, "my laptop")
    await add(ui, grant_id, "book", 1)
    issued = await issue(ui, grant_id)
    token = TOKEN.search(issued.text)
    assert token
    text = str(json_logs())
    for secret in (token.group(0), "Secret handbook", "my laptop"):
        assert secret not in text
    lines = [r for r in json_logs() if r.get("action") == "grant_issue"]
    assert [(r["outcome"], r.get("user_id"), r.get("grant_id")) for r in lines] == [
        ("ok", 1, grant_id)
    ]


async def test_rotate_replaces_the_token(ui: UiClient, fake_bookstack: FakeBookStack) -> None:
    await signed_in(ui)
    book(fake_bookstack, 1)
    grant_id = await new_grant(ui)
    await add(ui, grant_id, "book", 1)
    first = TOKEN.search((await issue(ui, grant_id)).text)
    assert first
    rotated = await issue(ui, grant_id, "90", verb="rotate")
    second = TOKEN.search(rotated.text)
    assert second and second.group(0) != first.group(0)
    assert await ui.store.active_grant(token_hash(first.group(0))) is None
    assert await ui.store.active_grant(token_hash(second.group(0))) is not None


async def test_a_draft_cannot_be_rotated_nor_an_issued_grant_issued_again(
    ui: UiClient, fake_bookstack: FakeBookStack
) -> None:
    await signed_in(ui)
    book(fake_bookstack, 1)
    grant_id = await new_grant(ui)
    await add(ui, grant_id, "book", 1)
    assert "bsmcp_gt_" not in (await issue(ui, grant_id, verb="rotate")).text
    assert TOKEN.search((await issue(ui, grant_id)).text)
    assert "bsmcp_gt_" not in (await issue(ui, grant_id)).text


async def test_an_expired_grant_can_be_rotated(
    ui: UiClient, fake_bookstack: FakeBookStack, store_clock: StoreClock
) -> None:
    await signed_in(ui)
    book(fake_bookstack, 1)
    grant_id = await new_grant(ui)
    await add(ui, grant_id, "book", 1)
    await issue(ui, grant_id, "7")
    store_clock.now += 8 * 86400
    await ui.login("bob", PASSWORD)  # the session outlived its 8 hours
    assert "expired" in (await ui.http.get("/admin/grants")).text
    rotated = await issue(ui, grant_id, verb="rotate")
    token = TOKEN.search(rotated.text)
    assert token and await ui.store.active_grant(token_hash(token.group(0))) is not None


async def test_names_from_bookstack_are_escaped(
    ui: UiClient, fake_bookstack: FakeBookStack
) -> None:
    await signed_in(ui)
    book(fake_bookstack, 1, "<script>alert(1)</script>")
    grant_id = await new_grant(ui, name="<b>mine</b>")
    await add(ui, grant_id, "book", 1)
    page = await ui.http.get(f"/admin/grants/{grant_id}")
    assert "<script>alert(1)</script>" not in page.text and "&lt;script&gt;" in page.text
    assert "<b>mine</b>" not in page.text and "&lt;b&gt;mine" in page.text
    assert "<b>mine</b>" not in (await ui.http.get("/admin/grants")).text


async def test_adding_stores_the_label_and_the_read_right(
    ui: UiClient, fake_bookstack: FakeBookStack
) -> None:
    await signed_in(ui)
    book(fake_bookstack, 1, "Handbook")
    grant_id = await new_grant(ui)
    response = await add(ui, grant_id, "book", 1)
    assert response.status_code == 303
    grant = await ui.store.grant(grant_id)
    assert grant is not None
    assert [str(e) for e in grant.entries] == ["book:1=r"]
    assert dict(grant.labels) == {"book:1": "Handbook"}
    fake_bookstack.add("GET", "/api/books/1", {"id": 1, "name": "Renamed", "contents": []})
    page = await ui.http.get(f"/admin/grants/{grant_id}")
    assert "Handbook" in page.text and "Renamed" not in page.text


async def test_each_kind_can_be_added(ui: UiClient, fake_bookstack: FakeBookStack) -> None:
    await signed_in(ui, allowance="shelf:3=r,book:1=rcu")
    fake_bookstack.add("GET", "/api/shelves/3", {"id": 3, "name": "Shelf", "books": []})
    fake_bookstack.add(
        "GET", "/api/chapters/4", {"id": 4, "name": "Chapter", "book_id": 1, "pages": []}
    )
    fake_bookstack.add(
        "GET", "/api/pages/5", {"id": 5, "name": "Page", "book_id": 1, "chapter_id": 0}
    )
    book(fake_bookstack, 1)
    grant_id = await new_grant(ui)
    for kind, item_id in (("shelf", 3), ("book", 1), ("chapter", 4), ("page", 5)):
        assert (await add(ui, grant_id, kind, item_id)).status_code == 303
    assert await entries(ui, grant_id) == ["shelf:3=r", "book:1=r", "chapter:4=r", "page:5=r"]
    page = await ui.http.get(f"/admin/grants/{grant_id}")
    assert 'name="right:page:5:c"' not in page.text
    assert 'name="right:chapter:4:c"' in page.text


async def test_items_outside_the_allowance_cannot_be_added(
    ui: UiClient, fake_bookstack: FakeBookStack
) -> None:
    await signed_in(ui, allowance="book:1=r")
    book(fake_bookstack, 2, "Secret")
    grant_id = await new_grant(ui)
    response = await add(ui, grant_id, "book", 2)
    assert "No such item, or outside what you may grant" in response.text
    assert "Secret" not in response.text
    assert await entries(ui, grant_id) == []
    assert not [r for r in fake_bookstack.requests if r.url.path == "/api/books/2"]


async def test_missing_items_look_like_hidden_ones(
    ui: UiClient, fake_bookstack: FakeBookStack
) -> None:
    await signed_in(ui, allowance="book:1=r")
    grant_id = await new_grant(ui)
    response = await add(ui, grant_id, "page", 99)
    assert "No such item, or outside what you may grant" in response.text
    assert await entries(ui, grant_id) == []


async def test_a_user_without_an_allowance_can_add_nothing(
    ui: UiClient, fake_bookstack: FakeBookStack
) -> None:
    await signed_in(ui, allowance=None)
    book(fake_bookstack, 1)
    grant_id = await new_grant(ui)
    response = await add(ui, grant_id, "book", 1)
    assert "No such item, or outside what you may grant" in response.text


async def test_admins_pick_within_the_env_grant(
    ui: UiClient, fake_bookstack: FakeBookStack
) -> None:
    await signed_in(ui, role="admin", allowance=None, name="alice")
    book(fake_bookstack, 2)
    grant_id = await new_grant(ui)
    assert (await add(ui, grant_id, "book", 2)).status_code == 303
    await save(ui, grant_id, book_2="rcu")
    assert await entries(ui, grant_id) == ["book:2=rcu"]
    response = await save(ui, grant_id, book_2="rcud")  # no deletes without ALLOW_DELETE
    assert "book:2" in response.text
    assert await entries(ui, grant_id) == ["book:2=rcu"]


async def test_adding_twice_is_refused(ui: UiClient, fake_bookstack: FakeBookStack) -> None:
    await signed_in(ui)
    book(fake_bookstack, 1)
    grant_id = await new_grant(ui)
    await add(ui, grant_id, "book", 1)
    response = await add(ui, grant_id, "book", 1)
    assert "already" in response.text
    assert await entries(ui, grant_id) == ["book:1=r"]


@pytest.mark.parametrize(("kind", "item_id"), [("bookshelf", "1"), ("book", "0"), ("book", "x")])
async def test_bad_adds_are_400(ui: UiClient, kind: str, item_id: str) -> None:
    await signed_in(ui)
    grant_id = await new_grant(ui)
    assert (await add(ui, grant_id, kind, item_id)).status_code == 400


async def test_the_entry_limit_holds(ui: UiClient, fake_bookstack: FakeBookStack) -> None:
    await signed_in(ui)
    grant_id = await new_grant(ui)
    full = ",".join(f"page:{n}=" for n in range(1, MAX_ENTRIES + 1))
    await ui.store.set_grant_entries(grant_id, parse_grant(full), {})
    book(fake_bookstack, 1)
    response = await add(ui, grant_id, "book", 1)
    assert f"at most {MAX_ENTRIES}" in response.text
    assert len(await entries(ui, grant_id)) == MAX_ENTRIES


async def test_the_open_grant_limit_holds(ui: UiClient) -> None:
    user = await signed_in(ui)
    for n in range(MAX_OPEN_GRANTS):
        await ui.store.create_grant(user.id, f"g{n}")
    response = await ui.post("/admin/grants", {"name": "one more"}, from_page="/admin/grants")
    assert response.status_code == 200 and f"at most {MAX_OPEN_GRANTS}" in response.text
    assert len(await ui.store.grants_of(user.id)) == MAX_OPEN_GRANTS
    await ui.store.revoke_grant(1, by=user.id)
    assert (
        await ui.post("/admin/grants", {"name": "now"}, from_page="/admin/grants")
    ).status_code == 303


async def test_rights_can_be_saved_within_the_allowance(
    ui: UiClient, fake_bookstack: FakeBookStack
) -> None:
    await signed_in(ui, allowance="book:1=rcu")
    book(fake_bookstack, 1)
    grant_id = await new_grant(ui)
    await add(ui, grant_id, "book", 1)
    assert (await save(ui, grant_id, book_1="u")).status_code == 303
    assert await entries(ui, grant_id) == ["book:1=ru"]  # u implies r


async def test_rights_beyond_the_allowance_are_refused(
    ui: UiClient, fake_bookstack: FakeBookStack
) -> None:
    await signed_in(ui, allowance="book:1=r")
    book(fake_bookstack, 1, "Handbook")
    grant_id = await new_grant(ui)
    await add(ui, grant_id, "book", 1)
    response = await save(ui, grant_id, book_1="u")
    assert "book:1" in response.text and "allow" in response.text
    assert await entries(ui, grant_id) == ["book:1=r"]


async def test_entries_no_longer_readable_are_refused_without_their_names(
    ui: UiClient, fake_bookstack: FakeBookStack
) -> None:
    user = await signed_in(ui, allowance="book:1=rcu")
    book(fake_bookstack, 1, "Handbook")
    grant_id = await new_grant(ui)
    await add(ui, grant_id, "book", 1)
    await ui.store.set_allowance(user.id, parse_grant("book:2=r"), {}, by=None)
    response = await save(ui, grant_id, book_1="ru")
    assert "book:1" in response.text and "outside what you may grant" in response.text
    assert await entries(ui, grant_id) == ["book:1=r"]
    # Narrowing and carving out need no check: they never widen.
    assert (await save(ui, grant_id, book_1="")).status_code == 303
    assert await entries(ui, grant_id) == ["book:1="]


async def test_entries_can_be_removed(ui: UiClient, fake_bookstack: FakeBookStack) -> None:
    await signed_in(ui)
    book(fake_bookstack, 1)
    grant_id = await new_grant(ui)
    await add(ui, grant_id, "book", 1)
    assert (await save(ui, grant_id, book_1="remove")).status_code == 303
    grant = await ui.store.grant(grant_id)
    assert grant is not None and grant.entries == () and dict(grant.labels) == {}


async def test_entries_not_in_the_form_stay_as_they_are(
    ui: UiClient, fake_bookstack: FakeBookStack
) -> None:
    await signed_in(ui)
    book(fake_bookstack, 1)
    grant_id = await new_grant(ui)
    await add(ui, grant_id, "book", 1)
    await ui.post(
        f"/admin/grants/{grant_id}/entries",
        {"entry:book:2": "1", "right:book:2:r": "1"},  # not in the grant: ignored
        from_page=f"/admin/grants/{grant_id}",
    )
    assert await entries(ui, grant_id) == ["book:1=r"]


async def test_create_on_a_page_is_refused(ui: UiClient, fake_bookstack: FakeBookStack) -> None:
    await signed_in(ui)
    fake_bookstack.add("GET", "/api/pages/5", {"id": 5, "name": "P", "book_id": 1, "chapter_id": 0})
    grant_id = await new_grant(ui)
    await add(ui, grant_id, "page", 5)
    response = await save(ui, grant_id, page_5="rc")
    assert "c is not allowed on a page" in response.text
    assert await entries(ui, grant_id) == ["page:5=r"]


async def test_users_cannot_see_or_change_other_grants(ui: UiClient) -> None:
    eve = await make_user(ui.store, "eve", "another password!")
    theirs = await ui.store.create_grant(eve.id, "eve's")
    await signed_in(ui)
    assert (await ui.http.get(f"/admin/grants/{theirs.id}")).status_code == 404
    for verb, form in (
        ("revoke", {}),
        ("add", {"kind": "book", "id": "1"}),
        ("entries", {}),
        ("issue", {"days": "30"}),
        ("rotate", {"days": "30"}),
    ):
        refused = await ui.post(
            f"/admin/grants/{theirs.id}/{verb}", form, from_page="/admin/grants"
        )
        assert refused.status_code == 404, verb
    grant = await ui.store.grant(theirs.id)
    assert grant is not None and grant.revoked_at is None and grant.issued_at is None
    assert "eve's" not in (await ui.http.get("/admin/grants")).text
    assert (await ui.http.get("/admin/grants/999")).status_code == 404


async def test_admins_revoke_any_grant_but_edit_only_their_own(ui: UiClient) -> None:
    bob = await make_user(ui.store, "bob", PASSWORD)
    theirs = await ui.store.create_grant(bob.id, "bob's")
    await signed_in(ui, role="admin", allowance=None, name="alice")
    assert (await ui.http.get(f"/admin/grants/{theirs.id}")).status_code == 404
    added = await ui.post(
        f"/admin/grants/{theirs.id}/add", {"kind": "book", "id": "1"}, from_page="/admin/grants"
    )
    assert added.status_code == 404
    revoked = await ui.post(f"/admin/grants/{theirs.id}/revoke", {}, from_page="/admin/grants")
    assert revoked.status_code == 303 and revoked.headers["location"] == "/admin/all-grants"
    grant = await ui.store.grant(theirs.id)
    assert grant is not None and grant.revoked_by is not None
    rows = await ui.store.audit_rows(offset=0, count=1)
    assert (rows[0].action, rows[0].target) == ("grant_revoked", f"grant:{theirs.id}")


async def test_revoke_ends_the_token(ui: UiClient, issue_grant: IssueGrant) -> None:
    await signed_in(ui)
    token = await issue_grant("book:1=r", username="bob")
    [grant] = await ui.store.grants_of(1)
    assert await ui.store.active_grant(token_hash(token)) is not None
    response = await ui.post(
        f"/admin/grants/{grant.id}/revoke", {}, from_page=f"/admin/grants/{grant.id}"
    )
    assert (
        response.status_code == 303 and response.headers["location"] == f"/admin/grants/{grant.id}"
    )
    assert await ui.store.active_grant(token_hash(token)) is None
    page = await ui.http.get(f"/admin/grants/{grant.id}")
    assert "revoked" in page.text
    assert f"/admin/grants/{grant.id}/entries" not in page.text


async def test_a_revoked_grant_cannot_be_changed(
    ui: UiClient, fake_bookstack: FakeBookStack
) -> None:
    await signed_in(ui)
    book(fake_bookstack, 1)
    grant_id = await new_grant(ui)
    await add(ui, grant_id, "book", 1)
    await ui.post(f"/admin/grants/{grant_id}/revoke", {}, from_page=f"/admin/grants/{grant_id}")
    for response in (
        await save(ui, grant_id, book_1="ru"),
        await issue(ui, grant_id),
        await issue(ui, grant_id, verb="rotate"),
        await add(ui, grant_id, "book", 2),
    ):
        assert "revoked" in response.text and "bsmcp_gt_" not in response.text
    assert await entries(ui, grant_id) == ["book:1=r"]
    grant = await ui.store.grant(grant_id)
    assert grant is not None and grant.issued_at is None


async def test_issuing_an_empty_grant_is_refused(ui: UiClient) -> None:
    await signed_in(ui)
    grant_id = await new_grant(ui)
    response = await issue(ui, grant_id)
    assert "bsmcp_gt_" not in response.text and "at least one" in response.text
    grant = await ui.store.grant(grant_id)
    assert grant is not None and grant.issued_at is None


@pytest.mark.parametrize("name", ["", " ", "x" * 101, "tab\there", "bidi\u202eover"])
async def test_grant_names_are_checked(ui: UiClient, name: str) -> None:
    await signed_in(ui)
    response = await ui.post("/admin/grants", {"name": name}, from_page="/admin/grants")
    assert response.status_code == 200 and await ui.store.grants_of(1) == []


async def test_grant_names_are_trimmed(ui: UiClient) -> None:
    await signed_in(ui)
    grant_id = await new_grant(ui, "  laptop  ")
    grant = await ui.store.grant(grant_id)
    assert grant is not None and grant.name == "laptop"


@pytest.mark.parametrize("days", ["0", "1", "1000", "x", ""])
async def test_lifetimes_are_limited(
    ui: UiClient, fake_bookstack: FakeBookStack, days: str
) -> None:
    await signed_in(ui)
    book(fake_bookstack, 1)
    grant_id = await new_grant(ui)
    await add(ui, grant_id, "book", 1)
    response = await issue(ui, grant_id, days)
    assert "bsmcp_gt_" not in response.text
    grant = await ui.store.grant(grant_id)
    assert grant is not None and grant.issued_at is None


async def test_every_change_is_audited_without_names_or_tokens(
    ui: UiClient, fake_bookstack: FakeBookStack
) -> None:
    await signed_in(ui)
    book(fake_bookstack, 1, "Handbook")
    grant_id = await new_grant(ui, "laptop")
    await add(ui, grant_id, "book", 1)
    await save(ui, grant_id, book_1="ru")
    token = TOKEN.search((await issue(ui, grant_id)).text)
    assert token
    await issue(ui, grant_id, verb="rotate")
    await ui.post(f"/admin/grants/{grant_id}/revoke", {}, from_page=f"/admin/grants/{grant_id}")
    rows = [
        r
        for r in await ui.store.audit_rows(offset=0, count=50)
        if r.action not in ("login", "allowance_set")
    ]
    target = f"grant:{grant_id}"
    assert [(r.action, r.target, r.detail, r.actor_id) for r in reversed(rows)] == [
        ("grant_created", target, "", 1),
        ("grant_updated", target, "book:1=r", 1),
        ("grant_updated", target, "book:1=ru", 1),
        ("grant_issued", target, "book:1=ru", 1),
        ("grant_rotated", target, "book:1=ru", 1),
        ("grant_revoked", target, "", 1),
    ]
    text = str(rows)
    for secret in ("laptop", "Handbook", token.group(0)):
        assert secret not in text


async def test_editing_needs_the_csrf_token(ui: UiClient, fake_bookstack: FakeBookStack) -> None:
    await signed_in(ui)
    book(fake_bookstack, 1)
    grant_id = await new_grant(ui)

    response = await ui.http.post(
        f"/admin/grants/{grant_id}/add",
        data={"kind": "book", "id": "1"},
        headers={"Origin": ORIGIN},
    )
    assert response.status_code == 403
    assert await entries(ui, grant_id) == []


def page_42(fake: FakeBookStack) -> None:
    fake.add("GET", "/api/pages/42", {"id": 42, "name": "P", "book_id": 1, "chapter_id": 0})


async def grant_with(ui: UiClient, text: str) -> int:
    grant_id = await new_grant(ui)
    await ui.store.set_grant_entries(grant_id, parse_grant(text), {})
    return grant_id


async def test_removing_a_carve_out_is_refused_beyond_the_allowance(
    ui: UiClient, fake_bookstack: FakeBookStack
) -> None:
    await signed_in(ui, allowance="book:1=rcu,page:42=r")
    page_42(fake_bookstack)
    grant_id = await grant_with(ui, "book:1=rcu,page:42=")
    response = await save(ui, grant_id, page_42="remove")
    assert "page:42" in response.text and "removing it would allow cu" in response.text
    assert await entries(ui, grant_id) == ["book:1=rcu", "page:42="]


async def test_removing_a_carve_out_of_a_hidden_item_is_refused(
    ui: UiClient, fake_bookstack: FakeBookStack
) -> None:
    await signed_in(ui, allowance="book:1=rcu,page:42=")
    page_42(fake_bookstack)
    grant_id = await grant_with(ui, "book:1=rcu,page:42=")
    response = await save(ui, grant_id, page_42="remove")
    assert "page:42" in response.text and "outside what you may grant" in response.text
    assert await entries(ui, grant_id) == ["book:1=rcu", "page:42="]


async def test_removing_a_carve_out_within_the_allowance_is_allowed(
    ui: UiClient, fake_bookstack: FakeBookStack
) -> None:
    await signed_in(ui, allowance="book:1=rcu")
    page_42(fake_bookstack)
    grant_id = await grant_with(ui, "book:1=rcu,page:42=")
    assert (await save(ui, grant_id, page_42="remove")).status_code == 303
    assert await entries(ui, grant_id) == ["book:1=rcu"]


async def test_removing_a_narrower_entry_is_checked_too(
    ui: UiClient, fake_bookstack: FakeBookStack
) -> None:
    user = await signed_in(ui, allowance="book:1=rcu")
    page_42(fake_bookstack)
    grant_id = await grant_with(ui, "book:1=rcu,page:42=r")
    await ui.store.set_allowance(user.id, parse_grant("book:1=rcu,page:42=r"), {}, by=None)
    response = await save(ui, grant_id, page_42="remove")
    assert "page:42" in response.text and "removing it would allow cu" in response.text
    assert await entries(ui, grant_id) == ["book:1=rcu", "page:42=r"]


async def test_the_editor_forms_carry_the_grant_version(
    ui: UiClient, fake_bookstack: FakeBookStack
) -> None:
    await signed_in(ui)
    book(fake_bookstack, 1)
    grant_id = await new_grant(ui)
    await add(ui, grant_id, "book", 1)
    page = await ui.http.get(f"/admin/grants/{grant_id}")
    assert page.text.count(f'name="version" value="{await version(ui, grant_id)}"') == 3


async def test_an_edit_from_an_old_page_is_refused(
    ui: UiClient, fake_bookstack: FakeBookStack
) -> None:
    await signed_in(ui)
    book(fake_bookstack, 1)
    grant_id = await new_grant(ui)
    await add(ui, grant_id, "book", 1)
    old = await version(ui, grant_id)
    await save(ui, grant_id, book_1="ru")  # another tab
    stale = await ui.post(
        f"/admin/grants/{grant_id}/entries",
        {**rights_form(book_1="remove"), "version": old},
        from_page=f"/admin/grants/{grant_id}",
    )
    assert "changed meanwhile" in stale.text
    assert await entries(ui, grant_id) == ["book:1=ru"]


async def test_concurrent_edits_keep_one(ui: UiClient, fake_bookstack: FakeBookStack) -> None:
    await signed_in(ui)
    book(fake_bookstack, 1)
    book(fake_bookstack, 2)
    await ui.store.set_allowance(1, parse_grant("book:1=rcu,book:2=rcu"), {}, by=None)
    grant_id = await new_grant(ui)
    page = await ui.http.get(f"/admin/grants/{grant_id}")
    form = {"csrf": ui.csrf(page), "version": await version(ui, grant_id)}
    answers = await asyncio.gather(
        *(
            ui.http.post(
                f"/admin/grants/{grant_id}/add",
                data={**form, "kind": "book", "id": str(n)},
                headers={"Origin": ORIGIN},
            )
            for n in (1, 2)
        )
    )
    assert sorted(a.status_code for a in answers) == [200, 303]
    assert len(await entries(ui, grant_id)) == 1
    assert any("changed meanwhile" in a.text for a in answers)


async def test_a_grant_that_only_hides_cannot_be_issued(ui: UiClient) -> None:
    await signed_in(ui)
    grant_id = await grant_with(ui, "page:42=")
    response = await issue(ui, grant_id)
    assert "bsmcp_gt_" not in response.text and "at least one item a right" in response.text
    grant = await ui.store.grant(grant_id)
    assert grant is not None and grant.issued_at is None


async def test_a_replayed_rotate_makes_no_new_token(
    ui: UiClient, fake_bookstack: FakeBookStack
) -> None:
    await signed_in(ui)
    book(fake_bookstack, 1)
    grant_id = await new_grant(ui)
    await add(ui, grant_id, "book", 1)
    await issue(ui, grant_id)
    page = await ui.http.get(f"/admin/grants/{grant_id}")
    form = {"csrf": ui.csrf(page), "days": "30", "version": await version(ui, grant_id)}

    async def rotate() -> Any:
        return await ui.http.post(
            f"/admin/grants/{grant_id}/rotate", data=form, headers={"Origin": ORIGIN}
        )

    first = TOKEN.search((await rotate()).text)
    assert first
    replay = await rotate()  # a reload of the token page
    assert "bsmcp_gt_" not in replay.text and "already issued or rotated" in replay.text
    assert await ui.store.active_grant(token_hash(first.group(0))) is not None
    rows = [r.action for r in await ui.store.audit_rows(offset=0, count=20)]
    assert rows.count("grant_rotated") == 1


async def test_a_replayed_issue_makes_no_new_token(
    ui: UiClient, fake_bookstack: FakeBookStack
) -> None:
    await signed_in(ui)
    book(fake_bookstack, 1)
    grant_id = await new_grant(ui)
    await add(ui, grant_id, "book", 1)
    page = await ui.http.get(f"/admin/grants/{grant_id}")
    form = {"csrf": ui.csrf(page), "days": "30", "version": await version(ui, grant_id)}
    answers = await asyncio.gather(
        *(
            ui.http.post(f"/admin/grants/{grant_id}/issue", data=form, headers={"Origin": ORIGIN})
            for _ in range(3)
        )
    )
    assert sum(1 for a in answers if TOKEN.search(a.text)) == 1


async def test_bookstack_reads_are_limited_per_user(
    ui: UiClient, fake_bookstack: FakeBookStack
) -> None:
    ui.app.reads = ReadLimit(per_window=2)
    await signed_in(ui, allowance="book:1=rcu,book:2=rcu,book:3=rcu")
    for n in (1, 2, 3):
        book(fake_bookstack, n)
    grant_id = await new_grant(ui)
    assert (await add(ui, grant_id, "book", 1)).status_code == 303
    assert (await add(ui, grant_id, "book", 2)).status_code == 303
    refused = await add(ui, grant_id, "book", 3)
    assert "Too many BookStack reads" in refused.text
    assert await entries(ui, grant_id) == ["book:1=r", "book:2=r"]
    assert not [r for r in fake_bookstack.requests if r.url.path == "/api/books/3"]


async def test_parallel_creates_stay_within_the_open_grant_limit(ui: UiClient) -> None:
    user = await signed_in(ui)
    for n in range(MAX_OPEN_GRANTS - 1):
        await ui.store.create_grant(user.id, f"g{n}")
    page = await ui.http.get("/admin/grants")
    form = {"csrf": ui.csrf(page), "name": "more"}
    answers = await asyncio.gather(
        *(ui.http.post("/admin/grants", data=form, headers={"Origin": ORIGIN}) for _ in range(4))
    )
    assert sorted(a.status_code for a in answers) == [200, 200, 200, 303]
    assert await ui.store.open_grant_count(user.id) == MAX_OPEN_GRANTS
