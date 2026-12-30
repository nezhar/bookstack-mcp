"""The VibePod loopback forwarder and the SessionStart hook that starts it."""

import asyncio
import importlib.util
import json
import os
import socket
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest

ROOT = Path(__file__).parents[2]


def _load_forwarder() -> ModuleType:
    path = ROOT / "deploy" / "local" / "vibepod_forward.py"
    spec = importlib.util.spec_from_file_location("vibepod_forward", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


forward = _load_forwarder()


def test_parse_route() -> None:
    assert forward.parse_route("8000=bookstack-mcp:8000") == (8000, "bookstack-mcp", 8000)


@pytest.mark.parametrize(
    "spec", ["8000", "8000=bookstack-mcp", "8000=:80", "x=host:80", "0=host:80", "80=host:70000"]
)
def test_parse_route_rejects_malformed(spec: str) -> None:
    with pytest.raises(ValueError):
        forward.parse_route(spec)


async def test_forwards_a_request_and_its_reply() -> None:
    async def upstream(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        request = await reader.read()  # until the client's half-close
        writer.write(b"reply:" + request)
        await writer.drain()
        writer.close()

    target = await asyncio.start_server(upstream, "127.0.0.1", 0)
    target_port = target.sockets[0].getsockname()[1]
    (listener,) = await forward.serve([(0, "127.0.0.1", target_port)])
    listen_host, listen_port = listener.sockets[0].getsockname()[:2]
    assert listen_host == "127.0.0.1"
    try:
        reader, writer = await asyncio.open_connection("127.0.0.1", listen_port)
        writer.write(b"GET /health")
        writer.write_eof()
        assert await asyncio.wait_for(reader.read(), 5) == b"reply:GET /health"
        writer.close()
    finally:
        listener.close()
        target.close()


async def test_closes_the_client_when_the_target_is_unreachable() -> None:
    probe = await asyncio.start_server(lambda r, w: None, "127.0.0.1", 0)
    dead_port = probe.sockets[0].getsockname()[1]
    probe.close()
    await probe.wait_closed()
    (listener,) = await forward.serve([(0, "127.0.0.1", dead_port)])
    try:
        reader, writer = await asyncio.open_connection(
            "127.0.0.1", listener.sockets[0].getsockname()[1]
        )
        assert await asyncio.wait_for(reader.read(), 5) == b""
        writer.close()
    finally:
        listener.close()


def test_session_start_hook_runs_the_forwarder_script() -> None:
    settings = json.loads((ROOT / ".claude" / "settings.json").read_text())
    (entry,) = settings["hooks"]["SessionStart"]
    assert entry["matcher"] == "startup|resume"  # a resumed session runs in a new container too
    (hook,) = entry["hooks"]
    assert hook["command"] == '"$CLAUDE_PROJECT_DIR"/deploy/local/vibepod-forward-hook.sh'
    script = ROOT / "deploy" / "local" / "vibepod-forward-hook.sh"
    assert os.access(script, os.X_OK)


def test_hook_forwards_only_the_stack_ports_on_loopback() -> None:
    script = (ROOT / "deploy" / "local" / "vibepod-forward-hook.sh").read_text()
    assert "8000=bookstack-mcp:8000 8080=bookstack-keycloak:8080" in script
    assert "[ -f /.dockerenv ] || exit 0" in script
    assert script.rstrip().endswith("exit 0")


def test_hook_does_nothing_where_the_stack_name_does_not_resolve(tmp_path: Path) -> None:
    # On a developer machine or CI runner, bookstack-mcp does not resolve (or there is no
    # /.dockerenv): the hook exits 0 at once and leaves nothing running.
    result = subprocess.run(  # noqa: S603 - the repository's own script, no shell input
        ["/bin/sh", str(ROOT / "deploy" / "local" / "vibepod-forward-hook.sh")],
        env={"PATH": os.defpath, "TMPDIR": str(tmp_path)},
        capture_output=True,
        timeout=10,
        check=False,
    )
    assert result.returncode == 0
    if not Path("/.dockerenv").exists() or not _resolves("bookstack-mcp"):
        assert not (tmp_path / "bookstack-mcp-vibepod-forward.log").exists()


def _resolves(name: str) -> bool:
    try:
        socket.getaddrinfo(name, None)
    except OSError:
        return False
    return True
