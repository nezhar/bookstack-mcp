"""The command line: --version, check, and how startup reads /api/system."""

from __future__ import annotations

import asyncio
import functools
import logging
import os
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

import httpx2
import pytest
from fastmcp import FastMCP
from fastmcp.server.auth.providers.keycloak import KeycloakAuthProvider

from bookstack_mcp import __main__ as cli
from bookstack_mcp import __version__
from bookstack_mcp.accounts.migrations import MIGRATIONS
from bookstack_mcp.accounts.store import Store, StoreError
from bookstack_mcp.accounts.tokens import GrantTokenVerifier
from bookstack_mcp.client import BookStackClient, RetryPolicy
from bookstack_mcp.config import Settings, parse_scope
from bookstack_mcp.http_transport import HEALTH_TTL_S, Health

from .virtual_time import on_virtual_time

BASE_URL = "https://docs.example.com"
SYSTEM = {
    "version": "v26.09.2",
    "instance_id": "abc",
    "app_name": "BookStack",
    "app_logo": None,
    "base_url": BASE_URL,
}

Handler = Callable[[httpx2.Request], httpx2.Response]


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """A token and URL in the environment, nothing else of BookStack's, in an empty directory."""
    for name in list(os.environ):
        if name.upper().startswith("BOOKSTACK_"):
            monkeypatch.delenv(name)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("BOOKSTACK_URL", BASE_URL)
    monkeypatch.setenv("BOOKSTACK_TOKEN_ID", "id")
    monkeypatch.setenv("BOOKSTACK_TOKEN_SECRET", "secret")


def settings() -> Settings:
    values: dict[str, Any] = {"url": BASE_URL, "token_id": "id", "token_secret": "secret"}
    return Settings(**values, _env_file=None)


def client_for(handler: Handler) -> BookStackClient:
    """Built like the startup probe: one attempt per call, so only the startup loop retries."""
    return BookStackClient(
        BASE_URL,
        "id",
        "secret",
        transport=httpx2.MockTransport(handler),
        retry=RetryPolicy(max_attempts=1),
    )


def use_handler(monkeypatch: pytest.MonkeyPatch, handler: Handler) -> None:
    monkeypatch.setattr(cli, "make_client", lambda _settings, **_kw: client_for(handler))


def run_main(argv: list[str]) -> int:
    with pytest.raises(SystemExit) as exit_info:
        cli.main(argv)
    code = exit_info.value.code
    return code if isinstance(code, int) else 1


def test_client_reads_json_up_to_the_setting(monkeypatch: pytest.MonkeyPatch) -> None:
    built: dict[str, Any] = {}
    monkeypatch.setattr(cli, "BookStackClient", lambda *_args, **kwargs: built.update(kwargs))
    values: dict[str, Any] = {"max_json_bytes": 3 * 1024 * 1024}
    cli.make_client(settings().model_copy(update=values))
    assert built["max_json_bytes"] == 3 * 1024 * 1024


def test_version_goes_to_stderr(capsys: pytest.CaptureFixture[str]) -> None:
    assert run_main(["--version"]) == 0
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err.strip() == f"bookstack-mcp {__version__}"


def test_help_goes_to_stderr(capsys: pytest.CaptureFixture[str]) -> None:
    assert run_main(["--help"]) == 0
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "check" in captured.err


def test_missing_configuration_exits_2(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    for var in ("BOOKSTACK_URL", "BOOKSTACK_TOKEN_ID", "BOOKSTACK_TOKEN_SECRET"):
        monkeypatch.delenv(var, raising=False)
    assert run_main([]) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "BOOKSTACK_URL: is required" in captured.err


def ok_handler(request: httpx2.Request) -> httpx2.Response:
    if request.url.path == "/api/system":
        return httpx2.Response(200, json=SYSTEM)
    return httpx2.Response(200, json={"data": [], "total": 0})


@pytest.mark.parametrize("value", ["missing.env", ""])
def test_env_file_that_cannot_be_read_exits_2(
    env: None, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], value: str
) -> None:
    monkeypatch.setenv("BOOKSTACK_MCP_ENV_FILE", value)
    use_handler(monkeypatch, ok_handler)
    assert run_main(["check"]) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "BOOKSTACK_MCP_ENV_FILE: must name a readable UTF-8 text file" in captured.err


def test_check_names_the_env_file_it_read(
    env: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "bookstack.env").write_text("BOOKSTACK_MCP_READ_ONLY=true\n", encoding="utf-8")
    monkeypatch.setenv("BOOKSTACK_MCP_ENV_FILE", "bookstack.env")
    use_handler(monkeypatch, ok_handler)
    assert run_main(["check"]) == 0
    err = capsys.readouterr().err
    assert f"Env file: {tmp_path / 'bookstack.env'}\n" in err
    assert "Read-only: yes" in err
    assert "Note:" not in err


@pytest.mark.parametrize("argv", [[], ["check"]])
@pytest.mark.parametrize(
    ("line", "named"),
    [
        ("BOOKSTACK_MCP_SCOPE=book:4242=read", "BOOKSTACK_MCP_SCOPE"),
        ("BOOKSTACK_MCP_READ_ONLY=true", "BOOKSTACK_MCP_READ_ONLY"),
    ],
)
def test_unnamed_dotenv_with_bookstack_settings_exits_2(
    env: None,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    argv: list[str],
    line: str,
    named: str,
) -> None:
    # The token is in the environment, as in an MCP client's configuration; the scope or
    # read-only mode sits in ./.env, where the server used to find it on its own.
    (tmp_path / ".env").write_text(
        f"{line}\nBOOKSTACK_TOKEN_SECRET=dotenv-secret-value\n", encoding="utf-8"
    )
    served: list[Settings] = []

    async def serve(settings: Settings) -> None:
        served.append(settings)

    monkeypatch.setattr(cli, "serve", serve)
    monkeypatch.setattr(cli, "setup_logging", lambda _level: None)
    use_handler(monkeypatch, ok_handler)
    assert run_main(argv) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    # The environment sets the token, so the file's token line is not one the server needs.
    assert (
        f"{tmp_path / '.env'} sets {named}, which the environment leaves unset, but was not read"
    ) in captured.err
    assert f"Set BOOKSTACK_MCP_ENV_FILE={tmp_path / '.env'} to use it" in captured.err
    for value in ("4242", "true", "dotenv-secret-value"):
        assert value not in captured.err
    assert served == []


def test_check_says_no_env_file_was_read(
    env: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # A project's own .env without BookStack settings: not read, and not worth a note.
    (tmp_path / ".env").write_text("DEBUG=1\n", encoding="utf-8")
    use_handler(monkeypatch, ok_handler)
    assert run_main(["check"]) == 0
    err = capsys.readouterr().err
    assert "Env file: none (BOOKSTACK_MCP_ENV_FILE is not set)" in err
    assert "Note:" not in err


def test_check_notes_an_unreadable_dotenv(
    env: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / ".env").write_bytes(b"\xff\xfeBOOKSTACK_MCP_READ_ONLY=true\n")
    use_handler(monkeypatch, ok_handler)
    assert run_main(["check"]) == 0
    err = capsys.readouterr().err
    assert (
        f"Note: {tmp_path / '.env'} could not be read, so it was not checked for BookStack settings"
    ) in err
    assert "Read-only: no" in err


def test_check_says_the_null_device_reads_no_env_file(
    env: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / ".env").write_text("BOOKSTACK_MCP_READ_ONLY=true\n", encoding="utf-8")
    monkeypatch.setenv("BOOKSTACK_MCP_ENV_FILE", os.devnull)
    use_handler(monkeypatch, ok_handler)
    assert run_main(["check"]) == 0
    err = capsys.readouterr().err
    assert f"Env file: none (BOOKSTACK_MCP_ENV_FILE names {os.devnull})" in err
    assert "Read-only: no" in err
    assert "Note:" not in err


def test_check_reports_to_stderr(
    env: None, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    seen: list[str] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(f"{request.url.path}?{request.url.query.decode()}")
        if request.url.path == "/api/system":
            return httpx2.Response(200, json=SYSTEM)
        return httpx2.Response(200, json={"data": [], "total": 0})

    use_handler(monkeypatch, handler)
    assert run_main(["check"]) == 0
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "BookStack version: v26.09.2" in captured.err
    assert f"BookStack URL: {BASE_URL}" in captured.err
    assert "Toolsets: core" in captured.err
    assert "Read-only: no" in captured.err
    assert "Tools (" in captured.err
    assert seen == ["/api/system?", "/api/books?count=1"]


def test_check_falls_back_on_a_version_that_is_not_a_number(
    env: None, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        if request.url.path == "/api/system":
            return httpx2.Response(200, json=SYSTEM | {"version": "dev-main"})
        return httpx2.Response(200, json={"data": [], "total": 0})

    use_handler(monkeypatch, handler)
    assert run_main(["check"]) == 0
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "BookStack version: dev-main" in captured.err
    assert "Warning: BookStack reported a version that is not a version number" in captured.err
    assert "assuming v26.05.0" in captured.err
    assert "Tools (" in captured.err
    assert "Traceback" not in captured.err


def test_check_warns_about_old_versions(
    env: None, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        if request.url.path == "/api/system":
            return httpx2.Response(200, json=SYSTEM | {"version": "v25.12.1"})
        return httpx2.Response(200, json={"data": [], "total": 0})

    use_handler(monkeypatch, handler)
    assert run_main(["check"]) == 0
    assert "26.05, 26.09 and 26.12" in capsys.readouterr().err


def test_check_fails_with_the_hint(
    env: None, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    use_handler(
        monkeypatch,
        lambda _request: httpx2.Response(401, json={"error": {"message": "No token"}}),
    )
    assert run_main(["check"]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "Check failed: No token" in captured.err
    assert "Hint: Check BOOKSTACK_TOKEN_ID" in captured.err


def test_check_names_the_token_problems_in_another_language(
    env: None, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # An expired token on an instance with APP_LANG=de.
    expired = {
        "error": {"code": 403, "message": "Das verwendete Autorisierungstoken ist abgelaufen"}
    }
    use_handler(monkeypatch, lambda _request: httpx2.Response(403, json=expired))
    assert run_main(["check"]) == 1
    err = capsys.readouterr().err
    assert "Check failed: Das verwendete Autorisierungstoken ist abgelaufen" in err
    assert "Hint: The API token has expired" in err


async def test_startup_retries_then_assumes_the_oldest_version(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(cli, "SYSTEM_RETRY_DELAY_S", 0)
    calls: list[str] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        calls.append(request.url.path)
        raise httpx2.ConnectError("refused")

    async with client_for(handler) as client:
        system = await cli.startup_system(settings(), client)
    assert len(calls) == 3
    assert system.version == "v26.05.0"
    assert system.base_url == BASE_URL
    assert any(
        r.levelname == "WARNING" and "assuming the oldest supported" in r.getMessage()
        for r in caplog.records
    )


async def test_startup_does_not_retry_auth_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli, "SYSTEM_RETRY_DELAY_S", 0)
    calls: list[str] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        calls.append(request.url.path)
        return httpx2.Response(401, json={"error": {"message": "No token"}})

    async with client_for(handler) as client:
        system = await cli.startup_system(settings(), client)
    assert calls == ["/api/system"]
    assert system.version == "v26.05.0"


@pytest.mark.parametrize(
    ("answers", "attempts"),
    [
        ([httpx2.Response(401, json={"error": {"message": "No token"}})], 1),
        ([httpx2.Response(503), httpx2.Response(403)], 2),
        ([httpx2.ConnectError("refused")] * 3, 3),
    ],
    ids=["not retried", "retried once", "all attempts"],
)
async def test_startup_warning_counts_the_attempts_made(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    answers: list[Any],
    attempts: int,
) -> None:
    monkeypatch.setattr(cli, "SYSTEM_RETRY_DELAY_S", 0)

    def handler(_request: httpx2.Request) -> httpx2.Response:
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    async with client_for(handler) as client:
        await cli.startup_system(settings(), client)
    [warning] = [r for r in caplog.records if r.levelname == "WARNING"]
    assert warning.__dict__["attempts"] == attempts


async def test_startup_retry_recovers(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli, "SYSTEM_RETRY_DELAY_S", 0)
    answers: list[Any] = [httpx2.Response(503), httpx2.Response(200, json=SYSTEM)]

    async with client_for(lambda _request: answers.pop(0)) as client:
        system = await cli.startup_system(settings(), client)
    assert system.version == "v26.09.2"


async def test_startup_gives_up_on_a_response_that_never_ends(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(cli, "SYSTEM_DEADLINE_S", 0.2)

    async def trickle() -> AsyncIterator[bytes]:
        yield b'{"version": '
        while True:  # each chunk comes well within the read timeout
            await asyncio.sleep(0.01)
            yield b" "

    async def handler(_request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, content=trickle())

    async with BookStackClient(
        BASE_URL,
        "id",
        "secret",
        transport=httpx2.MockTransport(handler),
        retry=RetryPolicy(max_attempts=1),
    ) as client:
        system = await asyncio.wait_for(cli.startup_system(settings(), client), timeout=5)
    assert system.version == "v26.05.0"
    assert any(
        r.levelname == "WARNING" and "did not answer /api/system within 0.2 s" in r.getMessage()
        for r in caplog.records
    )


async def test_startup_warns_about_old_versions(caplog: pytest.LogCaptureFixture) -> None:
    old = SYSTEM | {"version": "v25.12.1"}
    async with client_for(lambda _request: httpx2.Response(200, json=old)) as client:
        system = await cli.startup_system(settings(), client)
    assert system.version == "v25.12.1"
    [warning] = [r for r in caplog.records if r.levelname == "WARNING"]
    assert "26.05, 26.09 and 26.12" in warning.getMessage()


def scoped_handler(shelf_status: int = 200) -> Handler:
    """System, books and shelf 3 (two books); shelf 3 answers `shelf_status`."""

    def handler(request: httpx2.Request) -> httpx2.Response:
        if request.url.path == "/api/system":
            return httpx2.Response(200, json=SYSTEM)
        if request.url.path == "/api/shelves/3":
            if shelf_status != 200:
                body = {"error": {"code": shelf_status, "message": "Shelf not found."}}
                return httpx2.Response(shelf_status, json=body)
            books = [{"id": 1, "name": "Secret plans"}, {"id": 2, "name": "Payroll"}]
            return httpx2.Response(200, json={"id": 3, "name": "Private", "books": books})
        return httpx2.Response(200, json={"data": [], "total": 0})

    return handler


def test_check_reports_the_scope(
    env: None, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("BOOKSTACK_MCP_SCOPE", "shelf:3=read,book:12=read")
    use_handler(monkeypatch, scoped_handler())
    assert run_main(["check"]) == 0
    err = capsys.readouterr().err
    assert "Grant: shelf:3=r, book:12=r" in err
    assert "Grant shelf 3: 2 book(s)" in err
    tools = next(line for line in err.splitlines() if line.startswith("Tools ("))
    assert "list_tags" not in tools
    assert "edit_page" not in tools
    assert "read_page" in tools


def test_check_fails_for_a_shelf_it_cannot_read(
    env: None, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("BOOKSTACK_MCP_SCOPE", "shelf:3=read,book:12=write")
    use_handler(monkeypatch, scoped_handler(shelf_status=404))
    assert run_main(["check"]) == 1
    err = capsys.readouterr().err
    assert "Grant shelf 3: could not be read" in err
    assert "Check failed: shelf 3 in BOOKSTACK_MCP_SCOPE: HTTP 404: Shelf not found." in err


def test_check_reports_the_grant_setting(
    env: None, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("BOOKSTACK_MCP_GRANT", "shelf:3=r,book:12=rcu,page:42=")
    use_handler(monkeypatch, scoped_handler(shelf_status=404))
    assert run_main(["check"]) == 1
    err = capsys.readouterr().err
    assert "Grant: shelf:3=r, book:12=rcu, page:42=" in err
    assert "Check failed: shelf 3 in BOOKSTACK_MCP_GRANT: HTTP 404: Shelf not found." in err


def test_check_without_scope_prints_no_scope(
    env: None, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    use_handler(monkeypatch, scoped_handler())
    assert run_main(["check"]) == 0
    err = capsys.readouterr().err
    assert "Scope" not in err and "Grant" not in err


async def test_serve_logs_the_scope_as_ids_and_modes_only(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    async def no_stdio(self: Any, **_kwargs: Any) -> None:
        return None

    monkeypatch.setattr(FastMCP, "run_stdio_async", no_stdio)
    use_handler(monkeypatch, scoped_handler())
    caplog.set_level(logging.DEBUG)
    scoped = settings().model_copy(update={"scope": parse_scope("shelf:3=write,book:12=read")})

    await cli.serve(scoped)

    [start] = [r for r in caplog.records if r.getMessage() == "starting the MCP server over stdio"]
    assert start.scope == ["shelf:3=rcu", "book:12=r"]  # type: ignore[attr-defined]
    shelf_reads = [r for r in caplog.records if getattr(r, "shelf_id", None) == 3]
    assert [r.count for r in shelf_reads] == [2]  # type: ignore[attr-defined]
    logged = " ".join(str(r.__dict__) for r in caplog.records)
    assert "Secret plans" not in logged and "Payroll" not in logged and "Private" not in logged


async def test_serve_logs_no_scope_when_unset(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    async def no_stdio(self: Any, **_kwargs: Any) -> None:
        return None

    monkeypatch.setattr(FastMCP, "run_stdio_async", no_stdio)
    use_handler(monkeypatch, scoped_handler())
    caplog.set_level(logging.INFO)

    await cli.serve(settings())

    [start] = [r for r in caplog.records if r.getMessage() == "starting the MCP server over stdio"]
    assert not hasattr(start, "scope")


ALLOW_DELETE_IGNORED = (
    "BOOKSTACK_MCP_ALLOW_DELETE=true has no effect with a grant (BOOKSTACK_MCP_GRANT or "
    "BOOKSTACK_MCP_SCOPE); deletes are allowed only where an entry allows them, such as "
    "book:12=rcud in BOOKSTACK_MCP_GRANT or book:12=delete in BOOKSTACK_MCP_SCOPE"
)


@pytest.mark.parametrize(
    ("scope", "allow_delete", "warned"),
    [("shelf:3=write", True, True), ("shelf:3=delete", False, False), (None, True, False)],
)
async def test_serve_warns_that_allow_delete_does_nothing_with_a_scope(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    scope: str | None,
    allow_delete: bool,
    warned: bool,
) -> None:
    async def no_stdio(self: Any, **_kwargs: Any) -> None:
        return None

    monkeypatch.setattr(FastMCP, "run_stdio_async", no_stdio)
    use_handler(monkeypatch, scoped_handler())
    caplog.set_level(logging.INFO)
    entries = parse_scope(scope) if scope else None
    await cli.serve(settings().model_copy(update={"scope": entries, "allow_delete": allow_delete}))

    warnings = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    assert warnings == ([ALLOW_DELETE_IGNORED] if warned else [])


def test_check_warns_that_allow_delete_does_nothing_with_a_scope(
    env: None, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("BOOKSTACK_MCP_SCOPE", "shelf:3=write")
    monkeypatch.setenv("BOOKSTACK_MCP_ALLOW_DELETE", "true")
    use_handler(monkeypatch, scoped_handler())
    assert run_main(["check"]) == 0
    err = capsys.readouterr().err.splitlines()
    assert f"Warning: {ALLOW_DELETE_IGNORED}." in err
    assert "delete_item" not in next(line for line in err if line.startswith("Tools ("))


def after(seconds: float, answer: httpx2.Response) -> BookStackClient:
    """A client like the server's whose BookStack answers `answer` after `seconds`."""

    async def handler(_request: httpx2.Request) -> httpx2.Response:
        await asyncio.sleep(seconds)
        return answer

    return BookStackClient(BASE_URL, "id", "secret", transport=httpx2.MockTransport(handler))


def test_serve_reads_the_version_and_the_scope_within_one_deadline(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    # A silent BookStack holds up the handshake once, not once for the version and once more
    # for the scope's shelves.
    ready: list[float] = []
    build_server = cli.build_server

    def timed_build_server(*args: Any, **kwargs: Any) -> FastMCP:
        ready.append(asyncio.get_running_loop().time())  # startup is done reading BookStack
        return build_server(*args, **kwargs)

    async def no_stdio(self: Any, **_kwargs: Any) -> None:
        return None

    async def silent(_request: httpx2.Request) -> httpx2.Response:
        await asyncio.sleep(30)
        raise AssertionError("not reached")

    def silent_client(_settings: Settings, **_kwargs: Any) -> BookStackClient:
        transport = httpx2.MockTransport(silent)
        return BookStackClient(
            BASE_URL, "id", "secret", transport=transport, retry=RetryPolicy(max_attempts=1)
        )

    monkeypatch.setattr(FastMCP, "run_stdio_async", no_stdio)
    monkeypatch.setattr(cli, "make_client", silent_client)
    monkeypatch.setattr(cli, "build_server", timed_build_server)
    scoped = settings().model_copy(update={"scope": parse_scope("shelf:3=read")})

    async def serve() -> float:
        begun = asyncio.get_running_loop().time()
        await cli.serve(scoped)
        return begun

    begun = on_virtual_time(serve)

    # The limit in all; a limit for each would take twice as long.
    assert ready[0] - begun == pytest.approx(cli.SYSTEM_DEADLINE_S)
    warnings = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    assert any("did not answer /api/system" in message for message in warnings)
    assert any("BOOKSTACK_MCP_SCOPE could not be read" in message for message in warnings)


def test_serve_works_with_a_version_that_comes_after_the_startup_limit(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    # BookStack answers in 7 s: too late for the handshake, not too late for the session.
    built: list[dict[str, Any]] = []
    build_server = cli.build_server

    def recording_build_server(*args: Any, **kwargs: Any) -> FastMCP:
        built.append({"system": args[2], **kwargs})
        return build_server(*args, **kwargs)

    learned: list[tuple[float, Any]] = []

    async def stdio(self: Any, **_kwargs: Any) -> None:
        # The server runs; meanwhile it asks for the version again.
        system = await built[0]["late_system"]()
        learned.append((asyncio.get_running_loop().time(), system))

    monkeypatch.setattr(FastMCP, "run_stdio_async", stdio)
    monkeypatch.setattr(
        cli, "make_client", lambda *_a, **_kw: after(7, httpx2.Response(200, json=SYSTEM))
    )
    monkeypatch.setattr(cli, "build_server", recording_build_server)

    on_virtual_time(lambda: cli.serve(settings()))

    assert built[0]["system"].version_assumed
    [(answered, system)] = learned
    assert system.version == "v26.09.2"
    assert not system.version_assumed
    assert answered == pytest.approx(cli.SYSTEM_DEADLINE_S + 7)
    [warning] = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    assert "until it answers (asking again in the background" in warning


def ask_again_in_50_s(status: int) -> httpx2.Response:
    """A rate limit (429) or a server in maintenance (503) that says when to ask again."""
    message = "Too many requests" if status == 429 else "Down for maintenance"
    return httpx2.Response(
        status, json={"error": {"message": message}}, headers={"Retry-After": "50"}
    )


@pytest.mark.parametrize("status", [429, 503])
def test_serve_asks_again_only_when_the_startup_retry_after_ends(
    monkeypatch: pytest.MonkeyPatch, status: int
) -> None:
    # A 429 or 503 at startup asks for 50 s; startup stops waiting after 5 s, and the
    # background probe waits out the remaining 45 s instead of asking again at once.
    built: list[dict[str, Any]] = []
    build_server = cli.build_server
    requests: list[float] = []
    learned: list[tuple[float, Any]] = []

    def recording_build_server(*args: Any, **kwargs: Any) -> FastMCP:
        built.append(kwargs)
        return build_server(*args, **kwargs)

    async def stdio(self: Any, **_kwargs: Any) -> None:
        system = await built[0]["late_system"]()
        learned.append((asyncio.get_running_loop().time(), system))

    def handler(_request: httpx2.Request) -> httpx2.Response:
        requests.append(asyncio.get_running_loop().time())
        if requests[-1] < 50:
            return ask_again_in_50_s(status)
        return httpx2.Response(200, json=SYSTEM)

    def rate_limited_client(_settings: Settings, **kwargs: Any) -> BookStackClient:
        return BookStackClient(
            BASE_URL,
            "id",
            "secret",
            transport=httpx2.MockTransport(handler),
            retry=kwargs.get("retry"),
            clock=asyncio.get_running_loop().time,
        )

    monkeypatch.setattr(FastMCP, "run_stdio_async", stdio)
    monkeypatch.setattr(cli, "make_client", rate_limited_client)
    monkeypatch.setattr(cli, "build_server", recording_build_server)

    on_virtual_time(lambda: cli.serve(settings()))

    assert requests == [0, pytest.approx(50)]
    [(answered, system)] = learned
    assert answered == pytest.approx(50)
    assert system.version == "v26.09.2"


@pytest.mark.parametrize(
    "answer",
    [
        httpx2.Response(200, json=SYSTEM),
        httpx2.Response(200, json=SYSTEM | {"version": "dev-main"}),
        httpx2.Response(401, json={"error": {"message": "No token"}}),
    ],
    ids=["version", "not a version", "bad token"],
)
async def test_serve_does_not_ask_again_when_bookstack_answered_at_startup(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, answer: httpx2.Response
) -> None:
    built: list[dict[str, Any]] = []
    build_server = cli.build_server

    def recording_build_server(*args: Any, **kwargs: Any) -> FastMCP:
        built.append(kwargs)
        return build_server(*args, **kwargs)

    async def no_stdio(self: Any, **_kwargs: Any) -> None:
        return None

    monkeypatch.setattr(FastMCP, "run_stdio_async", no_stdio)
    use_handler(monkeypatch, lambda _request: answer)
    monkeypatch.setattr(cli, "build_server", recording_build_server)

    await cli.serve(settings())

    assert built[0]["late_system"] is None
    assert not any("asking again" in r.getMessage() for r in caplog.records)


def test_asking_again_gives_up_after_a_minute(caplog: pytest.LogCaptureFixture) -> None:
    async def ask() -> tuple[Any, float]:
        async with after(3600, httpx2.Response(200, json=SYSTEM)) as client:
            system = await cli.late_system(settings(), client)
        return system, asyncio.get_running_loop().time()

    system, gave_up = on_virtual_time(ask)

    assert system is None
    assert gave_up == pytest.approx(cli.LATE_SYSTEM_DEADLINE_S)
    [warning] = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    assert "within 60 s after startup either" in warning
    assert "keeping the assumed version v26.05.0" in warning


def ask_late(
    respond: Callable[[float, httpx2.Request], httpx2.Response],
) -> tuple[Any, float, list[float]]:
    """`late_system` against a BookStack that answers a request `respond(at, request)`, `at`
    seconds after it began asking: what it returns, when, and when it sent its requests."""
    requests: list[float] = []

    async def ask() -> tuple[Any, float, list[float]]:
        loop = asyncio.get_running_loop()

        def handler(request: httpx2.Request) -> httpx2.Response:
            requests.append(loop.time())
            return respond(loop.time(), request)

        async with BookStackClient(
            BASE_URL,
            "id",
            "secret",
            transport=httpx2.MockTransport(handler),
            retry=RetryPolicy(random=lambda: 0.0),
            clock=loop.time,
        ) as client:
            system = await cli.late_system(settings(), client)
        return system, loop.time(), requests

    return on_virtual_time(ask)


def ask_during_an_outage(until_s: float, answer: httpx2.Response) -> tuple[Any, float, list[float]]:
    """`ask_late` while BookStack refuses connections for `until_s` seconds, then answers
    `answer`."""

    def respond(at: float, request: httpx2.Request) -> httpx2.Response:
        if at < until_s:
            raise httpx2.ConnectError("connection refused", request=request)
        return answer

    return ask_late(respond)


def test_asking_again_waits_out_an_outage_within_the_minute() -> None:
    # A BookStack that comes up half a minute after the server, as one still starting does.
    system, answered, _ = ask_during_an_outage(30, httpx2.Response(200, json=SYSTEM))
    assert system is not None
    assert system.version == "v26.09.2"
    assert 30 <= answered < 35


def test_asking_again_gives_up_on_an_outage_after_a_minute(
    caplog: pytest.LogCaptureFixture,
) -> None:
    system, gave_up, requests = ask_during_an_outage(3600, httpx2.Response(200, json=SYSTEM))
    assert system is None
    assert gave_up == pytest.approx(cli.LATE_SYSTEM_DEADLINE_S)
    assert len(requests) > 10
    [warning] = [r for r in caplog.records if r.levelname == "WARNING"]
    assert "within 60 s after startup either" in warning.getMessage()
    assert "connect" in warning.getMessage().lower()  # the outage it kept meeting
    assert warning.__dict__["attempts"] > 3


def test_asking_again_stops_at_an_answer_asking_again_would_not_change() -> None:
    no_token = httpx2.Response(401, json={"error": {"message": "No token"}})
    system, stopped, requests = ask_during_an_outage(10, no_token)
    assert system is None
    assert len([at for at in requests if at >= 10]) == 1  # the refusal is not asked again
    assert stopped == requests[-1]


@pytest.mark.parametrize("status", [429, 503])
def test_asking_again_waits_as_long_as_retry_after_asks(status: int) -> None:
    # Longer than the client's own retry waits, so it hands the error straight back.
    slow_down = ask_again_in_50_s(status)

    def respond(at: float, _request: httpx2.Request) -> httpx2.Response:
        return slow_down if at < 1 else httpx2.Response(200, json=SYSTEM)

    system, answered, requests = ask_late(respond)
    assert system is not None
    assert system.version == "v26.09.2"
    assert len(requests) == 2
    assert requests[1] >= 50
    assert answered == requests[1]


async def test_asking_again_takes_an_answer_that_is_not_a_version_as_startup_does(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # BookStack answers on its own base URL (its APP_URL), not the one the server reaches it
    # on, with a version that is not a version number: the assumed version, on its base URL.
    dev = httpx2.Response(
        200, json=SYSTEM | {"version": "dev-main", "base_url": "https://wiki.example.com"}
    )
    async with client_for(lambda _request: dev) as client:
        late = await cli.late_system(settings(), client)
        at_startup = await cli.startup_system(settings(), client)
    assert late is not None
    assert late == at_startup
    assert late.version == "v26.05.0"
    assert late.version_assumed
    assert late.base_url == "https://wiki.example.com"
    warnings = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    assert len(warnings) == 2
    assert all("not a version number" in warning for warning in warnings)


HTTP_ENV = {
    "BOOKSTACK_MCP_TRANSPORT": "http",
    "BOOKSTACK_MCP_PUBLIC_URL": "https://mcp.example.com",
    "BOOKSTACK_MCP_OAUTH_ISSUER": "https://keycloak.example.com/realms/team",
}


def test_http_transport_refuses_to_start_without_a_public_url(
    env: None, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("BOOKSTACK_MCP_TRANSPORT", "http")
    served: list[str] = []
    monkeypatch.setattr(cli, "serve", lambda _settings: served.append("serve"))

    assert run_main([]) == 2

    captured = capsys.readouterr()
    assert captured.out == ""
    assert "needs BOOKSTACK_MCP_PUBLIC_URL" in captured.err
    assert served == []


@pytest.mark.parametrize(
    "public_url",
    [
        "https://mcp.example.com/mcp",
        "https://mcp.example.com?tenant=1",
        "https://mcp.example.com#top",
        "https://admin@mcp.example.com",
    ],
)
def test_the_web_ui_refuses_a_public_url_that_is_no_plain_origin(
    env: None,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    public_url: str,
) -> None:
    """Browsers send the origin alone; a public URL with more would refuse every UI form."""
    for name, value in HTTP_ENV.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("BOOKSTACK_MCP_PUBLIC_URL", public_url)
    monkeypatch.setenv("BOOKSTACK_MCP_DB_PATH", str(tmp_path / "store.sqlite3"))
    served: list[str] = []
    monkeypatch.setattr(cli, "serve", lambda _settings: served.append("serve"))

    assert run_main([]) == 2

    captured = capsys.readouterr()
    assert captured.out == ""
    assert "BOOKSTACK_MCP_PUBLIC_URL" in captured.err
    assert served == []


async def test_serve_over_http_with_oauth_and_health(
    env: None, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    for name, value in HTTP_ENV.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("BOOKSTACK_MCP_PORT", "8123")
    monkeypatch.setenv("BOOKSTACK_MCP_ALLOWED_HOSTS", "bookstack-mcp")
    runs: list[tuple[FastMCP, dict[str, Any]]] = []

    async def record_http(self: FastMCP, **kwargs: Any) -> None:
        runs.append((self, kwargs))

    async def no_stdio(self: Any, **_kwargs: Any) -> None:
        raise AssertionError("the HTTP transport must not run stdio")

    monkeypatch.setattr(FastMCP, "run_http_async", record_http)
    monkeypatch.setattr(FastMCP, "run_stdio_async", no_stdio)
    use_handler(monkeypatch, scoped_handler())
    caplog.set_level(logging.INFO)

    await cli.serve(Settings.load())

    [(mcp, kwargs)] = runs
    assert kwargs["transport"] == "http"
    assert kwargs["path"] == "/mcp"
    assert (kwargs["host"], kwargs["port"]) == ("127.0.0.1", 8123)
    assert kwargs["stateless_http"] is True
    assert kwargs["host_origin_protection"] is True
    assert kwargs["allowed_hosts"] == ["mcp.example.com", "bookstack-mcp"]
    assert kwargs["allowed_origins"] == ["https://mcp.example.com"]
    assert kwargs["uvicorn_config"]["access_log"] is False
    assert kwargs["uvicorn_config"]["log_config"] is None
    assert isinstance(mcp.auth, KeycloakAuthProvider)
    assert [str(s) for s in mcp.auth.authorization_servers] == [
        HTTP_ENV["BOOKSTACK_MCP_OAUTH_ISSUER"]
    ]
    assert [route.path for route in mcp._get_additional_http_routes()] == ["/health"]  # type: ignore[attr-defined]
    [start] = [
        r
        for r in caplog.records
        if r.getMessage() == "starting the MCP server over streamable HTTP"
    ]
    assert start.public_url == "https://mcp.example.com/mcp"  # type: ignore[attr-defined]
    assert start.issuer == HTTP_ENV["BOOKSTACK_MCP_OAUTH_ISSUER"]  # type: ignore[attr-defined]
    assert start.listen == "127.0.0.1:8123"  # type: ignore[attr-defined]


def _route_paths(mcp: FastMCP) -> set[str]:
    return {getattr(route, "path", "") for route in mcp._get_additional_http_routes()}


async def test_serve_over_http_opens_the_store_for_grant_tokens(
    env: None,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    tmp_path: Path,
) -> None:
    for name, value in HTTP_ENV.items():
        monkeypatch.setenv(name, value)
    db_path = tmp_path / "store.sqlite3"
    monkeypatch.setenv("BOOKSTACK_MCP_DB_PATH", str(db_path))
    runs: list[FastMCP] = []
    closed: list[Store] = []
    close = Store.close

    async def record_close(self: Store) -> None:
        closed.append(self)
        await close(self)

    async def record_http(self: FastMCP, **_kwargs: Any) -> None:
        assert closed == []  # open while the server runs
        runs.append(self)

    monkeypatch.setattr(FastMCP, "run_http_async", record_http)
    monkeypatch.setattr(Store, "close", record_close)
    use_handler(monkeypatch, scoped_handler())
    caplog.set_level(logging.INFO)

    await cli.serve(Settings.load())

    [mcp] = runs
    assert isinstance(mcp.auth, KeycloakAuthProvider)
    assert isinstance(mcp.auth.token_verifier, GrantTokenVerifier)
    assert "/admin/login" in _route_paths(mcp)  # the web UI comes with the store
    assert db_path.exists()
    assert len(closed) == 1
    [opened] = [r for r in caplog.records if r.getMessage() == "accounts store opened"]
    assert opened.count == 0  # type: ignore[attr-defined]
    [warning] = [r for r in caplog.records if "no admin account yet" in r.getMessage()]
    assert warning.levelno == logging.WARNING


async def test_serve_writes_pending_last_uses_before_closing_the_store(
    env: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    for name, value in HTTP_ENV.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("BOOKSTACK_MCP_DB_PATH", str(tmp_path / "store.sqlite3"))
    order: list[str] = []
    close = Store.close

    async def record_close(self: Store) -> None:
        order.append("close")
        await close(self)

    async def slow_touch(self: Store, grant_id: int, connection_id: int | None = None) -> None:
        await asyncio.sleep(0.05)
        order.append(f"touch {grant_id}")

    async def stop_with_a_write_pending(self: FastMCP, **_kwargs: Any) -> None:
        assert self.auth is not None
        verifier = self.auth.token_verifier
        assert isinstance(verifier, GrantTokenVerifier)
        verifier._touch(7, None)  # a token accepted just before the server stops

    monkeypatch.setattr(FastMCP, "run_http_async", stop_with_a_write_pending)
    monkeypatch.setattr(Store, "close", record_close)
    monkeypatch.setattr(Store, "touch_grant", slow_touch)
    use_handler(monkeypatch, scoped_handler())

    await cli.serve(Settings.load())

    assert order == ["touch 7", "close"]


async def test_serve_over_http_without_a_store_takes_no_grant_tokens(
    env: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name, value in HTTP_ENV.items():
        monkeypatch.setenv(name, value)
    runs: list[FastMCP] = []

    async def record_http(self: FastMCP, **_kwargs: Any) -> None:
        runs.append(self)

    monkeypatch.setattr(FastMCP, "run_http_async", record_http)
    use_handler(monkeypatch, scoped_handler())

    await cli.serve(Settings.load())

    [mcp] = runs
    assert isinstance(mcp.auth, KeycloakAuthProvider)
    assert not isinstance(mcp.auth.token_verifier, GrantTokenVerifier)
    assert not any(path.startswith("/admin") for path in _route_paths(mcp))


def test_a_store_that_cannot_be_opened_stops_startup(
    env: None,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    for name, value in HTTP_ENV.items():
        monkeypatch.setenv(name, value)
    db_path = tmp_path / "store.sqlite3"
    db_path.touch(mode=0o600)
    os.chmod(db_path, 0o644)
    monkeypatch.setenv("BOOKSTACK_MCP_DB_PATH", str(db_path))

    async def no_http(self: FastMCP, **_kwargs: Any) -> None:
        raise AssertionError("the server must not start")

    monkeypatch.setattr(FastMCP, "run_http_async", no_http)
    use_handler(monkeypatch, scoped_handler())

    assert run_main([]) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "0600" in captured.err


def test_a_store_error_while_serving_is_not_called_an_open_failure(
    env: None, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    async def failing_serve(_settings: Settings) -> None:
        raise StoreError("the store is closed")

    monkeypatch.setattr(cli, "serve", failing_serve)

    assert run_main([]) == 2
    err = capsys.readouterr().err
    assert "accounts store error: the store is closed" in err
    assert "could not be opened" not in err


async def test_serve_over_stdio_ignores_the_store(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, tmp_path: Path
) -> None:
    async def no_stdio(self: Any, **_kwargs: Any) -> None:
        return None

    monkeypatch.setattr(FastMCP, "run_stdio_async", no_stdio)
    use_handler(monkeypatch, scoped_handler())
    caplog.set_level(logging.INFO)
    db_path = tmp_path / "store.sqlite3"

    await cli.serve(settings().model_copy(update={"db_path": db_path}))

    assert not db_path.exists()
    [warning] = [r for r in caplog.records if "BOOKSTACK_MCP_DB_PATH" in r.getMessage()]
    assert warning.levelno == logging.WARNING


def test_health_check_is_not_held_up_by_a_low_rate_limit(
    env: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With BOOKSTACK_MCP_REQUESTS_PER_MINUTE=1, the check 10 s after the first must not wait
    for that limit (50 s more), time out and report a BookStack that answers as down."""
    for name, value in HTTP_ENV.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("BOOKSTACK_MCP_REQUESTS_PER_MINUTE", "1")

    def loop_time() -> float:
        return asyncio.get_running_loop().time()

    transport = httpx2.MockTransport(scoped_handler())
    client = functools.partial(BookStackClient, transport=transport, clock=loop_time)
    monkeypatch.setattr(cli, "BookStackClient", client)
    monkeypatch.setattr(cli, "Health", functools.partial(Health, clock=loop_time))
    answers: list[bool] = []

    async def check_twice(_mcp: FastMCP, _settings: Settings, health: Health) -> None:
        answers.append(await health.available())
        await asyncio.sleep(HEALTH_TTL_S)
        answers.append(await health.available())

    monkeypatch.setattr(cli, "run_http", check_twice)

    on_virtual_time(lambda: cli.serve(Settings.load()))

    assert answers == [True, True]


def test_check_names_the_http_transport(
    env: None, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    for name, value in HTTP_ENV.items():
        monkeypatch.setenv(name, value)
    use_handler(monkeypatch, scoped_handler())

    assert run_main(["check"]) == 0

    err = capsys.readouterr().err
    assert "Transport: http at https://mcp.example.com/mcp" in err
    assert "OAuth issuer: https://keycloak.example.com/realms/team" in err


def test_check_reports_the_accounts_store(
    env: None,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    db = tmp_path / "store.sqlite3"
    monkeypatch.setenv("BOOKSTACK_MCP_DB_PATH", str(db))
    monkeypatch.setenv("BOOKSTACK_MCP_TRANSPORT", "http")
    monkeypatch.setenv("BOOKSTACK_MCP_PUBLIC_URL", "https://mcp.example.com")
    monkeypatch.setenv("BOOKSTACK_MCP_OAUTH_ISSUER", "https://keycloak.example.com/realms/x")
    use_handler(monkeypatch, ok_handler)
    assert run_main(["check"]) == 0
    err = capsys.readouterr().err
    assert f"Accounts store: {db} (store file not created yet; created at startup)" in err
    assert not db.exists()
    assert "no effect over stdio" not in err


def test_check_reports_an_existing_store(
    env: None,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from bookstack_mcp.accounts.store import Store

    db = tmp_path / "store.sqlite3"

    async def create() -> None:
        await (await Store.open(db)).close()

    asyncio.run(create())
    monkeypatch.setenv("BOOKSTACK_MCP_DB_PATH", str(db))
    use_handler(monkeypatch, ok_handler)
    assert run_main(["check"]) == 0
    assert (
        f"Accounts store: {db} (schema {len(MIGRATIONS)}, 0 users, no admin: run bookstack-mcp"
        " admin create)" in capsys.readouterr().err
    )


def test_check_leaves_an_old_schema_alone(
    env: None,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import sqlite3

    db = tmp_path / "store.sqlite3"
    db.touch(mode=0o600)
    monkeypatch.setenv("BOOKSTACK_MCP_DB_PATH", str(db))
    use_handler(monkeypatch, ok_handler)
    assert run_main(["check"]) == 0
    assert (
        f"schema 0; this version migrates to {len(MIGRATIONS)} at startup"
        in capsys.readouterr().err
    )
    with sqlite3.connect(db) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM sqlite_master").fetchone()[0] == 0


def test_check_fails_for_a_newer_schema(
    env: None,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import sqlite3

    db = tmp_path / "store.sqlite3"
    db.touch(mode=0o600)
    with sqlite3.connect(db) as conn:
        conn.execute("PRAGMA user_version = 99")
    monkeypatch.setenv("BOOKSTACK_MCP_DB_PATH", str(db))
    use_handler(monkeypatch, ok_handler)
    assert run_main(["check"]) == 1
    assert "newer" in capsys.readouterr().err


def test_check_warns_that_the_store_has_no_effect_over_stdio(
    env: None,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("BOOKSTACK_MCP_DB_PATH", str(tmp_path / "store.sqlite3"))
    use_handler(monkeypatch, ok_handler)
    assert run_main(["check"]) == 0
    assert "Warning: BOOKSTACK_MCP_DB_PATH has no effect over stdio" in capsys.readouterr().err


def test_check_fails_for_an_unusable_store(
    env: None,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("BOOKSTACK_MCP_DB_PATH", str(tmp_path / "nope" / "store.sqlite3"))
    use_handler(monkeypatch, ok_handler)
    assert run_main(["check"]) == 1
    assert "Check failed:" in capsys.readouterr().err
