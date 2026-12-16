"""FastMCP's own settings ignore a `.env` file in the working directory.

FastMCP reads its FASTMCP_* settings once, when it is first imported: from the environment and
from the file FASTMCP_ENV_FILE names, `.env` in the working directory by default. The package
points FASTMCP_ENV_FILE at the null device before any of its modules imports fastmcp, unless
the environment sets it. That happens at import, so each test starts a fresh interpreter in a
directory holding a `.env`.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

# Imports the server the way its entry points do, then shows one FastMCP setting.
SHOW_SETTING = "import bookstack_mcp.__main__, fastmcp; print(fastmcp.settings.mask_error_details)"

MASK_ERRORS = "FASTMCP_MASK_ERROR_DETAILS=true\n"


def run(
    cwd: Path, *args: str, env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    """Run a fresh interpreter in `cwd`, without FastMCP, BookStack or proxy variables."""
    environ = {
        name: value
        for name, value in os.environ.items()
        if not name.startswith(("FASTMCP_", "BOOKSTACK_")) and not name.lower().endswith("_proxy")
    }
    return subprocess.run(  # noqa: S603 - the test's own interpreter and arguments, no shell
        [sys.executable, *args],
        cwd=cwd,
        env={**environ, **(env or {})},
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )


class FakeBookStack(BaseHTTPRequestHandler):
    """Answers the two calls `check` makes before it lists the tools."""

    def do_GET(self) -> None:
        if self.path == "/api/system":
            answer: dict[str, object] = {
                "version": "v26.09.2",
                "instance_id": "abc",
                "app_name": "BookStack",
                "app_logo": None,
                "base_url": f"http://{self.headers['Host']}",
            }
        else:
            answer = {"data": [], "total": 0}
        body = json.dumps(answer).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: object) -> None:
        pass


@pytest.fixture
def bookstack() -> Iterator[str]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), FakeBookStack)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def test_dotenv_in_the_working_directory_does_not_change_fastmcp_settings(tmp_path: Path) -> None:
    (tmp_path / ".env").write_text(MASK_ERRORS, encoding="utf-8")
    result = run(tmp_path, "-c", SHOW_SETTING)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "False"


def test_fastmcp_env_file_set_in_the_environment_is_still_read(tmp_path: Path) -> None:
    (tmp_path / ".env").write_text(MASK_ERRORS, encoding="utf-8")
    (tmp_path / "fastmcp.env").write_text(MASK_ERRORS, encoding="utf-8")
    unnamed = run(tmp_path, "-c", SHOW_SETTING)
    named = run(
        tmp_path, "-c", SHOW_SETTING, env={"FASTMCP_ENV_FILE": str(tmp_path / "fastmcp.env")}
    )
    assert (unnamed.returncode, named.returncode) == (0, 0), unnamed.stderr + named.stderr
    assert (unnamed.stdout.strip(), named.stdout.strip()) == ("False", "True")


def test_dotenv_that_is_not_utf8_does_not_stop_check(tmp_path: Path, bookstack: str) -> None:
    (tmp_path / ".env").write_bytes(b"NOTE=caf\xe9\n")
    result = run(
        tmp_path,
        "-m",
        "bookstack_mcp",
        "check",
        env={"BOOKSTACK_URL": bookstack, "BOOKSTACK_TOKEN_ID": "id", "BOOKSTACK_TOKEN_SECRET": "x"},
    )
    assert result.returncode == 0, result.stderr
    assert "Traceback" not in result.stderr
    assert "Note: the .env file in the working directory could not be read" in result.stderr
    assert "BookStack version: v26.09.2" in result.stderr
