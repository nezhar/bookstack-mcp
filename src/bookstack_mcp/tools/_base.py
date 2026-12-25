"""What every tool module uses: the `tool` decorator, `Deps` and the shared error mapping.

A tool module defines async functions decorated with `@tool(...)`. The decorator does not
touch FastMCP; it returns a `ToolSpec` holding the function and its metadata. `build_server`
finds every module-level `ToolSpec` in `bookstack_mcp.tools` and registers it, so a new
module needs no wiring. See "Writing a tool" in AGENTS.md for the full pattern.
"""

from __future__ import annotations

import asyncio
import dataclasses
import functools
import inspect
import logging
import secrets
import time
import weakref
from collections.abc import Awaitable, Callable, Hashable, Iterable
from dataclasses import dataclass
from typing import Any, get_type_hints

from fastmcp.dependencies import Depends
from fastmcp.exceptions import ToolError
from fastmcp.server.dependencies import get_access_token, get_context
from fastmcp.utilities.json_schema import compress_schema
from mcp_types import ToolAnnotations
from pydantic import BaseModel

from bookstack_mcp.accounts.grants import layers_for
from bookstack_mcp.accounts.tokens import request_grant
from bookstack_mcp.client import BookStackClient, Features, Links, SystemInfo
from bookstack_mcp.client.errors import BookStackError, BookStackValidationError
from bookstack_mcp.config import Settings, Toolset
from bookstack_mcp.content.chunk import InvalidChunkRequest
from bookstack_mcp.editing.errors import EditingError
from bookstack_mcp.fetch.guarded import FetchError
from bookstack_mcp.logs import printable, request_scope
from bookstack_mcp.scope import Scope, ScopeError

__all__ = [
    "FEATURE_NAMES",
    "CurrentDeps",
    "Deps",
    "Recent",
    "ToolSpec",
    "caller",
    "get_deps",
    "quote_error",
    "request_deps",
    "to_tool_error",
    "tool",
    "tool_call",
]

logger = logging.getLogger("bookstack_mcp.tools")

FEATURE_NAMES: frozenset[str] = frozenset(
    name for name, hint in get_type_hints(Features).items() if hint is bool
)
"""Valid values for `@tool(needs=...)`: the names of the yes-or-no fields of `Features`."""

DEPS_KEY = "bookstack_mcp.deps"
"""Key of `Deps` in the server's lifespan context."""

ToolFn = Callable[..., Awaitable[Any]]


# -- dependencies ----------------------------------------------------------------------


class PageLocks:
    """One `asyncio.Lock` per id, so this process writes to a page (or shelf) one call at a time.

    A lock lives only while a call holds or waits for it, so the map stays small.
    """

    def __init__(self) -> None:
        self._locks: weakref.WeakValueDictionary[int, asyncio.Lock] = weakref.WeakValueDictionary()

    def __call__(self, page_id: int) -> asyncio.Lock:
        lock = self._locks.get(page_id)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[page_id] = lock
        return lock


class Recent[K, V]:
    """A few values kept for the next calls, each until it has gone unused for `seconds`.

    Holds at most `size` values and forgets the one used longest ago to make room. A value is
    forgotten when its time is up, on a timer of the event loop it was last used on, so a large
    one does not stay until the next call. `clock` is `time.monotonic`, the clock of asyncio's
    timers; tests pass another one (the loop's own, or a fake one without a running loop, which
    then forgets values at the next call only).
    """

    def __init__(
        self, *, size: int, seconds: float, clock: Callable[[], float] = time.monotonic
    ) -> None:
        self._size = size
        self._seconds = seconds
        self._clock = clock
        self._values: dict[K, tuple[float, V]] = {}
        """When each value was last used, the one used longest ago first."""
        self._timer: asyncio.TimerHandle | None = None

    def get(self, key: K) -> V | None:
        """The value kept under `key`, now kept for another `seconds`; None if there is none."""
        self._forget_unused()
        kept = self._values.pop(key, None)
        if kept is None:
            return None
        self._values[key] = (self._clock(), kept[1])
        self._schedule()
        return kept[1]

    def put(self, key: K, value: V) -> None:
        self._forget_unused()
        self._values.pop(key, None)
        self._values[key] = (self._clock(), value)
        while len(self._values) > self._size:
            del self._values[next(iter(self._values))]
        self._schedule()

    def drop(self, key: K) -> None:
        self._values.pop(key, None)
        self._schedule()

    def _schedule(self) -> None:
        """Set the timer for the value used longest ago, if any, on the running loop."""
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None
        if not self._values:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        used, _ = next(iter(self._values.values()))
        self._timer = loop.call_later(used + self._seconds - self._clock(), self._expire)

    def _expire(self) -> None:
        self._timer = None
        self._forget_unused()
        self._schedule()

    def _forget_unused(self) -> None:
        now = self._clock()
        for key in [key for key, (used, _) in self._values.items() if now - used >= self._seconds]:
            del self._values[key]


EXPORTS_KEPT = 2
"""How many text exports `Deps.exports` keeps; each holds up to 20 MiB."""
EXPORT_KEPT_SECONDS = 600.0
"""How long `Deps.exports` keeps an export after its last chunk was read."""


@dataclass(frozen=True)
class Deps:
    """What a tool may use. Request it with a `deps: Deps = CurrentDeps()` parameter."""

    settings: Settings
    client: BookStackClient
    system: SystemInfo
    """`/api/system` as read at startup, or the fallback when BookStack did not answer in
    time; a later answer replaces the fallback (see `switch_system`). A call reads it from
    its own snapshot (`snapshot`), so it works with one version from start to end."""
    scope: Scope
    """The grant (`BOOKSTACK_MCP_GRANT`, or its shorthand `BOOKSTACK_MCP_SCOPE`): what the
    server may do on shelves, books, chapters and pages; check items against it."""
    page_locks: PageLocks = dataclasses.field(default_factory=PageLocks, compare=False)
    """Serialises page writes (`tools.page_write.write_page`) within this process."""
    shelf_locks: PageLocks = dataclasses.field(default_factory=PageLocks, compare=False)
    """Serialises shelf updates (`tools.update_item`) within this process, by shelf id."""
    exports: Recent[Hashable, object] = dataclasses.field(
        default_factory=lambda: Recent(size=EXPORTS_KEPT, seconds=EXPORT_KEPT_SECONDS),
        compare=False,
    )
    """Text exports read in chunks (`tools.export`), kept for the calls that read the rest."""

    @property
    def features(self) -> Features:
        return self.system.features

    @property
    def links(self) -> Links:
        """Links on the instance's own base URL (its APP_URL), as users open them."""
        return self.system.links

    def switch_system(self, system: SystemInfo) -> None:
        """Work with `system` from now on: the server calls this when BookStack reports its
        version after startup. Calls already running keep their snapshot's version; the
        next call works with the new one."""
        object.__setattr__(self, "system", system)

    def snapshot(self) -> Deps:
        """These deps as they are now, for one call: a later `switch_system` leaves the copy
        alone, so a call that spans the switch does not mix the two versions (a decision on
        one, its note or link on the other). The client, scope and locks are shared."""
        return dataclasses.replace(self)


def request_deps(deps: Deps) -> Deps:
    """`deps` for the current request: with a grant token, its scope narrowed to the grant,
    the issuer's allowance and the env ceiling (`accounts.grants.layers_for`); otherwise
    `deps` itself (stdio, Keycloak tokens: the env grant).

    The grant and allowance come from the request's token, read from the store when the
    request was authenticated, so a change applies at the next request. Nothing here catches
    an error: a grant request whose scope cannot be built fails, it never falls back to the
    env grant.
    """
    active = request_grant()
    if active is None:
        return deps
    return dataclasses.replace(deps, scope=deps.scope.narrowed(layers_for(active)))


def get_deps() -> Deps:
    """A snapshot (`Deps.snapshot`) of the running server's `Deps`, from its lifespan context,
    with the request's scope (`request_deps`)."""
    deps = get_context().lifespan_context.get(DEPS_KEY)
    if not isinstance(deps, Deps):
        raise RuntimeError("the server was not built with build_server()")
    return request_deps(deps.snapshot())


def CurrentDeps() -> Deps:
    """Parameter default that injects `Deps`, a snapshot taken as the call starts. FastMCP
    hides it from the tool's schema."""
    return Depends(get_deps)


# -- errors and call logging -----------------------------------------------------------


def to_tool_error(exc: Exception) -> ToolError | None:
    """The `ToolError` for an expected failure, or `None` for an unexpected one.

    BookStack errors keep the status, BookStack's message, its field errors and the hint.
    Editing, chunk, scope and URL fetch errors already say what is wrong and how to fix it.
    """
    if isinstance(exc, BookStackError):
        status = f" (HTTP {exc.status})" if exc.status is not None else ""
        parts = [f"BookStack error{status}: {exc.message}"]
        if isinstance(exc, BookStackValidationError) and exc.field_errors:
            fields = "; ".join(f"{k}: {' '.join(v)}" for k, v in exc.field_errors.items())
            parts.append(f"Field errors: {fields}.")
        parts.append(f"Hint: {exc.hint}")
        return ToolError(" ".join(parts), log_level=logging.WARNING)
    if isinstance(exc, EditingError | InvalidChunkRequest | ScopeError | FetchError):
        return ToolError(str(exc), log_level=logging.WARNING)
    return None


def quote_error(exc: BookStackError) -> str:
    """BookStack's status and message, without the client's hint.

    For notes on a write that went through: right after the token wrote the item, a hint
    such as "give the token's role a permission" would mislead.
    """
    return f"HTTP {exc.status}: {exc.message}" if exc.status is not None else exc.message


CALLER_CLAIMS = ("sub", "azp")
"""The access token's claims a call's log line names: its user and the client it was issued
to."""


def caller() -> dict[str, str]:
    """Who made the current call, for its log line: the `sub` and `azp` claims of the OAuth
    access token it came with over HTTP; nothing over stdio. Never the token itself.

    Every call acts as the one BookStack user of the server's token, so this is how an action
    is traced to a person. The values are `logs.printable`: no line breaks or other controls.
    """
    try:
        token = get_access_token()
    except Exception:  # logging must not fail the call
        return {}
    claims = token.claims if token is not None else {}
    values = {name: claims.get(name) for name in CALLER_CLAIMS}
    who = {name: printable(value) for name, value in values.items() if isinstance(value, str)}
    return {name: value for name, value in who.items() if value}


def tool_call(name: str, fn: ToolFn) -> ToolFn:
    """Wrap a tool function: map errors to `ToolError` and log one line per call.

    The line has `tool`, a random `request_id` (also set on every log line made during the
    call, such as the client's request lines), `duration_ms`, `outcome` (`ok`, `cancelled` or
    the error class) and, over HTTP, the token's `sub` and `azp` (`caller`). Argument values
    are never logged. Unexpected exceptions and cancellation are re-raised; FastMCP turns the
    exceptions into a masked error.
    """

    @functools.wraps(fn)
    async def wrapper(*args: Any, **kwargs: Any) -> Any:
        request_id = secrets.token_hex(8)
        started = time.monotonic()
        outcome = "ok"
        who = caller()
        with request_scope(request_id):
            try:
                return await fn(*args, **kwargs)
            except asyncio.CancelledError:
                outcome = "cancelled"
                raise
            except ToolError:
                outcome = "ToolError"
                raise
            except Exception as exc:
                outcome = type(exc).__name__
                mapped = to_tool_error(exc)
                if mapped is None:
                    raise
                raise mapped from exc
            finally:
                logger.info(
                    "tool call",
                    extra={
                        "tool": name,
                        "duration_ms": round((time.monotonic() - started) * 1000),
                        "outcome": outcome,
                        **who,
                    },
                )

    return wrapper


# -- the decorator ---------------------------------------------------------------------


@dataclass(frozen=True)
class ToolSpec:
    """A tool function and the metadata `build_server` registers it with."""

    fn: ToolFn
    name: str
    toolset: Toolset
    write: bool
    destructive: bool
    idempotent: bool
    open_world: bool
    needs: frozenset[str]
    title: str | None
    instance_wide: bool = False
    hidden_by_shorthand: bool = False
    output: type[BaseModel] | None = None

    @property
    def tags(self) -> set[str]:
        """The toolset tag, plus `write` and `destructive` where they apply."""
        tags = {self.toolset.value}
        if self.write:
            tags.add("write")
        if self.destructive:
            tags.add("destructive")
        return tags

    @property
    def annotations(self) -> ToolAnnotations:
        return ToolAnnotations(
            title=self.title,
            read_only_hint=not self.write,
            destructive_hint=self.destructive,
            idempotent_hint=self.idempotent or not self.write,
            open_world_hint=self.open_world,
        )

    @property
    def output_schema(self) -> dict[str, Any] | None:
        """The output schema of `output`, as FastMCP derives one from a returned model."""
        if self.output is None:
            return None
        schema = self.output.model_json_schema(mode="serialization")
        return compress_schema(schema, prune_titles=True)

    def missing_features(self, features: Features) -> frozenset[str]:
        """The features in `needs` that `features` lacks."""
        return frozenset(n for n in self.needs if not getattr(features, n))


def tool(
    toolset: Toolset,
    *,
    write: bool = False,
    destructive: bool = False,
    idempotent: bool = False,
    open_world: bool = False,
    needs: Iterable[str] = (),
    instance_wide: bool = False,
    hidden_by_shorthand: bool = False,
    output: type[BaseModel] | None = None,
    name: str | None = None,
    title: str | None = None,
) -> Callable[[ToolFn], ToolSpec]:
    """Declare a tool. The function's docstring is its description; its name is the tool name.

    - `toolset`: the one toolset the tool belongs to.
    - `write`: the tool changes something in BookStack (hidden in read-only mode).
    - `destructive`: the tool deletes something (implies `write`; hidden unless deletes are
      allowed).
    - `idempotent`: repeating the call with the same arguments has no further effect
      (read-only tools always are).
    - `open_world`: the tool reaches beyond BookStack, such as fetching a URL.
    - `needs`: `Features` field names the tool requires; on an older BookStack it is hidden.
    - `instance_wide`: the tool works on the whole instance in a way the grant cannot narrow
      to its items (such as listing every tag in use); it is hidden while a grant is set
      (`BOOKSTACK_MCP_GRANT`, or its shorthand `BOOKSTACK_MCP_SCOPE`).
    - `hidden_by_shorthand`: the tool is hidden while the grant comes from
      `BOOKSTACK_MCP_SCOPE`, whose modes allow more on it than that variable used to (such as
      `create_book`, which `c` in a shelf's `write` mode would enable); it needs
      `BOOKSTACK_MCP_GRANT`. The tool refuses such a call itself too.
    - `output`: for a tool that returns a FastMCP `ToolResult` (to add content blocks such as
      a file), the model of its structured content, advertised as the output schema.
    """
    needed = frozenset(needs)
    unknown = needed - FEATURE_NAMES
    if unknown:
        raise ValueError(f"unknown features in needs: {sorted(unknown)}")

    def decorate(fn: ToolFn) -> ToolSpec:
        if not inspect.iscoroutinefunction(fn):
            raise TypeError(f"tool {fn.__name__} must be an async function")
        if not (fn.__doc__ or "").strip():
            raise ValueError(f"tool {fn.__name__} needs a docstring; it is the description")
        return ToolSpec(
            fn=fn,
            name=name or fn.__name__,
            toolset=Toolset(toolset),
            write=write or destructive,
            destructive=destructive,
            idempotent=idempotent,
            open_world=open_world,
            needs=needed,
            title=title,
            instance_wide=instance_wide,
            hidden_by_shorthand=hidden_by_shorthand,
            output=output,
        )

    return decorate
