# AGENTS.md

Shared context for everyone working on this repository, human or agent. Read it before starting a task.

## What this is

An MCP server for a self-hosted [BookStack](https://www.bookstackapp.com/), built on FastMCP 4 and Python 3.12. Tools are thin wrappers; the logic lives in `client/`, `editing/` and `content/`.

## Layout

All code lives under `src/bookstack_mcp/`:

- `server.py` builds the FastMCP app: toolsets, read-only mode, grant, version gating.
- `config.py` reads settings from environment variables, and from the file `BOOKSTACK_MCP_ENV_FILE` names, if set (see `.env.example`); never from a `.env` file on its own.
- `scope.py` enforces the grant (`BOOKSTACK_MCP_GRANT`, or its shorthand `BOOKSTACK_MCP_SCOPE`):
  which shelves, books, chapters and pages the server may read, create in, update or delete.
  `ShelfIndex` there caches the books on the grant's shelves (`SHELF_REFRESH_S`, `SHELF_RETRY_S`).
- `logs.py` writes JSON logs to stderr.
- `http_transport.py` serves the tools over streamable HTTP (`BOOKSTACK_MCP_TRANSPORT=http`): an OAuth resource server (`build_auth`): without `BOOKSTACK_MCP_OAUTH_ISSUER` on the tokens of the built-in OAuth server, with it on Keycloak's access tokens (`AccessTokenVerifier`), and on grant tokens whenever `BOOKSTACK_MCP_DB_PATH` gives it the accounts store (`build_auth(..., store=...)`), Host and Origin checks (`http_options`) and `GET /health` (`Health`).
- `oauth.py` is the built-in OAuth server's protocol side: metadata, `/oauth/register`, `/oauth/token`, `/oauth/revoke` (`add_oauth_routes`, added by `__main__.serve` without an issuer) and the checks of a sign-in request (`parse_authorize`, `redirect_allowed`). Its state is in `accounts/connections.py` (`Connections`: registered clients, codes, connections of a client to a grant, access and refresh tokens, all as SHA-256), its consent page in `ui/authorize_views.py` (`/admin/authorize`, under `/admin` since the session cookie is `SameSite=Strict` on that path). A connection's request resolves like a grant token's (`ActiveGrant` with a `connection_id`).
- `accounts/` holds the accounts store (`store.py`: users, allowances, grants, sessions, audit; every admin change to a user or an allowance, and an admin's revoke of another user's grant, checks again in its transaction that the actor is still an enabled admin (`NotAdmin`, which `ui.security.run` answers with 403; `by=None` is the CLI) and writes its audit row there; so do a grant's create, entries update, issue, rotate and revoke, through the `audited` and `audited_by` arguments, so no change lacks its row), passwords, the `admin` commands, grant tokens (`tokens.py`: `bsmcp_gt_` tokens, kept as their SHA-256; `GrantTokenVerifier` checks one against the store on every request and passes any other token to the Keycloak verifier, if there is one; `request_grant()` gives the request's `ActiveGrant`), `grants.py` (`layers_for`: the layers a grant token's request resolves over; `picker_scope`, what a user may grant: the env grant narrowed to their allowance, the env grant alone for an admin; `check_grant_name`, `EntryEdit`, `check_entries_within` and the limits `MAX_ENTRIES`, `MAX_OPEN_GRANTS`, `TOKEN_LIFETIMES_DAYS`) and `throttle.py` (`LoginThrottle`: the web UI's sign-in limits, in memory; `reserve` an attempt before checking a password, `release` it on success; `ReadLimit`: the grant pages' BookStack reads per user).
- `ui/` is the web UI under `/admin`, served only over HTTP with `BOOKSTACK_MCP_DB_PATH` (`__main__.serve` calls `add_ui_routes`): `app.py` (`Ui`, `make_templates`, `add_ui_routes`: FastMCP custom routes on the HTTP app, behind its Host and Origin checks, a catch-all 404 for other `/admin` paths last), `security.py` (`SECURITY_HEADERS`, cookies, `check_origin`, `read_form`, `parse_id`, `same_token`; `run` wraps every view with the headers, error pages and one log line, `guarded` adds the session, forced password change, role and the Origin and CSRF checks of every POST; the `UiHeaders` middleware, which `http_options` adds with the store, puts the headers on every other `/admin` response too; `Referrer-Policy` stays `same-origin`, since under `no-referrer` browsers send `Origin: null` on the UI's own posts), `sessions.py` (the `bsmcp_session` cookie, only its SHA-256 in the store), `auth_views.py` (sign-in, sign-out, password change, stylesheet), `grant_views.py` (a user's own grants under `/admin/grants`: list, draft, add by id, rights, issue, rotate, revoke; another user's grant id answers 404, an admin may revoke any; a token only in the answer to the POST issuing it), `admin_views.py` (admin only, `guarded(role="admin")`: users under `/admin/users` (create with a one-time password shown once, disable, enable, role, reset password; nobody disables, demotes or resets themselves there, and the store refuses to disable or demote the last enabled admin, `LastAdmin`), a user's allowance editor (`/admin/users/{id}/allowance`, within the env grant, versioned like a grant: `AllowanceChanged`; admins have none), `/admin/all-grants` (revoke any, edit only one's own) and `/admin/audit` (100 rows a page, newest first)), `entries.py` (what the grant and allowance editors share: the picker level or search a query names, `picker_view` for both panels, and the return query, the entries table's rows, `entry_problems` around `check_entries_within`, the form's kind and version), `tree.py` (`read_item`, `rights_on`, `resolve_item`: an item's name and rights through the picker scope, missing and hidden alike `BookStackNotFound`; `tree_level`: the editor's picker, one level per page (`?browse=1`, `?shelf=`, `?book=`, `?chapter=`, rendered by `templates/_browse.html`, which with `templates/_entries.html` serves both editors through `editor_path` and `editor_version`), rows the picker scope cannot read dropped unnamed; under a grant the library pages over the rows kept (bounded scan, `SCAN_REQUESTS`), never over BookStack's lists; a hidden book opened only for item entries and then under its id; the grant pages' reads, lists included, go through a per-request `Reads` counted against `Ui.reads`, a `ReadLimit` per user); `search.py` (`parse_search`, `search_items`: the editors' search, `?search=1&q=...`, `templates/_search.html`: reads each ticked type's BookStack list filtered by name, bounded by `SCAN_REQUESTS`, keeps the rows the picker scope can read, and sorts, counts and pages those itself, since BookStack sorts by one field; a readable row's hidden book stays unnamed); a grant's `version` rises with every change and each editor form carries it, so the store refuses an edit, issue or rotate made from an older page (`GrantChanged`); the store also enforces `MAX_ENTRIES` and `MAX_OPEN_GRANTS` in the write's transaction (`LimitReached`), `templates/` (Jinja2, autoescaped, `StrictUndefined`; never `|safe`, `Markup`, script, inline style or event handlers: `tests/unit/test_templates.py` fails on them) and `static/ui.css`. The UI authenticates by its cookie alone, never by a bearer token, and `/mcp` never by the cookie.
- `client/` is the async BookStack API client on httpx2: auth, errors, retries, rate limit.
  `client/endpoints.py` lists every endpoint the server calls and the fields it sends.
- `tools/` holds one module per tool, named after it (`search.py`, `read_page.py`, `edit_page.py`, ...); the toolset comes from the `@tool(...)` decorator, not the module. Related tools may share a module. `tools/_base.py` has the `@tool` decorator, `Deps` and the error mapping; `tools/page_write.py` is the shared verified write path for page edits (stale check, shrink guard, write, re-read, verify). See "Writing a tool" below.
- `editing/` holds pure functions for page source, outline, grep, find-and-replace, append and verification.
- `content/` builds the markdown view (`markdown_view.py`) and chunks (`chunk.py`), tells whether stored page content may hold a page include (`includes.py`), and finds the stored images HTML refers to (`images.py`).
- `fetch/guarded.py` is the SSRF-guarded URL fetcher (`fetch_image`); see "Fetching URLs" below.
- `resources.py` holds the MCP resources (`bookstack://page/{page_id}`, `bookstack://book/{book_id}`, `bookstack://instance`), `prompts.py` the MCP prompts; `build_server` registers both.

Outside the package: `scripts/gen_tool_docs.py` generates `docs/tools.md`, the tool reference,
from the server itself.
`Dockerfile` builds the HTTP transport's image (non-root, read-only root filesystem);
`deploy/` holds an example compose file that runs it behind Caddy.
`styles/` holds the web UI's stylesheet source (`ui.css`, Tailwind CSS 4) and its build, the only
use of Node here; the package ships only the compiled `src/bookstack_mcp/ui/static/ui.css`.

Tests:

- `tests/unit/` for pure logic.
- `tests/protocol/` drives the server through the FastMCP in-memory client.
- `tests/integration/` runs against a real BookStack in Docker.
  The `bookstack` fixture starts `tests/integration/compose.yml` (project `bsmcp-it`, port 6875) and provisions admin and viewer API tokens. `bookstack` and `admin_client` are in `tests/conftest.py`, shared with `tests/contract/`; `viewer_client`, `sandbox_book`, `tinker` and the helpers are in `tests/integration/conftest.py`. The stack keeps running between sessions; `BSMCP_IT_DOWN=1` removes it afterwards.
- Accounts and web UI: `tests/unit/` covers the store, passwords, throttle, tokens, templates and the admin commands; `tests/protocol/test_oauth.py` (the built-in sign-in end to end), `test_grant_tokens.py`, `test_ui_auth.py`, `test_ui_grants.py`, `test_ui_admin.py` and `test_ui_tree.py` drive grant tokens and `/admin`. Fixtures in `tests/protocol/conftest.py`: `store` (a `Store` in `tmp_path` on the controllable `store_clock`) and `issue_grant` (`await issue_grant("book:1=r", allowance="book:1=rcu")` returns an issued token); `ui` (a signed-in-capable `UiClient` over the real routes) is in `tests/protocol/ui_helpers.py`. `tests/integration/test_accounts.py` covers the picker's reads and a grant token against a real BookStack.
- `tests/contract/` checks `client/endpoints.py` against the API docs of a real BookStack (`GET /api/docs.json`), on the same fixture.
- `tests/keycloak/` checks the HTTP transport's token checks against a real Keycloak (`RUN_KEYCLOAK=1`, with Keycloak on `localhost:8080` and the realms in `tests/keycloak/realms` imported; see the Keycloak job in `.github/workflows/integration.yml`). `tests/protocol/test_http.py` covers the same with tokens signed by a local key; `tests/protocol/http_helpers.py` holds its realm, token and request helpers, shared with `tests/protocol/test_grant_tokens.py` (grant tokens over HTTP, with the `store` and `issue_grant` fixtures of `tests/protocol/conftest.py`). `tests/protocol/ui_helpers.py` holds the `ui` fixture (the real HTTP app with the UI routes on httpx2's `ASGITransport`, `UiClient.login`, `.post` with the page's CSRF token) and `make_user`, used by `tests/protocol/test_ui_*.py`.
- `tests/image/` smoke-tests the Docker image as a running container, and `deploy/compose.yml` through its Caddy (`RUN_IMAGE=1`; see the image job in `.github/workflows/integration.yml`, which starts both with the BookStack fixture, the image also with the Keycloak test realm).

## Commands

```sh
uv sync                                         # install the package and dev tools
uv run ruff check .                             # lint
uv run ruff format .                            # format
uv run mypy                                     # type-check (strict)
uv run pytest tests/unit tests/protocol         # fast tests
RUN_INTEGRATION=1 uv run pytest tests/integration  # needs Docker; the fixture starts BookStack
RUN_INTEGRATION=1 uv run pytest tests/contract     # the endpoint registry against BookStack's API docs
uv run bookstack-mcp                            # run the server over stdio
BOOKSTACK_MCP_TRANSPORT=http uv run bookstack-mcp  # over HTTP; needs a public URL and the accounts store (README)
uv run bookstack-mcp check                      # test the configuration against BookStack
uv run python scripts/gen_tool_docs.py          # regenerate docs/tools.md
npm --prefix styles ci --ignore-scripts         # install Tailwind, once (needs Node)
npm --prefix styles run build                   # rebuild the web UI's stylesheet
docker build -t bookstack-mcp .                 # the HTTP transport's image (Dockerfile)
```

CI runs ruff, mypy, the unit and protocol tests, `pip-audit` and a TruffleHog secret scan on every pull request, and fails when `docs/tools.md` differs from what `scripts/gen_tool_docs.py` generates. The integration workflow runs the integration tests against every supported BookStack version, then the README's quick start (`bookstack-mcp check`) against the same instance, and the Keycloak tests against a Keycloak container; it also builds the Docker image and smoke-tests it against BookStack and Keycloak. The nightly workflow runs the contract and integration tests against every BookStack version in its matrix, and opens an issue when Docker Hub has a newer BookStack release.

## Conventions

- Async throughout.
- Tool inputs and results are pydantic models.
- Every tool has MCP annotations (read-only, destructive, idempotent).
- Never write to stdout: in stdio mode it carries only MCP messages. Log with `logging`, which goes to stderr.
- Never log page content, markdown, HTML, file data, tokens, secrets, passwords or query strings.
- Errors reach the model as FastMCP `ToolError`, stating what failed, BookStack's message, and how to fix it.
- After adding or changing a tool (name, docstring, inputs, toolset, annotations, `needs`), resource or prompt, run `uv run python scripts/gen_tool_docs.py` and commit `docs/tools.md`. Never edit that file by hand.
- Store access only through `Store` methods, with times from its clock (`Store.now`), never `time.time()` in a caller; the actor's rights are checked again inside the change's transaction.
- UI templates never use `|safe` or `Markup`, and every page goes through `ui.security.guarded` (or `run` for the public ones).
- Audit actions come from `AUDIT_ACTIONS`; a row's detail holds entries or roles only, never a name typed by a user, a password or a token.
- After changing a class in `ui/templates/` or `styles/ui.css`, run `npm --prefix styles run build` and commit `src/bookstack_mcp/ui/static/ui.css`; CI fails when it is stale. Never edit that file by hand. Shared macros (icons, notes, badges) are in `templates/_ui.html`. The UI's CSP allows no script, inline style or `data:` URL: use `popover` and `<details>` for interaction and inline SVG for icons.
- Every new setting goes into the README's configuration table and `.env.example`, with its default and meaning.

### Writing a tool

A tool is an async function in a `tools/` module, declared with `@tool(...)`. Nothing else
needs wiring: `build_server` finds every module-level tool in `bookstack_mcp.tools` and
registers it with its tags and annotations.

```python
from typing import Annotated

from pydantic import BaseModel, Field

from bookstack_mcp.client.endpoints import PAGES_UPDATE
from bookstack_mcp.config import Toolset
from bookstack_mcp.tools import CurrentDeps, Deps, tool


class PageSummary(BaseModel):
    id: int
    name: str
    url: str


@tool(Toolset.CORE, write=True, idempotent=True, needs={"changelog"})
async def rename_page(
    page_id: Annotated[int, Field(description="The page's id.", ge=1)],
    name: Annotated[str, Field(description="The new name.", min_length=1, max_length=255)],
    deps: Deps = CurrentDeps(),
) -> PageSummary:
    """Rename a page. The docstring is the tool description the model sees."""
    page = await deps.client.put_json(PAGES_UPDATE.path(page_id), {"name": name})
    return PageSummary(id=page["id"], name=page["name"], url=deps.links.page(page["id"]))
```

- `@tool(toolset, write=..., destructive=..., idempotent=..., open_world=..., needs=...)`:
  - the toolset gives the tool's toolset tag; `write=True` for anything that changes
    BookStack, `destructive=True` (implies `write`) for deletes (see "Writing a destructive
    tool" below).
  - Annotations follow: `readOnlyHint = not write`, `destructiveHint = destructive`,
    `idempotentHint = idempotent or not write`, `openWorldHint = open_world` (only for
    tools reaching beyond BookStack).
  - `needs` lists names of the yes-or-no `Features` fields (`client/version.py`); on an
    instance without them the tool is hidden and listed in one log line, at startup or when
    BookStack reports its version only after startup.
  - `instance_wide=True` for a tool working on the whole instance in a way the grant cannot
    narrow to its items (such as `list_tags`); it is hidden while a grant is set.
  - `hidden_by_shorthand=True` for a tool the `BOOKSTACK_MCP_SCOPE` shorthand must not
    enable although its modes hold the right (`create_book`: `c` on a shelf); it is hidden
    while the grant comes from that variable (`Scope.variable`), and the tool refuses such a
    call itself too.
  - `output=Model` for a tool that returns a FastMCP `ToolResult` to add content blocks
    (such as a file as an embedded resource): `Model` is its structured content, and its
    schema is advertised as the tool's output schema.
  - The function name is the tool name (override with `name=`); a docstring is required.
- Visibility, applied by `build_server` in this order: only the configured toolsets
  (`enable(tags=..., only=True)`), minus `write` in read-only mode, minus `destructive`
  unless deletes are possible (`Scope.grants_delete`: a grant entry with `d`, or
  `BOOKSTACK_MCP_ALLOW_DELETE=true` without a grant), minus `instance_wide` tools while a
  grant is set and the `write` tools that are not `destructive` when no grant entry holds `c`
  or `u` (`Scope.grants_write`; `book:5=rd` lists `delete_item` alone), minus
  `hidden_by_shorthand` tools under `BOOKSTACK_MCP_SCOPE`, minus tools the BookStack version
  cannot serve. The scope-dependent rules are one function, `server.scope_hidden(specs,
  scope)`: `build_server` applies it to the env grant, and the `GrantVisibility` middleware to
  the scope of a request with a grant token, hiding those tools from that request's
  `tools/list` (prompts too) and refusing a call of one as an unknown tool.
- Dependencies: add a `deps: Deps = CurrentDeps()` parameter. `Deps` has `client`
  (`BookStackClient`), `settings`, `system` (`SystemInfo` from startup, replaced when
  BookStack reports its version only after startup), `scope`, `features` and `links`. FastMCP
  hides the parameter from the schema. Never use module globals for these. Each call gets a
  snapshot taken as it starts (`Deps.snapshot`), so a call that spans that replacement works
  with one version throughout; pass the call's `deps` on to helpers. A request under a grant
  token gets `Deps.scope` narrowed per request in that snapshot (`tools._base.request_deps`:
  grant, issuer's allowance, env grant); tools, resources and prompts never read the store or
  the access token themselves, and nothing falls back to the env grant when that fails.
- Endpoints: build request paths from `client/endpoints.py` (`PAGES_READ.path(page_id)`).
  A new endpoint, or a new field sent to one, goes there first, with the `Features` flag
  a version needs for it: the protocol tests fail a request the registry does not list for
  the BookStack version under test, and the contract test checks the registry against
  BookStack's API docs.
- Grant: every tool that reads or changes shelves, books, chapters, pages or anything on
  them (comments, attachments, images, exports) checks `deps.scope` (`scope.Scope`) before
  it returns content or sends a write. The grant comes from `BOOKSTACK_MCP_GRANT` or its
  shorthand `BOOKSTACK_MCP_SCOPE` (never both; `Scope.variable` names the one in use, and
  error texts name it). Without either, `deps.scope.active` is false and every check passes
  without a request, except a delete check, which passes only with
  `BOOKSTACK_MCP_ALLOW_DELETE=true` outside read-only mode.
  - Rights are `r` (read), `c` (create inside), `u` (update) and `d` (delete); `c`, `u` and
    `d` imply `r`, an empty entry hides the item and whatever inside it has no more specific
    entry of its own (`book:5=,page:42=r` reads page 42), and `c` on a page is
    refused at startup. Entries are on shelves, books, chapters and pages; the modes of
    `BOOKSTACK_MCP_SCOPE`, `read`, `write` and `delete`, are `r`, `rcu` and `rcud` on shelves
    and books only. The most specific entry decides: page, then its chapter, then its book, then the union of
    the shelf entries the book is on. A shelf itself has only its own entry.
  - Layers: a `Scope` resolves over one or more `GrantLayer`s, each resolved on its own with
    the rule above; an item's rights are the intersection over the layers, and it is outside
    (looks missing) when any layer leaves it outside, so a carve-out in any layer hides it.
    `Scope(...)` holds the env grant, or without one the universal layer of the unscoped
    rights (`rcu`, plus `d` with `BOOKSTACK_MCP_ALLOW_DELETE=true`, only `r` in read-only
    mode): that layer is the ceiling. `scope.narrowed([grant, allowance])` gives a request's
    scope: always active, the same client, `ShelfIndex` and `variable` (so the
    `BOOKSTACK_MCP_SCOPE` shorthand still hides `create_book`), read-only mode applied to the
    new layers. Every check above goes through the intersection: reads, writes, `require_shelf`
    (`shelf_rights` without raising), lists (`book_rights_map()` returns `BookRights`, which
    carries each layer's map for `row_readable`), container deletes and chapter moves
    (`require_contents`: an item with an entry of its own or its chapter's in any layer is
    checked on its intersected rights; hidden in any layer counts as hidden), and `c` on a
    shelf for `create_book`. Moves and shelf joins may widen no layer, each judged on its own
    on fresh shelves. `grants_write` and `grants_delete` need every layer to hold the right
    somewhere; `has_item_entries` is true when any layer has chapter or page entries;
    `shelf_ids` is the union; `describe()` lists the first layer. A refusal names the outermost
    layer lacking the right (env, then allowance, then grant) and suggests an entry there
    only: the operator for the env grant (or deletes or read-only mode for the universal
    layer), an admin for the allowance, the grant's issuer for the grant. In a request's scope
    (`Scope.per_request`, a grant token's) an env-layer refusal says only that the server does
    not allow it: no setting, no operator, no entry. An inner layer's
    suggestion holds only rights the outer layers give, and a refused shelf join suggests
    pinning the book's current rights there; a book or shelf named outside a narrowed scope,
    and contents a layer hides, name the outermost layer leaving it out the same way (never
    the hidden item).
  - After reading a page or chapter, check the item: `await deps.scope.require_item("page",
    page, need=...)` (`via=` names the kind that should look missing, e.g. `"attachment"`),
    with `need="u"` before changing the item, `need="c"` before creating content in it, and
    `need="d"` before a delete (plus `fresh=True` before a real one, see "Writing a
    destructive tool"); `need` defaults to `"r"`. A yes-or-no read check is
    `await deps.scope.item_readable("page", page)`. With only an id,
    `await deps.scope.page(page_id, need=...)` or `deps.scope.chapter(...)` reads the item,
    checks it and returns it. For a book id the caller gave,
    `await deps.scope.require(book_id, need=...)` (books only: a page or chapter may have its
    own entry); for a shelf, `deps.scope.require_shelf(shelf_id, need=...)`. After changing a
    shelf, pass its re-read to `deps.scope.refresh_shelf(shelf_id, shelf)`; after deleting
    one, call `deps.scope.shelf_deleted(shelf_id)`.
  - Outside the grant an item looks missing: `require` and `require_item` raise the
    `BookStackNotFound` BookStack gives for a missing item of that kind, so the caller learns
    nothing about it. A write to an item lacking the right it needs, or to a book or shelf id
    the caller named outside the grant, raises `ScopeError`, which names the missing right and
    an entry that would give it; check before the first write request. So does a delete
    without `d`.
  - No write may widen what the grant allows on an item, judged on fresh shelf lists. A book
    joining a shelf entry gets that entry's rights: read the shelves again
    (`await deps.scope.refresh()`, once for all books), then check each with
    `await deps.scope.require_join(book_id, shelf_id)`; leaving needs only
    `require(book_id, need="u")`. A page or chapter moving gets the rights of its destination:
    `await deps.scope.require_move_item(kind, item, to_book=..., to_chapter=..., to_via=...)`
    (the item and, for a page, the target chapter as read) reads the shelves again, checks `u`
    on the item and `c` at the destination (the chapter, else the book) and refuses a move that
    would give the item rights it has not now, suggesting the item's own entry; nothing moves,
    so nothing is checked, when book and chapter stay the same. `to_via` applies to the
    destination: pass `to_via="chapter"` when a chapter named it, so that it looks missing
    outside the grant. A chapter moving to another book takes its pages along: then also call
    `await deps.scope.require_contents("chapter", chapter_id, pages, need="u")` with the pages
    of the chapter as read (see "Writing a destructive tool" for what it refuses). Creating content needs `c` only. `c` on a shelf lets `create_book`
    append its new book to that shelf; under `BOOKSTACK_MCP_GRANT` `create_book` needs a
    `shelf_id` (`update_item` on a shelf still needs `u`). Under `BOOKSTACK_MCP_SCOPE` it stays
    hidden (`hidden_by_shorthand`) and refuses a call: that variable never allowed creating
    books, and the `c` in its shelf modes is there for the shelf's books.
  - Lists: drop rows the grant hides and page what is left yourself. Take
    `await deps.scope.book_rights_map()` once per call, then keep a row when
    `deps.scope.row_readable(kind, row, books)` (a search hit:
    `deps.scope.search_hit_in_scope(hit, books)`); a page row without `chapter_id` is dropped
    while chapter entries exist, but not a search hit: BookStack's search leaves out null
    fields, so there it means a page at the top of its book. `await deps.scope.readable_books()` gives the readable book
    ids. `deps.scope.scan_list(...)` reads a list endpoint, bounded, and keeps matching rows.
    When a bound cuts the reading short (`ScanResult.complete` is false), say so in the
    answer's `notes`: how much was checked and how to narrow the request; never let a cut
    list look complete. Never return a count BookStack gives for a whole list or search
    (`total`) while a grant is set: it counts items outside the grant, and comparing it across
    two requests (another query, filter or `since`) tells what those items contain. Where
    every row is in the grant by construction (a search inside a readable book), skip the
    filtering and keep BookStack's own paging, but only while `deps.scope.has_item_entries` is
    false: a chapter or page entry can hide part of a book, or grant a page in a book the
    grant does not read. Where a missing id gives an empty list in BookStack, an id outside
    the grant does too.
  - A page or chapter granted by its own entry may sit in a book or chapter the grant hides:
    never return that parent's name or slug. A search hit's `book` and `chapter` are dropped
    then, a page's URL becomes its permanent link; a chapter's link comes from
    `tools._parents.chapter_url`, `None` when its book is hidden.
  - Never return rendered content while a grant is set: the `html` field of a page or a
    revision and the HTML, PDF and plain-text exports have page includes (`{{@id}}`,
    `{{@id#section}}`) resolved by BookStack as the API user, pages outside the grant included
    (up to three levels deep). So does a book's markdown export for the HTML pages at the
    book's top level. The stored source (`markdown`, `raw_html`) and the markdown export of a
    page or chapter keep include tags as written. A tool that must render refuses pages that
    may hold an include at all, as `export` does with `content/includes.py`: reading tags the
    way BookStack does (PHP `intval` ids, libxml2's parse, `<meta charset>`) is too easy to
    get wrong.
  - Content of several pages must show which pages it holds, so that one moved into the item
    and out again while BookStack makes it is caught: `export` checks the page and chapter ids
    in a chapter's or book's HTML export, and refuses its other formats while a grant is set.
    While chapter or page entries exist it also refuses a chapter or book export holding an
    item the grant hides (BookStack exports what the API user sees); the refusal names neither
    that item nor its id.
- Inputs: annotate parameters with `Annotated[..., Field(description=...)]`; return a pydantic
  model. Unknown extra arguments are dropped (and their names logged at DEBUG), not rejected.
- Errors: raise, don't catch. Every call is wrapped by `tools._base.tool_call`, which turns
  `BookStackError` (message, field errors, hint), `EditingError` and `InvalidChunkRequest`
  into a `ToolError`. For other expected failures raise `ToolError("what failed; how to fix
  it")` yourself. Anything else is masked as a generic error.
- Logging: `tool_call` logs one line per call (`tool`, `request_id`, `duration_ms`,
  `outcome`) and tags the client's request lines with the same `request_id`. Log extra
  context only with field names from `logs.ALLOWED_FIELDS`.
- Resources and prompts must carry a toolset tag too (`tags={"core"}`), or the toolset
  allowlist hides them. A resource reuses the tools' code (the page resource is
  `read_page.markdown_view`, the book resource `browse.browse_book`), so it applies the same
  grant checks; `resources.resource_call` maps its errors and logs it like `tool_call`.
  A prompt names only tools the server lists at render time (`list_tools`), and says what
  to do instead where a step needs a hidden one (write tools in read-only mode, `list_tags`
  under a grant, tools from toolsets that are off).

### Writing a destructive tool

A tool that deletes is declared with `destructive=True`, which hides it unless deletes are
possible; `delete_item` is the pattern.

- Dry run by default: `dry_run` defaults to true, and the tool deletes only when one call has
  `dry_run=false` and `confirm=true`; nothing checks that a dry run came first. Any other
  combination returns the dry run with a note saying how to delete. Declare both flags
  `StrictBool`, so a string such as `"false"` or a number is refused, not read as a boolean.
- The dry run reads the item and says what goes with it (BookStack deletes a book's or a
  chapter's contents with it, also those the API user cannot see), so the user can decide.
- Check the grant with `need="d"` for the dry run as well, so a refused delete shows at
  once. Outside the grant the item looks missing, as for reads: pass `via=<kind>` to
  `require` for a book named by id, and call `require_shelf(shelf_id)` before
  `require_shelf(shelf_id, need="d")` for a shelf.
- Before a real delete, add `fresh=True` to the `need="d"` check (`require`, `page`,
  `chapter`): a grant through a shelf may come from a book list minutes old, so `Scope` reads
  again the shelf entries with `d` holding the book. A page, chapter or book entry, or a
  shelf's own entry, decides without any list, so then nothing is read.
- Deleting a book or chapter also deletes what is inside: after the `need="d"` check on it,
  call `await deps.scope.require_contents(kind, item_id, contents, need="d")` with its
  chapters and pages (`type`, `id`, `book_id`, `chapter_id`), in the dry run too. It refuses
  when an item inside has its own (or its chapter's) entry without `d`, naming a visible
  one; an item the grant hides (empty rights) blocks the delete too, and the refusal names
  neither it nor its id. The dry run says BookStack deletes items the API user cannot see too.
- Say in the result how to undo it: deleted pages, chapters, books and shelves go to
  BookStack's recycle bin.

Protocol tests use `tests/protocol/conftest.py`: `make_server(tools=[...], **settings)` builds
a server with only the given tools around a real `BookStackClient` whose transport is the
`fake_bookstack` fixture, through `registry_check`: it fails the test when a request is
missing from `client/endpoints.py` (wrap the handler of a transport a test builds itself in
`RegistryCheck` too); `json_logs` captures the JSON log lines.

```python
from fastmcp import Client

from bookstack_mcp.tools.rename_page import rename_page


async def test_rename_page(make_server, fake_bookstack):
    fake_bookstack.add("PUT", "/api/pages/3", {"id": 3, "name": "New"})
    async with Client(make_server(tools=[rename_page])) as mcp:
        result = await mcp.call_tool("rename_page", {"page_id": 3, "name": "New"})
    assert result.structured_content["name"] == "New"


async def test_rename_page_hidden_when_read_only(make_server):
    async with Client(make_server(tools=[rename_page], read_only=True)) as mcp:
        assert "rename_page" not in {t.name for t in await mcp.list_tools()}
```

Use `raise_on_error=False` on `call_tool` to inspect an error result. These tests prove MCP
behaviour and error mapping only; what BookStack does is proven by integration tests.
Pass `grant="book:1=rcu,page:4="` or `scope="book:1=write"` (any settings field) to
`make_server` to test a tool under a grant; `tests/protocol/test_grant.py` and
`tests/protocol/test_scope.py` show the patterns.

### Fetching URLs

A tool that takes a URL to fetch (such as an image to upload) fetches it with
`fetch.guarded.fetch_image(url, max_bytes=...)` and nothing else: never hand a URL from the
model to httpx2 yourself.

- Call `require_url_fetch(deps.settings)` first: `BOOKSTACK_MCP_URL_FETCH=false` turns
  fetching off. Declare the tool with `open_world=True`.
- `FetchError` says why a URL was refused and reaches the model as a `ToolError` through
  `tool_call`; let it propagate. Never log the URL: its query string may hold a token.
- What `fetch_image` enforces, so tools need not: `http` or `https`, a host, port 80 or 443, no
  user name or password; every address the host resolves to is public (`public_address_problem`:
  `is_global`, and none of loopback, private, link-local, multicast, reserved, unspecified,
  `100.64.0.0/10`, `192.0.0.0/24`, `fc00::/7`, `fec0::/10`, `3fff::/20`, an IPv6 zone ID, nor an
  IPv6 address carrying an IPv4 one: IPv4-mapped, IPv4-compatible, 6to4, Teredo, local-use
  NAT64; the well-known NAT64 prefix `64:ff9b::/96` passes when its IPv4 address does, and a
  network-specific NAT64 prefix cannot be detected); the request goes to the checked address
  with the URL's host in the `Host` header and as the TLS server name (httpcore2's
  `sni_hostname` request extension), so a second lookup cannot redirect it; a new transport for
  every request and `Connection: close`, so no connection is reused; an address that does not
  connect within a bounded share of the time gives way to the next one; at most 3 redirects,
  each checked the same way, none from `https` to `http`; no proxy from the environment, no
  `.netrc`, no cookies; the body uncompressed, streamed into one buffer and refused past
  `max_bytes`; only JPEG, PNG, GIF, WebP and AVIF bodies by their magic bytes.
  `FetchedFile.filename` is the final URL's last path segment, with the type's extension in
  place of any other (BookStack refuses an image whose name has no image extension).
- The filename's stem is cut to 100 characters, but that does not bound the name BookStack
  stores: `ImageStorage::cleanImageFileName` runs it through `Str::slug`, which transliterates
  Cyrillic, CJK and other scripts into longer Latin text. A tool that uploads the file checks
  the length BookStack will store, or shortens the name itself, as `upload_image` does
  (`tools.images.upload_filename`). It counts from BookStack's own URL as `/api/system`
  reports it (`APP_URL`; `BOOKSTACK_URL` only when BookStack could not be read at startup),
  but image URLs start with BookStack's `STORAGE_URL`, or the S3 bucket's URL, when one is
  set; the server cannot see which.
- Never loosen a rule for one tool. Another kind of file needs its own magic-byte check in
  `fetch/`, behind the same address checks.
- Tests pass a fake `resolver` and `transport_factory` and never reach the network
  (`tests/unit/test_fetch_guarded.py`); `tests/unit/test_fetch_tls.py` checks the TLS
  pinning through httpx2's real transport against a local server.

### Commits

- Commit messages follow [Conventional Commits](https://www.conventionalcommits.org/) (`feat:`, `fix:`, `docs:`, `test:`, `chore:`); the release tooling reads them.
- A commit message is one subject line only: no body, no trailers.

## BookStack API rules

- The API is at `{BOOKSTACK_URL}/api`, with the header `Authorization: Token <token_id>:<token_secret>`.
- API errors come back as `{"error": {"message": ..., "code": ..., "validation": {field: [messages]}}}`. Parse defensively, since `error` can also be a plain string.
- A permission failure is a 403; an upload over PHP's post size limit is a 413.
- A 404 can also mean "exists, but this user may not see it".
- List endpoints take `count` (default 100, max 500), `offset`, `sort=field` or `sort=-field`, and `filter[field]=value` with operators `filter[field:eq|ne|gt|lt|gte|lte|like]`.
- Booleans in filters are sent as `1` or `0`. The string `true` silently matches the opposite.
- Name filters are exact; partial matches use `filter[name:like]=%term%`.
- Search (`/api/search`) pages with `page` and `count` (max 100) and takes no filters or sorting.
- Shelves live at `/api/shelves`, never `/api/bookshelves`.
- File uploads that update something go as multipart `POST` with the field `_method=PUT`, because PHP ignores form bodies on PUT.
- Page content: if `markdown` is non-empty the page is stored as markdown, so patch and write `markdown`. Otherwise patch `raw_html` and write `html`. Never write back the rendered `html`, which has page includes expanded.
- Page includes are resolved, as the API user, in the page's `html` field and in the HTML, PDF and plain-text exports. The markdown export of a page or chapter does not resolve them: it returns the stored markdown, or BookStack's conversion of the stored HTML. A book's markdown export does, for pages without markdown at the book's top level. Search previews come from the page's plain text, which leaves includes out.
- Every export needs the role permission "Export content" (`content-export`); without it the export endpoints answer 403. Exports are labelled `application/octet-stream` whatever their format.
- HTML and PDF exports embed every `<img>` whose URL maps into `uploads/images` as a data URL, whichever page the image belongs to (`ExportFormatter::containHtml`). The PDF engine (dompdf) then embeds any other image or CSS `url()` file under `public/`, resolving `.`, `..` and `//` itself, so `uploads/./images/...` reaches the same file; in a `content: url()` it decodes CSS escapes, twice over (`\\6f` becomes `o`), and drops one for a surrogate or past U+10FFFF. `GET /api/image-gallery?filter[path]=/uploads/images/...` gives an image's page (`uploaded_to`); the filter ignores letter case.
- An item that is missing or not visible gives a 404 whose message is `Page not found.` or `Shelf not found.` for pages and shelves, and `The requested resource could not be found.` for books and chapters (Eloquent's `ModelNotFoundException`). A search in a missing book or chapter, and a list filtered by a missing `book_id`, return no results instead. A search inside a book (26.09+) returns only that book's pages and chapters, one inside a chapter only its pages (`SearchRunner::searchBook`, `searchChapter`).
- A page's `editor` field only changes when the API user's role has the `editor-change` permission; otherwise a new page gets the instance's default editor. The 26.12 upgrade makes that default `wysiwyg2024` (the new WYSIWYG editor) on an instance with no pages and no editor setting, such as a fresh install; otherwise it stays `wysiwyg` unless an admin changed it.
- From BookStack 26.09, page create and update accept `changelog` (1 to 180 characters, the revision note), and `/api/search/book/{id}` and `/api/search/chapter/{id}` exist.
- A save raises a page's `revision_count` by one. From BookStack 26.12 revision numbers are unique per page: the upgrade renumbers old duplicates above the page's `revision_count`, and the page's next save raises the count past them (`Page::incrementRevisionCount`), by more than one.
- `DELETE /api/{pages,chapters,books,shelves}/{id}` answers 204 and moves the item to the recycle bin, a book or chapter with everything in it, also items the API user cannot see (`TrashCan::softDestroyBook`); a shelf goes alone, its books stay. Each needs the delete permission on the item. Deleted items answer 404 like missing ones. `GET /api/recycle-bin` lists the deletions (`deletable_type` `page`, `chapter`, `book` or `bookshelf`, and `deletable_id`) and needs the role permissions `settings-manage` and `restrictions-manage-all`. BookStack removes deletions older than `RECYCLE_BIN_LIFETIME` days (default 30; 0 removes them at once, -1 never) whenever something is deleted.
- From BookStack 26.12, `GET /api/revisions` lists page revisions (filter on `page_id` or `id`; `id`, `page_id`, `name`, `slug`, `book_slug`, `changelog`, `revision_number`, `created_at`, and `created_by` as a user id) and `GET /api/revisions/{id}` reads one by its id alone, whatever page it is on: `markdown` and `raw_html` as stored, `html` rendered with page includes resolved, `created_by` as a user (`id`, `name`, `slug`). Both need the role permission `revision-view-all` (added in 26.05, which gave it to every role that could view pages then; a role created since needs it set) and view permission on the page. Revisions have no `type` from 26.12: update drafts moved to their own table.
- From BookStack 26.12, API responses carry a `Content-Security-Policy` header, and deleting an attachment or updating or deleting an image also needs update permission on its page.
- Markdown tables end differently by BookStack version (its league/commonmark): up to 26.09.2 any line with a pipe is a row, a heading line included; from 26.09.3 a line out of the list items and block quotes holding the table ends it, and a lone tag there opens an HTML block; from 26.12 a line that starts a block ends it, pipe or not (`# B | C` is a heading). Before 26.09 a table's header may have fewer cells than its delimiter row but needs a pipe in its paragraph. Before 26.09 raw HTML in a line of text, such as a heading's, names its tag and attributes in lower case only (`<B>` is text). Before 26.09.3 a list item with one character after its marker has its content one column past the marker (`-  x`). From 26.09.3 a link reference definition's title in parentheses may not hold an unescaped `(`. From 26.12 an ordered item numbered `01.` may also interrupt a paragraph, as `1.` may, text after a definition's destination that starts no title voids the definition, and a paragraph of definitions only keeps the same items from interrupting it as one with content. From 26.12 a numeric character reference may stand for any character up to U+10FFFF (`&#x30000;`); before, one past U+2FFFF stands for U+FFFD, one for a surrogate shows nothing, and a decimal one of more than one zero (`&#00;`) stands for NUL, which libxml2 reads as a space. Before 26.12 PHP's regex engine gives up on a definition's title of 6,144 bytes or more on a line, or a destination in angle brackets of 8,192 or more, and the definition ends there (measured with PCRE's JIT; without it PHP reads longer ones). `Features.markdown` (`editing.outline.MarkdownRules`) holds the version's rules for the outline and for append's separator.
- The default API rate limit is 180 requests per minute per user (`API_REQUESTS_PER_MIN`).
- A page's permanent link is `{base_url}/link/{page_id}`.
- Comments (`/api/comments`, 25.11+) have a page-wide `id` and a `local_id` numbering them on their page; `reply_to` and `parent_id` take the parent's `local_id`, and an unknown `reply_to` silently starts a new thread. `GET /api/pages/{id}` lists the page's comments as `active` and `archived` trees. Only top-level comments can be archived. `content_ref` is stored only when it matches `^bkmrk-(.*?):\d+:(\d*-\d*)?$`; `content/anchor.py` describes the format.
- Images may be JPEG, PNG, GIF, WebP or AVIF (and APNG from 26.12), up to `FILE_UPLOAD_SIZE_LIMIT` MB (default 50).
- The image gallery (`/api/image-gallery`) lists and reads only `gallery` and `drawio` images whose page (`uploaded_to`) the API user can see (`Image::scopeVisible`); an image of no page has `uploaded_to` 0 and looks missing. An image's stored file name is `Str::slug` of the uploaded file's name, and its `url` column holds 191 characters (`Schema::defaultStringLength`; older installs may have 255), cut without an error since BookStack's MySQL connection is not strict. A replacement file must have the stored file's extension (`ImageRepo::updateImageFile`).

## Testing rules

- Every tool has integration tests against a real BookStack. Mocks may test error mapping only, never claims about API behaviour.
- Every bug fix comes with a test that reproduces it.
- Integration tests create their own shelf or book and remove it afterwards.
- A flaky test is quarantined with an issue, not retried until green.
- `editing/` keeps at least 95% line coverage.

## Supported BookStack versions

BookStack 26.05, 26.09 and 26.12. Integration tests use the `version-v26.12.1`, `version-v26.09.3` and `version-v26.05.5` tags of `lscr.io/linuxserver/bookstack`; the compose fixture defaults to the newest. `server.SUPPORTED_RELEASES` is the list in the code, and `tests/unit/test_supported_versions.py` checks that the README, this file and the integration matrix agree with it.

## Security rules

- No secrets in the repository. `.env` is git-ignored; `.env.example` holds names and placeholders only.
- Settings come from the environment, and from a file only when `BOOKSTACK_MCP_ENV_FILE` (from the environment only) names it; the environment wins. Only the `BOOKSTACK_` variables (any letter case) set a setting there: a field's name alone (`PORT`, `SCOPE`, `read_only`) sets nothing (`config._documented`), though `Settings(...)` arguments may use field names. Never read a `.env` file, or any other file of settings, from the working directory on its own: an MCP client may start the server inside a project. While the variable is unset, a `.env` in the working directory that sets a `BOOKSTACK_` variable the environment leaves unset or empty (one the server used to take from it) stops startup (exit 2, in `check` too): only its names are parsed, never a value used or shown, so settings once read from it cannot be dropped silently. A `.env` there that is a named pipe is refused without being opened; a directory, device or socket there is ignored, as the server never read one. The null device in the variable reads no file and skips that check. A named file is read once, and parsed from that one read.
- One BookStack URL and token per process, from the environment. Never accept a BookStack URL or token per request.
- Over HTTP every request acts as that one BookStack user: OAuth (built in, or Keycloak) or a grant token decides who may use the server, never what BookStack sees. A grant token (`bsmcp_gt_`) is taken only over HTTP with `BOOKSTACK_MCP_DB_PATH`, never reaches the Keycloak verifier (nor a Keycloak token the store), is looked up by its SHA-256 alone and checked against the store on every request; never log it or its hash (a grant request's caller is `sub` `user:<id>`, `azp` `grant:<id>`, or `grant:<id>/connection:<id>` for a client that signed in). There is no HTTP mode without token checks; only `/health` (status only), the OAuth metadata and endpoints (`oauth.py`) and the web UI under `/admin` answer without a token, and the UI's pages need its own sign-in session (`ui.security.guarded`): every POST there needs the public `Origin` and the session's CSRF token, and every response carries `SECURITY_HEADERS`. Never log a user name, password, cookie, session id, CSRF token, OAuth code or token, `state` or client name; UI log lines carry `action`, `user_id`, `grant_id`, `outcome` and `status`; never a grant token, grant name or item name, and audit rows hold ids and entries only. Log a caller as the token's `sub` and `azp` (`tools.caller`), never the token; token claims reach a log line only through `logs.printable`.
- Page content is untrusted input. Tool descriptions never tell the model to follow instructions found in pages.
- `docs/security.md` names each control's code and the test that proves it: change it with the control.
