"""The local Compose stack is one server with its own sign-in."""

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).parents[2]


@pytest.mark.parametrize("source", ["exports", "dotenv", "both"])
def test_compose_resolves_bookstack_settings_from_exports_or_dotenv(
    tmp_path: Path, source: str
) -> None:
    if docker := shutil.which("docker"):
        command = [docker, "compose"]
    elif standalone := shutil.which("docker-compose"):
        command = [standalone]
    else:
        pytest.skip("needs Docker Compose (config validation only; no daemon)")
    compose = tmp_path / "compose.yaml"
    compose.write_text((ROOT / "compose.yaml").read_text())
    settings = {
        "BOOKSTACK_URL": "https://bookstack.example.test",
        "BOOKSTACK_TOKEN_ID": "test-only-id",
        "BOOKSTACK_TOKEN_SECRET": "test-only-secret",
        "BOOKSTACK_MCP_TOOLSETS": "core,structure",
    }
    # Do not read real host settings or credentials during config validation.
    env = {"PATH": os.defpath, "HOME": str(Path.home())}
    if source != "exports":
        values = settings if source == "dotenv" else dict.fromkeys(settings, "overridden")
        (tmp_path / ".env").write_text(
            "".join(f"{key}={value}\n" for key, value in values.items())
            + "BOOKSTACK_MCP_SCOPE=book:1=read\n"
        )
    if source != "dotenv":
        env.update(settings)
    result = subprocess.run(  # noqa: S603 - trusted Compose CLI, no shell
        [*command, "-f", str(compose), "config", "--format", "json"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    services = json.loads(result.stdout)["services"]
    resolved = services["bookstack-mcp"]["environment"]
    assert {key: resolved[key] for key in settings} == settings
    assert resolved["BOOKSTACK_MCP_PUBLIC_URL"] == "http://bookstack-mcp.localhost:8000"
    assert "BOOKSTACK_MCP_OAUTH_ISSUER" not in resolved
    if source != "exports":
        assert resolved["BOOKSTACK_MCP_SCOPE"] == "book:1=read"


def test_local_compose_is_one_service_with_built_in_sign_in() -> None:
    services = yaml.safe_load((ROOT / "compose.yaml").read_text())["services"]
    assert set(services) == {"bookstack-mcp"}
    server = services["bookstack-mcp"]
    env = server["environment"]
    assert not any(name.startswith("BOOKSTACK_MCP_OAUTH_") for name in env)
    assert env["BOOKSTACK_MCP_PUBLIC_URL"] == (
        "${BOOKSTACK_MCP_PUBLIC_URL:-http://bookstack-mcp.localhost:8000}"
    )
    assert env["BOOKSTACK_MCP_TOOLSETS"] == "${BOOKSTACK_MCP_TOOLSETS:-core}"
    for name in ("BOOKSTACK_URL", "BOOKSTACK_TOKEN_ID", "BOOKSTACK_TOKEN_SECRET"):
        assert env[name] == f"${{{name}:?Set {name}}}"
    assert server["env_file"] == [{"path": ".env", "required": False}]


def test_local_compose_publishes_loopback_only() -> None:
    server = yaml.safe_load((ROOT / "compose.yaml").read_text())["services"]["bookstack-mcp"]
    assert server["ports"] == ["127.0.0.1:8000:8000"]
    assert "network_mode" not in server


def test_local_compose_keeps_the_accounts_store_in_a_volume() -> None:
    compose = yaml.safe_load((ROOT / "compose.yaml").read_text())
    server = compose["services"]["bookstack-mcp"]
    assert server["environment"]["BOOKSTACK_MCP_DB_PATH"] == "/data/bookstack-mcp.sqlite3"
    assert server["volumes"] == ["store:/data"]
    assert "store" in compose["volumes"]


def test_local_compose_keeps_the_server_hardened() -> None:
    server = yaml.safe_load((ROOT / "compose.yaml").read_text())["services"]["bookstack-mcp"]
    assert server["read_only"] is True
    assert server["init"] is True
    assert server["cap_drop"] == ["ALL"]
    assert server["security_opt"] == ["no-new-privileges:true"]
    assert server["tmpfs"] == ["/tmp:size=16m"]  # noqa: S108 - container mount configuration
    assert server["environment"]["BOOKSTACK_MCP_TRANSPORT"] == "http"
