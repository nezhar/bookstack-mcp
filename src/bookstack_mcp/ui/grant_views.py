"""The grant pages: a user's own grants, the editor (entries added by id, their rights),
issuing, rotating and revoking a grant's token.

- A user sees and changes only their own grants: any other grant id answers 404, as a missing
  one does. An admin may also revoke anyone's grant, but edits only their own.
- What may be granted is the picker scope (`accounts.grants.picker_scope`): the env grant for
  an admin, the env grant narrowed to the allowance for a user. These checks help the issuer;
  the limit is the per-request intersection of grant, allowance and env grant.
- A token is shown once, in the answer to the POST that issues or rotates it, never in a URL
  and never stored: the store keeps its SHA-256.
- Every change is audited with the grant's id and its entries; never its name, an item's
  name or a token. Never log any of them either.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Any

from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import Response

from bookstack_mcp.accounts.grants import (
    DEFAULT_LIFETIME_DAYS,
    GRANT_KINDS,
    MAX_ENTRIES,
    MAX_OPEN_GRANTS,
    NAME_MAX,
    TOKEN_LIFETIMES_DAYS,
    EntryEdit,
    check_entries_within,
    check_grant_name,
    entry_key,
    picker_scope,
)
from bookstack_mcp.accounts.store import Grant, GrantChanged, LimitReached, StoreError
from bookstack_mcp.accounts.tokens import new_grant_token, token_hash
from bookstack_mcp.client import BookStackError, BookStackNotFound
from bookstack_mcp.config import GrantEntry, GrantKind, Rights
from bookstack_mcp.scope import GrantLayer, Scope
from bookstack_mcp.ui.security import (
    Endpoint,
    Signed,
    guarded,
    note_grant,
    parse_id,
    redirect,
    render,
)
from bookstack_mcp.ui.tree import read_item, resolve_item, rights_on

if TYPE_CHECKING:
    from bookstack_mcp.ui.app import Ui

__all__ = ["GRANTS_PATH", "NOT_GRANTABLE", "routes"]

GRANTS_PATH = "/admin/grants"
NOT_GRANTABLE = "No such item, or outside what you may grant."
REVOKED = "This grant is revoked: it cannot be changed, issued or rotated."
UNREADABLE = "BookStack could not be read. Try again in a moment."
CHANGED = (
    "The grant changed meanwhile (in another tab or window): nothing was saved. "
    "Check it below and try again."
)
TOKEN_STALE = (
    "This grant's token was already issued or rotated, or the grant changed meanwhile: "  # noqa: S105
    "no new token was made. Check the grant and rotate again if you still need a new token."
)
TOO_MANY_READS = (
    "Too many BookStack reads from your grant pages in the last minute: nothing was saved. "
    "Wait a minute and try again."
)


class _TooManyReads(Exception):
    """The user's `ReadLimit` is used up."""


class _Reader:
    """BookStack item reads for one request: each counted against the user's `ReadLimit`
    (`ui.reads`) and read once."""

    def __init__(self, ui: Ui, user_id: int) -> None:
        self._ui = ui
        self._user_id = user_id
        self._items: dict[tuple[GrantKind, int], Mapping[str, Any] | BookStackNotFound] = {}

    async def __call__(self, kind: GrantKind, item_id: int) -> Mapping[str, Any]:
        key = (kind, item_id)
        if key not in self._items:
            if not self._ui.reads.take(self._user_id):
                raise _TooManyReads
            try:
                self._items[key] = await read_item(self._ui.client, kind, item_id)
            except BookStackNotFound as missing:
                self._items[key] = missing
        found = self._items[key]
        if isinstance(found, BookStackNotFound):
            raise found
        return found


def _form_version(signed: Signed) -> int:
    """The grant version the form was made from (hidden field `version`); 400 without one."""
    return parse_id(signed.form.get("version", ""))


_KIND_NAMES = {"shelf": "Shelf", "book": "Book", "chapter": "Chapter", "page": "Page"}


def _detail(entries: Sequence[GrantEntry]) -> str:
    """Entries as the audit log keeps them: `kind:id=rights`, nothing else."""
    return ",".join(str(entry) for entry in entries)


def _grant_path(grant_id: int) -> str:
    return f"{GRANTS_PATH}/{grant_id}"


async def _grant(ui: Ui, request: Request, signed: Signed, *, admin_too: bool = False) -> Grant:
    """The grant the path names, if it is the signed-in user's own (or, `admin_too`, any
    grant for an admin); else 404, the same as for a grant that does not exist."""
    grant_id = parse_id(str(request.path_params.get("grant_id", "")))
    note_grant(request, grant_id)
    grant = await ui.store.grant(grant_id)
    user = signed.user
    if grant is None:
        raise HTTPException(404)
    if grant.owner_id != user.id and not (admin_too and user.role == "admin"):
        raise HTTPException(404)
    return grant


async def _list(ui: Ui, signed: Signed, *, message: str | None = None, name: str = "") -> Response:
    now = ui.store.now()
    grants = await ui.store.grants_of(signed.user.id)
    rows = [
        {
            "id": grant.id,
            "name": grant.name,
            "state": grant.state(now),
            "expires_at": grant.expires_at,
            "entries": len(grant.entries),
            "last_used_at": grant.last_used_at,
        }
        for grant in reversed(grants)
    ]
    return render(
        ui,
        "grants.html",
        signed=signed,
        title="My grants",
        grants=rows,
        message=message,
        typed_name=name,
    )


async def _editor(
    ui: Ui, signed: Signed, grant: Grant, *, messages: Sequence[str] = ()
) -> Response:
    rows = [
        {
            "kind": entry.kind,
            "kind_name": _KIND_NAMES[entry.kind],
            "id": entry.id,
            "key": entry_key(entry.kind, entry.id),
            "label": grant.labels.get(entry_key(entry.kind, entry.id), ""),
            "rights": entry.rights,
        }
        for entry in grant.entries
    ]
    return render(
        ui,
        "grant.html",
        signed=signed,
        title=grant.name,
        grant=grant,
        state=grant.state(ui.store.now()),
        entries=rows,
        kinds=[(kind, _KIND_NAMES[kind]) for kind in GRANT_KINDS],
        lifetimes=TOKEN_LIFETIMES_DAYS,
        default_lifetime=DEFAULT_LIFETIME_DAYS,
        max_entries=MAX_ENTRIES,
        messages=list(messages),
    )


async def _create(ui: Ui, request: Request, signed: Signed) -> Response:
    typed = signed.form.get("name", "")
    try:
        name = check_grant_name(typed)
    except ValueError as problem:
        return await _list(ui, signed, message=str(problem), name=typed[:NAME_MAX])
    try:  # the store counts the open grants in the same transaction
        grant = await ui.store.create_grant(signed.user.id, name)
    except LimitReached:
        return await _list(
            ui,
            signed,
            message=f"You may hold at most {MAX_OPEN_GRANTS} grants that are not revoked: "
            "revoke one you no longer use first.",
        )
    note_grant(request, grant.id)
    await ui.store.audit(signed.user.id, "grant_created", f"grant:{grant.id}")
    return redirect(_grant_path(grant.id))


_FULL = f"A grant holds at most {MAX_ENTRIES} items: remove one first."


async def _reload(ui: Ui, signed: Signed, grant: Grant, message: str) -> Response:
    """The editor for the grant as the store has it now, with `message`."""
    fresh = await ui.store.grant(grant.id)
    return await _editor(ui, signed, fresh or grant, messages=[message])


async def _set_entries(
    ui: Ui,
    signed: Signed,
    grant: Grant,
    entries: Sequence[GrantEntry],
    labels: dict[str, str],
) -> Response:
    try:
        await ui.store.set_grant_entries(grant.id, entries, labels, version=grant.version)
    except GrantChanged:
        return await _reload(ui, signed, grant, CHANGED)
    except LimitReached:
        return await _reload(ui, signed, grant, _FULL)
    except StoreError:  # revoked meanwhile
        return await _reload(ui, signed, grant, REVOKED)
    await ui.store.audit(signed.user.id, "grant_updated", f"grant:{grant.id}", _detail(entries))
    return redirect(_grant_path(grant.id))


async def _add(ui: Ui, request: Request, signed: Signed) -> Response:
    grant = await _grant(ui, request, signed)
    if grant.revoked_at is not None:
        return await _editor(ui, signed, grant, messages=[REVOKED])
    typed = signed.form.get("kind", "")
    if typed not in GRANT_KINDS:
        raise HTTPException(400)
    kind: GrantKind = typed
    item_id = parse_id(signed.form.get("id", ""))
    if _form_version(signed) != grant.version:
        return await _editor(ui, signed, grant, messages=[CHANGED])
    if any(entry.kind == kind and entry.id == item_id for entry in grant.entries):
        message = "That item is already in the grant: change its rights in the table."
        return await _editor(ui, signed, grant, messages=[message])
    if len(grant.entries) >= MAX_ENTRIES:
        return await _editor(ui, signed, grant, messages=[_FULL])
    scope = await picker_scope(ui.env_scope, ui.store, signed.user)
    reader = _Reader(ui, signed.user.id)
    try:
        label, _rights = await resolve_item(ui.client, scope, kind, item_id, read=reader)
    except BookStackNotFound:
        return await _editor(ui, signed, grant, messages=[NOT_GRANTABLE])
    except _TooManyReads:
        return await _editor(ui, signed, grant, messages=[TOO_MANY_READS])
    except BookStackError:
        return await _editor(ui, signed, grant, messages=[UNREADABLE])
    entry = GrantEntry(kind=kind, id=item_id, rights=frozenset({"r"}))
    labels = {**grant.labels, entry_key(kind, item_id): label}
    return await _set_entries(ui, signed, grant, (*grant.entries, entry), labels)


async def _save(ui: Ui, request: Request, signed: Signed) -> Response:
    grant = await _grant(ui, request, signed)
    if grant.revoked_at is not None:
        return await _editor(ui, signed, grant, messages=[REVOKED])
    if _form_version(signed) != grant.version:
        return await _editor(ui, signed, grant, messages=[CHANGED])
    try:
        entries = EntryEdit(signed.form).apply(grant.entries)
    except ValueError as problem:
        return await _editor(
            ui, signed, grant, messages=[f"The rights could not be saved: {problem}."]
        )
    if tuple(entries) == grant.entries:
        return redirect(_grant_path(grant.id))
    reader = _Reader(ui, signed.user.id)
    picker: Scope | None = None
    # What the new entries give, within the env grant: the allowance is left out, as it is
    # what the entries are checked against.
    given = ui.env_scope.narrowed([GrantLayer(tuple(entries), source="grant")])

    async def rights(scope: Scope, kind: GrantKind, item_id: int) -> Rights | None:
        try:
            item = {} if kind in ("book", "shelf") else await reader(kind, item_id)
        except BookStackNotFound:
            return None
        return await rights_on(scope, kind, item_id, item)

    async def grantable(kind: GrantKind, item_id: int) -> Rights | None:
        nonlocal picker
        if picker is None:
            picker = await picker_scope(ui.env_scope, ui.store, signed.user)
        return await rights(picker, kind, item_id)

    async def granted(kind: GrantKind, item_id: int) -> Rights | None:
        return await rights(given, kind, item_id)

    try:
        problems = await check_entries_within(grant.entries, entries, grantable, granted)
    except _TooManyReads:
        return await _editor(ui, signed, grant, messages=[TOO_MANY_READS])
    except BookStackError:
        return await _editor(ui, signed, grant, messages=[UNREADABLE])
    if problems:
        return await _editor(ui, signed, grant, messages=["Nothing was saved.", *problems])
    keys = {entry_key(entry.kind, entry.id) for entry in entries}
    labels = {key: label for key, label in grant.labels.items() if key in keys}
    return await _set_entries(ui, signed, grant, entries, labels)


async def _token(ui: Ui, request: Request, signed: Signed, *, rotate: bool) -> Response:
    grant = await _grant(ui, request, signed)
    if grant.revoked_at is not None:
        return await _editor(ui, signed, grant, messages=[REVOKED])
    if _form_version(signed) != grant.version:
        return await _editor(ui, signed, grant, messages=[TOKEN_STALE])
    now = ui.store.now()
    draft = grant.state(now) == "draft"
    if rotate and draft:
        return await _editor(
            ui, signed, grant, messages=["This grant has no token yet: issue one first."]
        )
    if not rotate and not draft:
        message = "This grant already has a token: rotate it to get a new one."
        return await _editor(ui, signed, grant, messages=[message])
    days_text = signed.form.get("days", "")
    if days_text not in {str(days) for days in TOKEN_LIFETIMES_DAYS}:
        choices = ", ".join(str(days) for days in TOKEN_LIFETIMES_DAYS)
        return await _editor(ui, signed, grant, messages=[f"Choose a lifetime of {choices} days."])
    if not any(entry.rights for entry in grant.entries):
        message = (
            "Give at least one item a right before issuing a token: a grant that only hides "
            "items gives nothing."
        )
        return await _editor(ui, signed, grant, messages=[message])
    token = new_grant_token()
    expires_at = now + int(days_text) * 86400
    try:
        await ui.store.issue_token(
            grant.id, token_hash(token), expires_at=expires_at, version=grant.version
        )
    except GrantChanged:
        return await _reload(ui, signed, grant, TOKEN_STALE)
    except StoreError:  # revoked meanwhile
        return await _reload(ui, signed, grant, REVOKED)
    action = "grant_rotated" if rotate else "grant_issued"
    await ui.store.audit(signed.user.id, action, f"grant:{grant.id}", _detail(grant.entries))
    public = (ui.settings.public_url or "").rstrip("/")
    # 200 with the token in the body, never a redirect: shown this once (`run` sends
    # `Cache-Control: no-store`), never stored nor logged.
    return render(
        ui,
        "token.html",
        signed=signed,
        title="Your grant token",
        grant=grant,
        token=token,
        expires_at=expires_at,
        rotated=rotate,
        mcp_url=f"{public}/mcp",
    )


async def _revoke(ui: Ui, request: Request, signed: Signed) -> Response:
    grant = await _grant(ui, request, signed, admin_too=True)
    if await ui.store.revoke_grant(grant.id, by=signed.user.id):
        await ui.store.audit(signed.user.id, "grant_revoked", f"grant:{grant.id}")
    if grant.owner_id != signed.user.id:
        return redirect(GRANTS_PATH)  # an admin's; the editor would be 404 for them
    return redirect(_grant_path(grant.id))


def routes(ui: Ui) -> list[tuple[str, list[str], Endpoint]]:
    async def grants(request: Request, signed: Signed) -> Response:
        if request.method == "POST":
            return await _create(ui, request, signed)
        return await _list(ui, signed)

    async def editor(request: Request, signed: Signed) -> Response:
        return await _editor(ui, signed, await _grant(ui, request, signed))

    async def add(request: Request, signed: Signed) -> Response:
        return await _add(ui, request, signed)

    async def save(request: Request, signed: Signed) -> Response:
        return await _save(ui, request, signed)

    async def issue(request: Request, signed: Signed) -> Response:
        return await _token(ui, request, signed, rotate=False)

    async def rotate(request: Request, signed: Signed) -> Response:
        return await _token(ui, request, signed, rotate=True)

    async def revoke(request: Request, signed: Signed) -> Response:
        return await _revoke(ui, request, signed)

    one = f"{GRANTS_PATH}/{{grant_id}}"
    return [
        (GRANTS_PATH, ["GET"], guarded(ui, grants, action="grants")),
        (GRANTS_PATH, ["POST"], guarded(ui, grants, action="grant_create")),
        (one, ["GET"], guarded(ui, editor, action="grant")),
        (f"{one}/add", ["POST"], guarded(ui, add, action="grant_add")),
        (f"{one}/entries", ["POST"], guarded(ui, save, action="grant_entries")),
        (f"{one}/issue", ["POST"], guarded(ui, issue, action="grant_issue")),
        (f"{one}/rotate", ["POST"], guarded(ui, rotate, action="grant_rotate")),
        (f"{one}/revoke", ["POST"], guarded(ui, revoke, action="grant_revoke")),
    ]
