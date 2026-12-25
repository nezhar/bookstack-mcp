"""The admin pages: users (create, disable, enable, role, password reset), a user's allowance,
every user's grants, and the audit log. Every route is `guarded(role="admin")`: the role is
read from the store on each request, so a demoted admin loses them at once.

- The store enforces the rules that keep the UI usable: the last enabled admin cannot be
  disabled or demoted (`LastAdmin`, checked in the change's transaction). On top of that an
  admin cannot disable, demote or reset themselves here, so no click locks them out; another
  admin, or `bookstack-mcp admin`, can.
- A one-time password (new user, reset) is shown once, in the answer to the POST that made it
  (`no-store`), never in a URL, a log line or an audit row; only its hash is stored.
- The allowance editor is the grant editor's entry logic (`ui.entries`) on the allowance,
  within the admin's picker scope (the env grant), versioned like a grant.
- Every change is audited in the same transaction as the change itself, by ids, entries, a
  role or a count: never a user name, password or item name. That transaction also checks
  again that the acting admin is still an enabled admin (`NotAdmin`, a 403 page through
  `security.run`): the role `guarded` read may be stale by then, as an argon2 hash runs in
  between. User names are untrusted (the store may hold names from
  older rules): templates escape them.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import Response

from bookstack_mcp.accounts.grants import GRANT_KINDS, MAX_ENTRIES, EntryEdit, entry_key
from bookstack_mcp.accounts.passwords import (
    PasswordProblem,
    check_username,
    generate_initial_password,
    hash_password,
)
from bookstack_mcp.accounts.store import (
    Allowance,
    AllowanceChanged,
    LastAdmin,
    LimitReached,
    Role,
    StoreError,
    User,
)
from bookstack_mcp.client import BookStackError, BookStackNotFound
from bookstack_mcp.config import GrantEntry
from bookstack_mcp.scope import Scope
from bookstack_mcp.ui.entries import (
    KIND_NAMES,
    NOT_GRANTABLE,
    TOO_MANY_READS,
    UNREADABLE,
    back_query,
    browse_level,
    entry_problems,
    entry_rows,
    form_kind,
    form_version,
    query_level,
    reads_for,
)
from bookstack_mcp.ui.grant_views import ALL_GRANTS_PATH
from bookstack_mcp.ui.security import (
    Endpoint,
    Signed,
    guarded,
    parse_id,
    redirect,
    render,
)
from bookstack_mcp.ui.tree import TooManyReads, TreeLevel, resolve_item

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from bookstack_mcp.ui.app import Ui

__all__ = ["AUDIT_PAGE", "USERS_PATH", "routes"]

USERS_PATH = "/admin/users"
AUDIT_PATH = "/admin/audit"
AUDIT_PAGE = 100
_AUDIT_OFFSET_MAX = 10_000_000
_ROLES: tuple[Role, ...] = ("admin", "user")

YOURSELF = (
    "You cannot disable, demote or reset yourself here: another admin can, or use "
    '"Change password" for your own password.'
)
LAST_ADMIN = (
    "The last enabled admin cannot be disabled or demoted: make another user an admin first."
)
ADMIN_ALLOWANCE = "Admins have no allowance: they may grant whatever the server allows."
ALLOWANCE_CHANGED = (
    "The allowance changed meanwhile (in another tab or window): nothing was saved. "
    "Check it below and try again."
)
ALLOWANCE_FULL = f"An allowance holds at most {MAX_ENTRIES} items: remove one first."


async def _target(ui: Ui, request: Request) -> User:
    """The user the path names; 404 when there is none."""
    user_id = parse_id(str(request.path_params.get("user_id", "")))
    user = await ui.store.user(user_id)
    if user is None:
        raise HTTPException(404)
    return user


# users


async def _users(ui: Ui, signed: Signed, *, message: str | None = None, name: str = "") -> Response:
    return render(
        ui,
        "users.html",
        signed=signed,
        title="Users",
        users=await ui.store.users(),
        message=message,
        typed_name=name,
    )


def _one_time(ui: Ui, signed: Signed, target: User, password: str, *, created: bool) -> Response:
    """The page showing a one-time password: only in this answer (`run` sends `no-store`)."""
    return render(
        ui,
        "user_created.html",
        signed=signed,
        title="User created" if created else "Password reset",
        target=target,
        password=password,
        created=created,
    )


async def _create(ui: Ui, signed: Signed) -> Response:
    typed = signed.form.get("username", "")
    role = signed.form.get("role", "")
    try:
        name = check_username(typed)
    except PasswordProblem as problem:
        return await _users(ui, signed, message=f"{str(problem).capitalize()}.", name=typed[:64])
    if role not in _ROLES:
        return await _users(ui, signed, message="Choose the role admin or user.", name=name)
    password = generate_initial_password()
    try:
        created = await ui.store.create_user(
            name,
            await hash_password(password),
            role="admin" if role == "admin" else "user",
            must_change_password=True,
            audited_by=(signed.user.id, role),
        )
    except StoreError as error:
        if "taken" not in str(error):
            raise
        return await _users(ui, signed, message="That user name is taken.", name=name)
    return _one_time(ui, signed, created, password, created=True)


async def _change(ui: Ui, request: Request, signed: Signed, verb: str) -> Response:
    target = await _target(ui, request)
    me = signed.user
    role: Role = "user"
    if verb == "role":
        typed = signed.form.get("role", "")
        if typed not in _ROLES:
            raise HTTPException(400)
        role = "admin" if typed == "admin" else "user"
    if target.id == me.id and verb in ("disable", "role", "reset-password"):
        return await _users(ui, signed, message=YOURSELF)
    try:
        match verb:
            case "disable":
                await ui.store.disable_user(target.id, by=me.id)
            case "enable":
                await ui.store.enable_user(target.id, by=me.id)
            case "role":
                await ui.store.set_role(target.id, role, by=me.id)
            case _:
                password = generate_initial_password()
                await ui.store.reset_password(
                    target.id, await hash_password(password), by=me.id, must_change_password=True
                )
                return _one_time(ui, signed, target, password, created=False)
    except LastAdmin:
        return await _users(ui, signed, message=LAST_ADMIN)
    return redirect(USERS_PATH)


# allowances


def _allowance_path(user_id: int) -> str:
    return f"{USERS_PATH}/{user_id}/allowance"


async def _allowance_page(
    ui: Ui,
    signed: Signed,
    target: User,
    *,
    messages: Sequence[str] = (),
    browse: dict[str, int] | None = None,
) -> Response:
    record = await ui.store.allowance_record(target.id)
    level: TreeLevel | None = None
    browse_message: str | None = None
    if browse is not None and target.role == "user":
        level, browse_message = await browse_level(ui, signed.user.id, ui.env_scope, browse)
    return render(
        ui,
        "allowance.html",
        signed=signed,
        title=f"Allowance of {target.username}",
        target=target,
        entries=entry_rows(record.entries, record.labels),
        kinds=[(kind, KIND_NAMES[kind]) for kind in GRANT_KINDS],
        max_entries=MAX_ENTRIES,
        messages=list(messages),
        level=level,
        browse_message=browse_message,
        added={entry_key(entry.kind, entry.id) for entry in record.entries},
        editor_path=_allowance_path(target.id),
        editor_version=record.version,
    )


async def _editable(ui: Ui, request: Request, signed: Signed) -> tuple[User, Allowance] | Response:
    """The user and allowance an allowance POST changes, or the page saying why it cannot:
    an admin's (they have none) or one changed since the form was made."""
    target = await _target(ui, request)
    if target.role == "admin":
        return await _allowance_page(ui, signed, target, messages=[ADMIN_ALLOWANCE])
    record = await ui.store.allowance_record(target.id)
    if form_version(signed, zero=True) != record.version:
        return await _allowance_page(ui, signed, target, messages=[ALLOWANCE_CHANGED])
    return target, record


async def _set_allowance(
    ui: Ui,
    signed: Signed,
    target: User,
    record: Allowance,
    entries: Sequence[GrantEntry],
    labels: Mapping[str, str],
    *,
    back: str = "",
) -> Response:
    try:
        await ui.store.set_allowance(
            target.id, entries, labels, by=signed.user.id, version=record.version
        )
    except AllowanceChanged:
        return await _allowance_page(ui, signed, target, messages=[ALLOWANCE_CHANGED])
    except LimitReached:
        return await _allowance_page(ui, signed, target, messages=[ALLOWANCE_FULL])
    return redirect(_allowance_path(target.id) + back)


async def _allowance_add(ui: Ui, request: Request, signed: Signed) -> Response:
    found = await _editable(ui, request, signed)
    if isinstance(found, Response):
        return found
    target, record = found
    kind = form_kind(signed)
    item_id = parse_id(signed.form.get("id", ""))
    if any(entry.kind == kind and entry.id == item_id for entry in record.entries):
        message = "That item is already in the allowance: change its rights in the table."
        return await _allowance_page(ui, signed, target, messages=[message])
    if len(record.entries) >= MAX_ENTRIES:
        return await _allowance_page(ui, signed, target, messages=[ALLOWANCE_FULL])
    reader = reads_for(ui, signed.user.id)
    try:
        label, _rights = await resolve_item(ui.client, ui.env_scope, kind, item_id, read=reader)
    except BookStackNotFound:
        return await _allowance_page(ui, signed, target, messages=[NOT_GRANTABLE])
    except TooManyReads:
        return await _allowance_page(ui, signed, target, messages=[TOO_MANY_READS])
    except BookStackError:
        return await _allowance_page(ui, signed, target, messages=[UNREADABLE])
    entry = GrantEntry(kind=kind, id=item_id, rights=frozenset({"r"}))
    labels = {**record.labels, entry_key(kind, item_id): label}
    entries = (*record.entries, entry)
    return await _set_allowance(
        ui, signed, target, record, entries, labels, back=back_query(signed)
    )


async def _allowance_save(ui: Ui, request: Request, signed: Signed) -> Response:
    found = await _editable(ui, request, signed)
    if isinstance(found, Response):
        return found
    target, record = found
    try:
        entries = EntryEdit(signed.form).apply(record.entries)
    except ValueError as problem:
        message = f"The rights could not be saved: {problem}."
        return await _allowance_page(ui, signed, target, messages=[message])
    if tuple(entries) == record.entries:
        return redirect(_allowance_path(target.id))

    async def picker() -> Scope:
        return ui.env_scope

    try:
        problems = await entry_problems(
            ui, signed.user.id, picker, record.entries, entries, source="allowance"
        )
    except TooManyReads:
        return await _allowance_page(ui, signed, target, messages=[TOO_MANY_READS])
    except BookStackError:
        return await _allowance_page(ui, signed, target, messages=[UNREADABLE])
    if problems:
        return await _allowance_page(ui, signed, target, messages=["Nothing was saved.", *problems])
    keys = {entry_key(entry.kind, entry.id) for entry in entries}
    labels = {key: label for key, label in record.labels.items() if key in keys}
    return await _set_allowance(ui, signed, target, record, entries, labels)


# all grants and the audit log


async def _all_grants(ui: Ui, signed: Signed) -> Response:
    now = ui.store.now()
    names = {user.id: user.username for user in await ui.store.users()}
    connected = await ui.connections.counts() if ui.oauth else {}
    rows = [
        {
            "id": grant.id,
            "owner": names.get(grant.owner_id, f"user {grant.owner_id}"),
            "own": grant.owner_id == signed.user.id,
            "name": grant.name,
            "state": grant.state(now),
            "expires_at": grant.expires_at,
            "last_used_at": grant.last_used_at,
            "clients": connected.get(grant.id, 0),
        }
        for grant in reversed(await ui.store.all_grants())
    ]
    return render(
        ui, "all_grants.html", signed=signed, title="All grants", grants=rows, oauth=ui.oauth
    )


def _audit_offset(request: Request) -> int:
    """The `offset` query parameter: 0 to `_AUDIT_OFFSET_MAX`, once at most; else 400."""
    params = request.query_params
    if set(params) - {"offset"} or len(params.getlist("offset")) > 1:
        raise HTTPException(400)
    text = params.get("offset", "0")
    offset = 0 if text == "0" else parse_id(text)
    if offset > _AUDIT_OFFSET_MAX:
        raise HTTPException(400)
    return offset


async def _audit(ui: Ui, request: Request, signed: Signed) -> Response:
    offset = _audit_offset(request)
    rows = await ui.store.audit_rows(offset=offset, count=AUDIT_PAGE + 1)
    return render(
        ui,
        "audit.html",
        signed=signed,
        title="Audit log",
        rows=rows[:AUDIT_PAGE],
        page_size=AUDIT_PAGE,
        previous=max(offset - AUDIT_PAGE, 0) if offset else None,
        next=offset + AUDIT_PAGE if len(rows) > AUDIT_PAGE else None,
    )


def routes(ui: Ui) -> list[tuple[str, list[str], Endpoint]]:
    async def users(request: Request, signed: Signed) -> Response:
        if request.method == "POST":
            return await _create(ui, signed)
        return await _users(ui, signed)

    def change(verb: str) -> Endpoint:
        async def view(request: Request, signed: Signed) -> Response:
            return await _change(ui, request, signed, verb)

        action = "user_" + verb.replace("-", "_")
        return guarded(ui, view, action=action, role="admin")

    async def allowance(request: Request, signed: Signed) -> Response:
        target = await _target(ui, request)
        return await _allowance_page(ui, signed, target, browse=query_level(request))

    async def allowance_add(request: Request, signed: Signed) -> Response:
        return await _allowance_add(ui, request, signed)

    async def allowance_save(request: Request, signed: Signed) -> Response:
        return await _allowance_save(ui, request, signed)

    async def all_grants(request: Request, signed: Signed) -> Response:
        return await _all_grants(ui, signed)

    async def audit(request: Request, signed: Signed) -> Response:
        return await _audit(ui, request, signed)

    one = f"{USERS_PATH}/{{user_id}}"
    return [
        (USERS_PATH, ["GET"], guarded(ui, users, action="users", role="admin")),
        (USERS_PATH, ["POST"], guarded(ui, users, action="user_create", role="admin")),
        *(
            (f"{one}/{verb}", ["POST"], change(verb))
            for verb in ("disable", "enable", "role", "reset-password")
        ),
        (f"{one}/allowance", ["GET"], guarded(ui, allowance, action="allowance", role="admin")),
        (
            f"{one}/allowance/add",
            ["POST"],
            guarded(ui, allowance_add, action="allowance_add", role="admin"),
        ),
        (
            f"{one}/allowance/entries",
            ["POST"],
            guarded(ui, allowance_save, action="allowance_entries", role="admin"),
        ),
        (ALL_GRANTS_PATH, ["GET"], guarded(ui, all_grants, action="all_grants", role="admin")),
        (AUDIT_PATH, ["GET"], guarded(ui, audit, action="audit", role="admin")),
    ]
