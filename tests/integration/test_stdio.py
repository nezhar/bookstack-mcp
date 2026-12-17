"""`uv run bookstack-mcp` over stdio: stdout carries nothing but JSON-RPC messages."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import sys
import time
from pathlib import Path
from typing import Any

import pytest
from mcp_types import LATEST_PROTOCOL_VERSION

from .conftest import BookStackInstance

pytestmark = pytest.mark.integration

REPO_ROOT = Path(__file__).resolve().parents[2]
TIMEOUT_S = 60.0
LINE_LIMIT = 16 * 1024 * 1024
"""Longest stdout line this test reads. Each message is one line, and `tools/list` with every
toolset is larger than asyncio's default limit of 64 KiB."""


async def _send(process: asyncio.subprocess.Process, message: dict[str, Any]) -> None:
    assert process.stdin is not None
    process.stdin.write(json.dumps(message).encode() + b"\n")
    await process.stdin.drain()


async def _read_until(
    process: asyncio.subprocess.Process, request_id: int, lines: list[bytes]
) -> dict[str, Any]:
    assert process.stdout is not None
    while True:
        line = await asyncio.wait_for(process.stdout.readline(), TIMEOUT_S)
        if not line:
            raise AssertionError("the server closed stdout before answering")
        lines.append(line)
        message = json.loads(line)
        if message.get("id") == request_id:
            return dict(message)


async def test_stdout_carries_only_json_rpc(bookstack: BookStackInstance, tmp_path: Path) -> None:
    uv = shutil.which("uv")
    assert uv is not None, "uv must be on PATH"
    # An empty env file, so that a developer's .env in the repository changes nothing.
    no_settings = tmp_path / "empty.env"
    no_settings.write_text("", encoding="utf-8")
    env = os.environ | {
        "BOOKSTACK_URL": bookstack.base_url,
        "BOOKSTACK_TOKEN_ID": bookstack.admin.token_id,
        "BOOKSTACK_TOKEN_SECRET": bookstack.admin.token_secret,
        "BOOKSTACK_MCP_TOOLSETS": "core,structure,collab,files,admin",
        "BOOKSTACK_MCP_LOG_LEVEL": "DEBUG",
        "BOOKSTACK_MCP_ENV_FILE": str(no_settings),
    }
    process = await asyncio.create_subprocess_exec(
        uv,
        "run",
        "bookstack-mcp",
        cwd=REPO_ROOT,
        env=env,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        limit=LINE_LIMIT,
    )
    lines: list[bytes] = []
    try:
        await _send(
            process,
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": LATEST_PROTOCOL_VERSION,
                    "capabilities": {},
                    "clientInfo": {"name": "stdio-test", "version": "0"},
                },
            },
        )
        initialized = await _read_until(process, 1, lines)
        assert initialized["result"]["serverInfo"]["name"] == "bookstack-mcp"
        await _send(process, {"jsonrpc": "2.0", "method": "notifications/initialized"})
        await _send(process, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        listed = await _read_until(process, 2, lines)
        assert isinstance(listed["result"]["tools"], list)
    finally:
        assert process.stdin is not None
        process.stdin.close()
        try:
            rest, stderr = await asyncio.wait_for(process.communicate(), TIMEOUT_S)
        except TimeoutError:
            process.kill()
            rest, stderr = await process.communicate()

    lines.extend(line for line in rest.splitlines(keepends=True) if line.strip())
    for line in lines:
        message = json.loads(line)
        assert message.get("jsonrpc") == "2.0", line
    # Logs went to stderr as JSON lines.
    log_lines = [line for line in stderr.decode().splitlines() if line.startswith("{")]
    assert any(
        json.loads(line)["msg"] == "starting the MCP server over stdio" for line in log_lines
    )


STARTUP_LIMIT_S = 10.0
"""Some MCP clients give a server 10 s to answer `initialize`."""


async def _never_answer(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    await reader.read()  # until the server under test goes away
    writer.close()


@pytest.mark.parametrize("scope", [None, "shelf:3=read"])
async def test_a_bookstack_that_never_answers_does_not_hold_up_the_handshake(
    tmp_path: Path, scope: str | None
) -> None:
    # With a shelf in the scope, the server also reads the shelf before it answers; the
    # version and the shelf share one startup deadline.
    hanging = await asyncio.start_server(_never_answer, "127.0.0.1", 0)
    port = hanging.sockets[0].getsockname()[1]
    env = os.environ | {
        "BOOKSTACK_URL": f"http://127.0.0.1:{port}",
        "BOOKSTACK_TOKEN_ID": "id",
        "BOOKSTACK_TOKEN_SECRET": "secret",
    }
    env.pop("BOOKSTACK_MCP_SCOPE", None)
    env.pop("BOOKSTACK_MCP_ENV_FILE", None)
    if scope is not None:
        env["BOOKSTACK_MCP_SCOPE"] = scope
    started = time.monotonic()
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "bookstack_mcp",
        cwd=tmp_path,
        env=env,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        await _send(
            process,
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": LATEST_PROTOCOL_VERSION,
                    "capabilities": {},
                    "clientInfo": {"name": "stdio-test", "version": "0"},
                },
            },
        )
        initialized = await _read_until(process, 1, [])
        elapsed = time.monotonic() - started
    finally:
        assert process.stdin is not None
        process.stdin.close()
        try:
            _, stderr = await asyncio.wait_for(process.communicate(), TIMEOUT_S)
        except TimeoutError:
            process.kill()
            _, stderr = await process.communicate()
        hanging.close()
        await hanging.wait_closed()
    assert initialized["result"]["serverInfo"]["name"] == "bookstack-mcp"
    assert elapsed < STARTUP_LIMIT_S, f"initialize was answered after {elapsed:.1f} s"
    assert "did not answer /api/system" in stderr.decode()
    if scope is not None:
        assert "the shelves in BOOKSTACK_MCP_SCOPE could not be read" in stderr.decode()
