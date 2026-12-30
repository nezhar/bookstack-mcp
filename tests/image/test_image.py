"""The Docker image as a running container.

The image job of the integration workflow builds the image and starts it (step "Start the
image") as `deploy/compose.yml` runs it: read-only with a tmpfs at `/tmp`, without capabilities,
the BookStack token read from files. It runs on the host network, so that its public URL
`http://localhost:8000` and the Keycloak realm at `localhost:8080` are loopback, where plain
http is allowed; it serves the BookStack fixture and accepts tokens of the Keycloak test realm
(`tests/keycloak`).

Skipped unless ``RUN_IMAGE=1``. ``BSMCP_IMAGE`` names the image (default ``bookstack-mcp:ci``),
``BSMCP_IMAGE_CONTAINER`` the running container (default ``bsmcp-image``).
"""

from __future__ import annotations

import os
import subprocess
import time

import httpx2
import pytest
from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport
from keycloak.test_keycloak import ISSUER, keycloak_token

from bookstack_mcp import __version__

pytestmark = pytest.mark.skipif(
    os.environ.get("RUN_IMAGE") != "1",
    reason="needs the Docker image running as the image job starts it; set RUN_IMAGE=1",
)

IMAGE = os.environ.get("BSMCP_IMAGE", "bookstack-mcp:ci")
CONTAINER = os.environ.get("BSMCP_IMAGE_CONTAINER", "bsmcp-image")
SERVER_URL = "http://localhost:8000"
METADATA_URL = f"{SERVER_URL}/.well-known/oauth-protected-resource/mcp"
READY_TIMEOUT_S = 300.0
HEALTHY_TIMEOUT_S = 150.0
UID = "10001"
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


def container_logs() -> str:
    return docker("logs", "--tail", "50", CONTAINER).stderr


@pytest.fixture(scope="module", autouse=True)
def server() -> None:
    """Wait until Keycloak serves the test realm and the server's `/health` answers 200, which
    needs BookStack to answer with the token from the files."""
    deadline = time.monotonic() + READY_TIMEOUT_S
    last = "no answer"
    with httpx2.Client(trust_env=False, timeout=5) as http:
        while True:
            running = docker("inspect", "--format", "{{.State.Running}}", CONTAINER)
            if running.stdout.strip() != "true":
                pytest.fail(
                    f"{CONTAINER} is not running: {running.stderr}\n{container_logs()}",
                    pytrace=False,
                )
            try:
                realm = http.get(f"{ISSUER}/.well-known/openid-configuration").status_code
                health = http.get(f"{SERVER_URL}/health").status_code
            except httpx2.TransportError as exc:
                last = type(exc).__name__
            else:
                if realm == 200 and health == 200:
                    return
                last = f"realm {realm}, /health {health}"
            if time.monotonic() > deadline:
                pytest.fail(
                    f"not ready within {READY_TIMEOUT_S:g} s ({last}):\n{container_logs()}",
                    pytrace=False,
                )
            time.sleep(2)


def test_health_says_bookstack_answers() -> None:
    response = httpx2.get(f"{SERVER_URL}/health", trust_env=False, timeout=10)

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


async def test_keycloak_token_lists_the_tools() -> None:
    token = keycloak_token()

    transport = StreamableHttpTransport(f"{SERVER_URL}/mcp", auth=token)
    async with Client(transport) as mcp:
        tools = {tool.name for tool in await mcp.list_tools()}

    assert {"search", "read_page", "edit_page"} <= tools


def test_request_without_a_token_gets_401_naming_the_realm() -> None:
    with httpx2.Client(trust_env=False, timeout=10) as http:
        refused = http.post(f"{SERVER_URL}/mcp", json=INITIALIZE, headers=MCP_HEADERS)
        metadata = http.get(METADATA_URL)

    assert refused.status_code == 401
    assert f'resource_metadata="{METADATA_URL}"' in refused.headers["WWW-Authenticate"]
    assert metadata.status_code == 200
    assert metadata.json()["authorization_servers"] == [ISSUER]


def test_server_runs_as_uid_10001() -> None:
    exec_user = docker("exec", CONTAINER, "id", "-u")
    status = docker("exec", CONTAINER, "cat", "/proc/1/status")

    assert exec_user.stdout.strip() == UID, exec_user.stderr
    [uids] = [line.split()[1:] for line in status.stdout.splitlines() if line.startswith("Uid:")]
    assert uids == [UID] * 4  # real, effective, saved and filesystem uid of the server process


@pytest.mark.parametrize("user", [UID, "0"])
def test_root_filesystem_is_read_only_for_every_user(user: str) -> None:
    readonly = docker("inspect", "--format", "{{.HostConfig.ReadonlyRootfs}}", CONTAINER)
    assert readonly.stdout.strip() == "true"
    for path in ("/probe", "/app/probe", "/app/.venv/bin/probe", "/etc/probe", "/run/probe"):
        write = docker("exec", "--user", user, CONTAINER, "touch", path)
        assert write.returncode != 0, path
        assert "Read-only file system" in write.stderr, (path, write.stderr)


def test_tmp_is_writable() -> None:
    write = docker("exec", CONTAINER, "sh", "-c", "echo probe > /tmp/probe && rm /tmp/probe")

    assert write.returncode == 0, write.stderr


def test_docker_healthcheck_turns_healthy() -> None:
    deadline = time.monotonic() + HEALTHY_TIMEOUT_S
    status = ""
    while time.monotonic() < deadline:
        status = docker("inspect", "--format", "{{.State.Health.Status}}", CONTAINER).stdout
        if status.strip() == "healthy":
            return
        time.sleep(3)
    pytest.fail(f"the HEALTHCHECK says {status.strip()!r} after {HEALTHY_TIMEOUT_S:g} s")


def _store_path() -> str | None:
    """`BOOKSTACK_MCP_DB_PATH` of the running container, which only some runs set."""
    env = docker("inspect", "--format", "{{range .Config.Env}}{{println .}}{{end}}", CONTAINER)
    for line in env.stdout.splitlines():
        if line.startswith("BOOKSTACK_MCP_DB_PATH="):
            return line.partition("=")[2]
    return None


def _store_path_or_skip() -> str:
    path = _store_path()
    if path is None:
        pytest.skip("the container runs without BOOKSTACK_MCP_DB_PATH")
    return path


def test_admin_login_page_answers() -> None:
    _store_path_or_skip()
    response = httpx2.get(f"{SERVER_URL}/admin/login", trust_env=False, timeout=10)

    assert response.status_code == 200
    assert "content-security-policy" in response.headers


def test_the_store_is_created_in_data() -> None:
    path = _store_path_or_skip()
    assert path == "/data/bookstack-mcp.sqlite3"

    info = docker("exec", CONTAINER, "stat", "-c", "%u %a", path)

    assert info.returncode == 0, info.stderr
    assert info.stdout.strip() == f"{UID} 600"


def test_image_holds_the_package_but_no_dev_tools_compilers_or_uv_cache() -> None:
    """In a fresh container of the image, as root with Docker's default capabilities, so that
    nothing is hidden by file permissions. Printed only when something is wrong: a tool found,
    a uv cache (it holds `archive-v0`, unpacked wheels), the project's sources, the standard
    library without bytecode."""
    script = (
        "for tool in gcc cc c++ g++ clang make uv uvx pytest ruff mypy; do command -v $tool; done; "
        "find / -xdev -type d \\( -path '*/.cache/uv' -o -name 'archive-v[0-9]*' \\) -print; "
        "test -e /app/src && echo /app/src; "
        "test -e \"$(python -c 'import json; print(json.__cached__)')\" || echo no stdlib .pyc; "
        "python -c 'import bookstack_mcp; print(bookstack_mcp.__file__)'; "
        "bookstack-mcp --version"
    )
    run = docker(
        "run", "--rm", "--network", "none", "--user", "0", "--entrypoint", "sh", IMAGE, "-c", script
    )

    package = "/app/.venv/lib/python3.12/site-packages/bookstack_mcp/__init__.py"
    assert run.stdout.splitlines() == [package], run.stdout
    assert run.stderr.splitlines()[-1:] == [f"bookstack-mcp {__version__}"], run.stderr


def test_the_server_user_can_change_nothing_in_the_code_even_on_a_writable_root() -> None:
    """A fresh container of the image without --read-only, as the server's user: no file or
    directory of the environment or of Python is writable for it, whatever its mode or owner."""
    run = docker(
        "run", "--rm", "--network", "none", "--user", f"{UID}:{UID}", "--entrypoint", "find",
        IMAGE, "/app", "/usr/local", "-xdev", "!", "-type", "l", "-writable", "-print",
    )  # fmt: skip

    assert (run.returncode, run.stdout, run.stderr) == (0, "", "")
