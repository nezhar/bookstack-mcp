"""Command-line entry point for bookstack-mcp.

- `bookstack-mcp` runs the MCP server over stdio, or over streamable HTTP with OAuth when
  `BOOKSTACK_MCP_TRANSPORT=http` (see `http_transport`).
- `bookstack-mcp check` tests the configuration against BookStack and exits.
- `bookstack-mcp admin create|reset-password|list` manages the accounts of the web UI.
- `bookstack-mcp --version` prints the version.

stdout carries MCP messages only: everything else, help and errors included, goes to stderr.
"""

from __future__ import annotations

import argparse
import asyncio
import functools
import itertools
import logging
import os
import sys
from collections.abc import Callable
from dataclasses import dataclass
from typing import NoReturn

from bookstack_mcp import __version__
from bookstack_mcp.accounts.cli import add_admin_parser, run_admin
from bookstack_mcp.accounts.connections import Connections
from bookstack_mcp.accounts.store import Store, StoreError, inspect_store
from bookstack_mcp.accounts.throttle import LoginThrottle
from bookstack_mcp.client import (
    BookStackClient,
    BookStackError,
    RetryPolicy,
    SystemInfo,
    parse_version,
)
from bookstack_mcp.client.endpoints import BOOKS_LIST
from bookstack_mcp.client.errors import (
    BookStackRateLimited,
    BookStackServerError,
    BookStackUnavailable,
)
from bookstack_mcp.config import ENV_FILE_VAR, ConfigError, Settings, unreadable_dotenv_note
from bookstack_mcp.http_transport import (
    HEALTH_REQUESTS_PER_MINUTE,
    HEALTH_TIMEOUT_S,
    MCP_PATH,
    Health,
    build_auth,
    drain_grant_writes,
    run_http,
)
from bookstack_mcp.logs import setup_logging
from bookstack_mcp.oauth import add_oauth_routes, issuer
from bookstack_mcp.scope import Scope
from bookstack_mcp.server import OLDEST_SUPPORTED_VERSION, SUPPORTED_VERSIONS, build_server
from bookstack_mcp.ui.app import Ui, add_ui_routes, make_templates

logger = logging.getLogger("bookstack_mcp")

SYSTEM_ATTEMPTS = 3
SYSTEM_RETRY_DELAY_S = 2.0
SYSTEM_TIMEOUT_S = 4.0
"""Per-attempt timeout at startup, so a hanging BookStack cannot stall the MCP handshake."""
SYSTEM_DEADLINE_S = 5.0
"""Wall-clock limit on reading BookStack at startup: the version probe and the grant's shelves
together. The MCP handshake waits for it, and some MCP clients give a server only 10 s to
answer; the HTTP timeout alone only bounds the pause between reads, so a response that
trickles in could otherwise hold up startup forever."""
LATE_SYSTEM_DEADLINE_S = 60.0
"""How long the running server keeps asking for BookStack's version when startup could not
read it in time, through an outage too (a BookStack still starting, say). It works with the
assumed version meanwhile; the handshake does not wait."""
_NO_RETRY = RetryPolicy(max_attempts=1)
"""The startup probe retries on its own schedule, not the client's."""

ALLOW_DELETE_IGNORED = (
    "BOOKSTACK_MCP_ALLOW_DELETE=true has no effect with a grant (BOOKSTACK_MCP_GRANT or "
    "BOOKSTACK_MCP_SCOPE); deletes are allowed only where an entry allows them, such as "
    "book:12=rcud in BOOKSTACK_MCP_GRANT or book:12=delete in BOOKSTACK_MCP_SCOPE"
)
"""The warning, at startup and in `check`, when both settings are given."""
_RETRYABLE = (BookStackUnavailable, BookStackServerError, BookStackRateLimited)


class _StderrParser(argparse.ArgumentParser):
    """argparse writes help to stdout; send everything to stderr."""

    def _print_message(self, message: str, file: object = None) -> None:
        if message:
            sys.stderr.write(message)


def _parser() -> argparse.ArgumentParser:
    parser = _StderrParser(prog="bookstack-mcp", description="MCP server for BookStack.")
    parser.add_argument("--version", action="store_true", help="print the version and exit")
    commands = parser.add_subparsers(dest="command")
    commands.add_parser("check", help="test the configuration against BookStack and exit")
    add_admin_parser(commands)
    return parser


def main(argv: list[str] | None = None) -> NoReturn:
    args = _parser().parse_args(argv)
    if args.version:
        print(f"bookstack-mcp {__version__}", file=sys.stderr)
        sys.exit(0)
    try:
        settings = Settings.load()
    except ConfigError as exc:
        print(f"bookstack-mcp: {exc}", file=sys.stderr)
        sys.exit(2)
    if args.command == "check":
        sys.exit(asyncio.run(check(settings)))
    if args.command == "admin":
        sys.exit(asyncio.run(run_admin(args, settings)))
    setup_logging(settings.log_level)
    for notice in settings.notices:
        logger.info(notice)
    try:
        asyncio.run(serve(settings))
    except StoreError as exc:
        logger.error(f"accounts store error: {exc}")
        sys.exit(2)
    sys.exit(0)


def make_client(
    settings: Settings,
    *,
    timeout: float | None = None,
    retry: RetryPolicy | None = None,
    requests_per_minute: int | None = None,
) -> BookStackClient:
    return BookStackClient(
        settings.url,
        settings.token_id.get_secret_value(),
        settings.token_secret,
        timeout=settings.timeout_seconds if timeout is None else timeout,
        verify=settings.ca_bundle or settings.verify_tls,
        requests_per_minute=requests_per_minute or settings.requests_per_minute,
        retry=retry,
        max_json_bytes=settings.max_json_bytes,
    )


@dataclass
class _Probe:
    """Counts the startup probe's attempts, so the warning can say how many were made."""

    attempts: int = 0
    settled: bool = False
    """BookStack answered with a version or an error that asking again would not change."""
    error: BookStackError | None = None
    """The latest outage or server error, which asking again could get past."""
    not_before: float | None = None
    """The event-loop time a `Retry-After` (on a 429, or a 503 in maintenance) asked to wait
    until before asking again."""


async def read_system(
    client: BookStackClient, *, attempts: int | None, delay_s: float, probe: _Probe | None = None
) -> SystemInfo:
    """`/api/system`, retrying outages and server errors `delay_s` apart, `attempts` times in
    all, or with `attempts=None` until a deadline cancels it. Raises the last `BookStackError`.

    After a 429 or a server error it waits at least as long as a `Retry-After` asks, which the
    client's own retry gives up on when that is longer than its budget. `probe.not_before`
    records when that wait ends, so the background probe that takes over from startup waits
    out the rest first.

    `probe.attempts` counts the attempts started, also when a deadline cuts the loop short.
    """
    probe = probe or _Probe()
    loop = asyncio.get_running_loop()
    for attempt in itertools.count(1):
        if probe.not_before is not None and (rest := probe.not_before - loop.time()) > 0:
            await asyncio.sleep(rest)
        probe.attempts = attempt
        try:
            system = await client.system()
        except _RETRYABLE as exc:
            probe.error = exc
            if isinstance(exc, BookStackRateLimited | BookStackServerError) and exc.retry_after_s:
                probe.not_before = loop.time() + exc.retry_after_s
            if attempts is not None and attempt >= attempts:
                raise
            await asyncio.sleep(delay_s)  # and then the rest of a Retry-After
        except BookStackError:
            probe.settled = True
            raise
        else:
            probe.settled = True
            return system
    raise AssertionError("unreachable")


def fallback_system(settings: Settings) -> SystemInfo:
    """What the server assumes when BookStack cannot be read at startup."""
    return SystemInfo(
        version=OLDEST_SUPPORTED_VERSION,
        instance_id="",
        app_name="BookStack",
        base_url=settings.url,
        version_assumed=True,
    )


def startup_deadline() -> float:
    """The event-loop time by which startup stops waiting for BookStack."""
    return asyncio.get_running_loop().time() + SYSTEM_DEADLINE_S


async def startup_system(
    settings: Settings,
    client: BookStackClient,
    *,
    deadline: float | None = None,
    probe: _Probe | None = None,
) -> SystemInfo:
    """Read `/api/system`, falling back to the oldest supported version with a warning.

    `deadline` is an event-loop time, by default `SYSTEM_DEADLINE_S` from now. `probe.settled`
    tells afterwards whether asking again later could get a different answer.
    """
    probe = probe or _Probe()
    try:
        async with asyncio.timeout_at(startup_deadline() if deadline is None else deadline):
            system = await read_system(
                client, attempts=SYSTEM_ATTEMPTS, delay_s=SYSTEM_RETRY_DELAY_S, probe=probe
            )
    except TimeoutError:
        logger.warning(
            f"BookStack did not answer /api/system within {SYSTEM_DEADLINE_S:g} s; starting "
            "anyway and assuming the oldest supported BookStack version "
            f"{OLDEST_SUPPORTED_VERSION}{_asking_again(probe)}",
            extra={"attempts": probe.attempts},
        )
        return fallback_system(settings)
    except BookStackError as exc:
        logger.warning(
            "could not read /api/system; starting anyway and assuming the oldest supported "
            f"BookStack version {OLDEST_SUPPORTED_VERSION}{_asking_again(probe)}. {exc}",
            extra={"attempts": probe.attempts},
        )
        return fallback_system(settings)
    usable, warning = usable_system(settings, system)
    if warning is not None:
        logger.warning(warning, extra={"version": system.version})
    return usable


def _asking_again(probe: _Probe) -> str:
    if probe.settled:
        return ""
    limit = f"{LATE_SYSTEM_DEADLINE_S:g} s"
    return f" until it answers (asking again in the background, for at most {limit})"


async def late_system(
    settings: Settings, client: BookStackClient, *, startup: _Probe | None = None
) -> SystemInfo | None:
    """`/api/system` once the server runs, when startup could not read it in time.

    Uses the server's client, so the requests count against its rate limit and get its full
    timeout and retries. Asks again after outages and server errors until
    `LATE_SYSTEM_DEADLINE_S` has passed; any other answer ends it at once. Goes on from the
    `startup` probe: what is left of a `Retry-After` it got is waited out before the first
    request, within that time. Returns None, with a warning, when BookStack still does not
    answer. An answer whose version is not a version number is taken as at startup
    (`usable_system`): the assumed version, on the base URL BookStack reported.
    """
    probe = _Probe()
    if startup is not None:
        probe.error, probe.not_before = startup.error, startup.not_before
    try:
        async with asyncio.timeout(LATE_SYSTEM_DEADLINE_S):
            system = await read_system(
                client, attempts=None, delay_s=SYSTEM_RETRY_DELAY_S, probe=probe
            )
    except TimeoutError:
        last = f". {probe.error}" if probe.error is not None else ""
        logger.warning(
            f"BookStack did not answer /api/system within {LATE_SYSTEM_DEADLINE_S:g} s after "
            f"startup either; keeping the assumed version {OLDEST_SUPPORTED_VERSION} until "
            f"the server restarts{last}",
            extra={"attempts": probe.attempts},
        )
        return None
    except BookStackError as exc:
        logger.warning(
            "could not read /api/system after startup either; keeping the assumed version "
            f"{OLDEST_SUPPORTED_VERSION} until the server restarts. {exc}",
            extra={"attempts": probe.attempts},
        )
        return None
    usable, warning = usable_system(settings, system)
    if warning is not None:
        logger.warning(warning, extra={"version": system.version})
    return usable


def usable_system(settings: Settings, system: SystemInfo) -> tuple[SystemInfo, str | None]:
    """The system info to run with, and a warning when BookStack's version needs one.

    A version that is not a version number falls back to the oldest supported version, on
    the base URL BookStack reported.
    """
    try:
        version = system.version_tuple
    except ValueError:
        fallback = fallback_system(settings).model_copy(update={"base_url": system.base_url})
        return fallback, (
            "BookStack reported a version that is not a version number; assuming "
            f"{OLDEST_SUPPORTED_VERSION}"
        )
    if version < parse_version(OLDEST_SUPPORTED_VERSION):
        return system, (
            f"BookStack {system.version} is older than the supported versions "
            f"({SUPPORTED_VERSIONS}); some tools may fail"
        )
    return system, None


async def startup_scope(
    settings: Settings, client: BookStackClient, *, deadline: float | None = None
) -> Scope:
    """The configured grant, with its shelves read once if BookStack answers in time.

    `deadline` is an event-loop time, by default `SYSTEM_DEADLINE_S` from now; `serve` passes
    the one the version probe had, so the two together wait at most `SYSTEM_DEADLINE_S`. A
    shelf that is not read here covers no books until a later check reads it.
    """
    scope = Scope.from_settings(settings, client)
    if settings.allow_delete and scope.active:
        logger.warning(ALLOW_DELETE_IGNORED)
    if scope.shelf_ids:
        try:
            async with asyncio.timeout_at(startup_deadline() if deadline is None else deadline):
                await scope.refresh()
        except TimeoutError:
            logger.warning(
                f"the shelves in {settings.access_variable} could not be read within the "
                f"{SYSTEM_DEADLINE_S:g} s startup limit; they cover no books until a later "
                "check reads them"
            )
    return scope


async def serve(settings: Settings) -> None:
    """Run the server until stopped. Over HTTP with `BOOKSTACK_MCP_DB_PATH`, the accounts store
    is opened first (a `StoreError` stops startup) and closed on the way out; grant tokens are
    checked against it, and the web UI is served under `/admin`."""
    if settings.transport != "http" or settings.db_path is None:
        if settings.db_path is not None:
            logger.warning(
                "BOOKSTACK_MCP_DB_PATH has no effect over stdio: accounts, grant tokens and "
                "the web UI need BOOKSTACK_MCP_TRANSPORT=http"
            )
        await _serve(settings, None)
        return
    store = await Store.open(settings.db_path)
    try:
        await store.prune()
        await Connections(store).prune()
        logger.info("accounts store opened", extra={"count": len(await store.users())})
        if await store.enabled_admins() == 0:
            logger.warning("no admin account yet: run bookstack-mcp admin create")
        await _serve(settings, store)
    finally:
        await store.close()


async def _serve(settings: Settings, store: Store | None) -> None:
    deadline = startup_deadline()  # one limit for all of startup's reads of BookStack
    timeout = min(settings.timeout_seconds, SYSTEM_TIMEOUT_S)
    probe = _Probe()
    async with make_client(settings, timeout=timeout, retry=_NO_RETRY) as first:
        system = await startup_system(settings, first, deadline=deadline, probe=probe)
    async with make_client(settings) as client:
        scope = await startup_scope(settings, client, deadline=deadline)
        late = None
        if system.version_assumed and not probe.settled:
            late = functools.partial(late_system, settings, client, startup=probe)
        http = settings.transport == "http"
        auth = build_auth(settings, store=store) if http else None
        mcp = build_server(settings, client, system, scope=scope, late_system=late, auth=auth)
        if http and store is not None:
            # The web UI under /admin: only over HTTP with the store.
            ui = Ui(settings, store, client, scope, LoginThrottle(), make_templates())
            add_ui_routes(mcp, ui)
            if settings.oauth_issuer is None:
                add_oauth_routes(mcp, settings, Connections(store))
        extra: dict[str, object] = {
            "version": system.version,
            "toolsets": sorted(settings.toolsets),
            "read_only": settings.read_only,
            "allow_delete": settings.allow_delete,
        }
        if scope.active:
            extra["scope"] = scope.describe()
        if not http:
            logger.info("starting the MCP server over stdio", extra=extra)
            await mcp.run_stdio_async(show_banner=False)
            return
        extra |= {
            "listen": f"{settings.host}:{settings.port}",
            "public_url": f"{settings.public_url}{MCP_PATH}",
            "issuer": settings.oauth_issuer or issuer(settings),
        }
        # The health check has a client of its own, so a busy server's rate limit cannot
        # hold it up and it cannot use up the tools' share. Its own limit fits its interval:
        # a low BOOKSTACK_MCP_REQUESTS_PER_MINUTE would make a check wait past its timeout.
        health_client = make_client(
            settings,
            timeout=HEALTH_TIMEOUT_S,
            retry=_NO_RETRY,
            requests_per_minute=HEALTH_REQUESTS_PER_MINUTE,
        )
        async with health_client as checker:
            logger.info("starting the MCP server over streamable HTTP", extra=extra)
            try:
                await run_http(mcp, settings, Health(checker))
            finally:
                # Before `serve` closes the store: the last uses of tokens accepted last.
                await drain_grant_writes(auth)


async def _check_store(settings: Settings, out: Callable[[str], None]) -> bool:
    """Report the accounts store without creating, migrating or writing it; returns whether
    it failed."""
    if settings.db_path is None:
        return False
    try:
        found = await asyncio.to_thread(inspect_store, settings.db_path)
    except StoreError as exc:
        out(f"Check failed: accounts store: {exc}")
        return True
    prefix = f"Accounts store: {settings.db_path}"
    if found.state == "missing":
        out(f"{prefix} (store file not created yet; created at startup)")
    elif found.state == "old":
        out(
            f"{prefix} (schema {found.version}; this version migrates to {found.target} at startup)"
        )
    else:
        ending = (
            f"{found.admins} enabled admin(s)"
            if found.admins
            else "no admin: run bookstack-mcp admin create"
        )
        out(f"{prefix} (schema {found.version}, {found.users} users, {ending})")
    if settings.transport == "stdio":
        out("Warning: BOOKSTACK_MCP_DB_PATH has no effect over stdio")
    return False


async def check(settings: Settings) -> int:
    """Test the configuration and print a report to stderr. Returns the exit code."""

    def out(line: str) -> None:
        print(line, file=sys.stderr)

    if settings.env_file is not None:
        out(f"Env file: {settings.env_file}")
    elif settings.env_file_off:
        out(f"Env file: none ({ENV_FILE_VAR} names {os.devnull})")
    else:
        out(f"Env file: none ({ENV_FILE_VAR} is not set)")
        if (note := unreadable_dotenv_note()) is not None:
            out(f"Note: {note}")
    async with make_client(settings) as client:
        try:
            reported = await client.system()
            await client.list_page(BOOKS_LIST.path(), count=1)
        except BookStackError as exc:
            out(f"BookStack URL: {settings.url}")
            out(f"Check failed: {exc.message}")
            out(f"Hint: {exc.hint}")
            return 1
        system, warning = usable_system(settings, reported)
        scope = Scope.from_settings(settings, client)
        shelves = {status.shelf_id: status for status in await scope.refresh()}
        mcp = build_server(settings, client, system, scope=scope)
        tools = sorted(t.name for t in await mcp.list_tools())
    out(f"BookStack version: {reported.version}")
    out(f"BookStack URL: {settings.url}")
    if settings.transport == "http":
        out(f"Transport: http at {settings.public_url}{MCP_PATH}")
        out(f"OAuth issuer: {settings.oauth_issuer or 'this server (accounts under /admin)'}")
    out(f"Toolsets: {', '.join(sorted(settings.toolsets))}")
    out(f"Read-only: {'yes' if settings.read_only else 'no'}")
    if scope.active:
        out(f"Grant: {', '.join(scope.describe())}")
    for shelf_id, status in shelves.items():
        books = "could not be read" if status.books is None else f"{status.books} book(s)"
        out(f"Grant shelf {shelf_id}: {books}")
    out(f"Tools ({len(tools)}): {', '.join(tools) or 'none'}")
    if warning is not None:
        out(f"Warning: {warning}")
    if settings.allow_delete and scope.active:
        out(f"Warning: {ALLOW_DELETE_IGNORED}.")
    store_failed = await _check_store(settings, out)
    failed = [status for status in shelves.values() if status.error is not None]
    for status in failed:
        out(f"Check failed: shelf {status.shelf_id} in {settings.access_variable}: {status.error}")
    return 1 if failed or store_failed else 0


if __name__ == "__main__":
    main()
