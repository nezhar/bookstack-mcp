"""The compose example, `deploy/compose.yml`, through its Caddy.

The image job of the integration workflow writes the secret files as the README says and starts
the example with `tests/image/compose.ci.yml` on top: Caddy serves `https://localhost` with a
certificate from its own CA (so the checks skip verification, as `curl -k` would), published on
the host's port 18443, and the server reaches the BookStack fixture through the host.

Skipped unless ``RUN_IMAGE=1``. ``BSMCP_COMPOSE_CONTAINER`` names the server's container
(default ``bookstack-mcp-bookstack-mcp-1``). The last test stops it.
"""

from __future__ import annotations

import os
import socket
import ssl
import subprocess
import time

import httpx2
import pytest

pytestmark = pytest.mark.skipif(
    os.environ.get("RUN_IMAGE") != "1",
    reason="needs deploy/compose.yml started as the image job starts it; set RUN_IMAGE=1",
)

CONTAINER = os.environ.get("BSMCP_COMPOSE_CONTAINER", "bookstack-mcp-bookstack-mcp-1")
PUBLIC_URL = "https://localhost"
CADDY = ("127.0.0.1", 18443)
"""Where `tests/image/compose.ci.yml` publishes Caddy's port 443."""
READY_TIMEOUT_S = 120.0
STOP_WITHIN_S = 5.0
BODY_LIMIT = 15_000_000
"""`request_body { max_size 15MB }` in the Caddyfiles: 15 MB, not MiB."""
INITIALIZE = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-06-18",
        "capabilities": {},
        "clientInfo": {"name": "test", "version": "1"},
    },
}
MCP_HEADERS = {"Accept": "application/json, text/event-stream"}


def docker(*args: str) -> subprocess.CompletedProcess[str]:
    """Run the docker CLI; the caller checks the outcome."""
    cmd = ["docker", *args]
    return subprocess.run(  # noqa: S603 - fixed argument list, no shell
        cmd, capture_output=True, text=True, timeout=120, check=False
    )


def through_caddy() -> httpx2.Client:
    """A client for Caddy's `https://localhost`, whose certificate comes from Caddy's own CA:
    it connects to the published port, but names the host as a client of port 443 does."""
    return httpx2.Client(
        base_url=f"https://localhost:{CADDY[1]}",
        headers={"Host": "localhost"},
        verify=False,
        trust_env=False,
        timeout=10,
    )


@pytest.fixture(scope="module", autouse=True)
def caddy() -> None:
    """Wait until `/health` answers 200 through Caddy."""
    deadline = time.monotonic() + READY_TIMEOUT_S
    last = "no answer"
    with through_caddy() as http:
        while True:
            try:
                status = http.get("/health").status_code
            except httpx2.TransportError as exc:
                last = type(exc).__name__
            else:
                if status == 200:
                    return
                last = f"/health {status}"
            if time.monotonic() > deadline:
                logs = docker("logs", "--tail", "50", CONTAINER).stderr
                pytest.fail(
                    f"not ready within {READY_TIMEOUT_S:g} s ({last}):\n{logs}", pytrace=False
                )
            time.sleep(2)


def test_health_through_caddy() -> None:
    with through_caddy() as http:
        response = http.get("/health")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_mcp_without_a_token_gets_401_through_caddy() -> None:
    with through_caddy() as http:
        response = http.post("/mcp", json=INITIALIZE, headers=MCP_HEADERS)

    assert response.status_code == 401
    metadata = f"{PUBLIC_URL}/.well-known/oauth-protected-resource/mcp"
    assert f'resource_metadata="{metadata}"' in response.headers["WWW-Authenticate"]


def test_redirect_keeps_https_as_the_server_trusts_caddy() -> None:
    """The server redirects `/mcp/` to `/mcp` with the scheme Caddy forwards: `https` only when
    `FORWARDED_ALLOW_IPS` names Caddy's address."""
    with through_caddy() as http:
        response = http.get("/mcp/")

    assert response.status_code == 307
    assert response.headers["Location"] == f"{PUBLIC_URL}/mcp"


def test_a_body_over_15_mb_gets_413_from_caddy() -> None:
    """Caddy refuses a Content-Length over its limit before it reads the body or asks the
    server, so the request goes without one: a raw HTTP/1.1 request over TLS."""
    context = ssl.create_default_context()
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    head = (
        "POST /mcp HTTP/1.1\r\nHost: localhost\r\nContent-Type: application/json\r\n"
        f"Content-Length: {BODY_LIMIT + 1}\r\nConnection: close\r\n\r\n"
    )
    with (
        socket.create_connection(CADDY, timeout=10) as raw,
        context.wrap_socket(raw, server_hostname="localhost") as tls,
    ):
        tls.sendall(head.encode("ascii"))
        status_line = tls.recv(4096).split(b"\r\n", 1)[0]

    assert status_line.split(b" ", 2)[:2] == [b"HTTP/1.1", b"413"], status_line


def test_compose_runs_the_server_locked_down() -> None:
    inspect = docker(
        "inspect",
        "--format",
        "{{.HostConfig.ReadonlyRootfs}} {{.HostConfig.Init}} {{.HostConfig.CapDrop}} "
        "{{.HostConfig.SecurityOpt}} {{.HostConfig.Tmpfs}} {{len .HostConfig.PortBindings}}",
        CONTAINER,
    )

    assert inspect.stdout.split() == [
        "true",
        "true",
        "[ALL]",
        "[no-new-privileges:true]",
        "map[/tmp:size=16m]",
        "0",
    ], inspect.stderr


def test_secrets_are_files_only_the_server_user_reads() -> None:
    for name in ("bookstack_token_id", "bookstack_token_secret"):
        stat = docker("exec", CONTAINER, "stat", "-c", "%u %g %a", f"/run/secrets/{name}")
        assert stat.stdout.split() == ["10001", "10001", "400"], (name, stat.stderr)
    env = docker("inspect", "--format", "{{json .Config.Env}}", CONTAINER).stdout
    assert "BOOKSTACK_TOKEN_ID=" not in env
    assert "BOOKSTACK_TOKEN_SECRET=" not in env


def test_init_is_pid_1_and_the_server_stops_promptly() -> None:
    """Last: stops the server. Docker's init passes SIGTERM on to it."""
    comm = docker("exec", CONTAINER, "cat", "/proc/1/comm")
    assert comm.stdout.strip() == "docker-init", comm.stderr

    started = time.monotonic()
    stop = docker("stop", "--time", "20", CONTAINER)
    elapsed = time.monotonic() - started

    assert stop.returncode == 0, stop.stderr
    assert elapsed < STOP_WITHIN_S, f"docker stop took {elapsed:.1f} s"
