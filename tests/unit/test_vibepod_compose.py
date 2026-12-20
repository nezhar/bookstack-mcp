"""VibePod networking is opt-in and preserves the local stack's OAuth checks."""

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).parents[2]


def test_vibepod_overlay_attaches_the_shared_namespace_only() -> None:
    override = yaml.safe_load((ROOT / "compose.vibepod.yaml").read_text())
    server = override["services"]["bookstack-mcp"]
    keycloak = override["services"]["keycloak"]
    assert set(server) == {"environment"}
    assert set(server["environment"]) == {"BOOKSTACK_MCP_ALLOWED_HOSTS"}
    assert set(keycloak["networks"]) == {"default", "vibepod"}
    assert keycloak["networks"]["vibepod"]["aliases"] == [
        "bookstack-mcp",
        "bookstack-keycloak",
    ]
    assert override["networks"]["vibepod"] == {
        "external": True,
        "name": "${VIBEPOD_NETWORK:-vibepod-network}",
    }


@pytest.mark.parametrize("network", [None, "my-vibepod-network"])
@pytest.mark.parametrize("allowed_hosts", [None, "proxy.example.test"])
def test_vibepod_merged_compose_preserves_oauth_and_loopback_ports(
    tmp_path: Path, network: str | None, allowed_hosts: str | None
) -> None:
    if docker := shutil.which("docker"):
        command = [docker, "compose"]
    elif standalone := shutil.which("docker-compose"):
        command = [standalone]
    else:
        pytest.skip("needs Docker Compose (config validation only; no daemon)")
    # No actual host credentials or env files are read by this check.
    env = {
        "PATH": os.defpath,
        "HOME": str(Path.home()),
        "BOOKSTACK_URL": "https://bookstack.example.test",
        "BOOKSTACK_TOKEN_ID": "test-only-id",
        "BOOKSTACK_TOKEN_SECRET": "test-only-secret",
    }
    if network is not None:
        env["VIBEPOD_NETWORK"] = network
    if allowed_hosts is not None:
        env["BOOKSTACK_MCP_ALLOWED_HOSTS"] = allowed_hosts
    for name in ("compose.yaml", "compose.vibepod.yaml"):
        (tmp_path / name).write_text((ROOT / name).read_text())
    result = subprocess.run(  # noqa: S603 - trusted Compose CLI, no shell
        [
            *command,
            "-f",
            str(tmp_path / "compose.yaml"),
            "-f",
            str(tmp_path / "compose.vibepod.yaml"),
            "config",
            "--format",
            "json",
        ],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    config = json.loads(result.stdout)
    server = config["services"]["bookstack-mcp"]
    keycloak = config["services"]["keycloak"]
    assert server["network_mode"] == "service:keycloak"
    assert "networks" not in server
    assert "ports" not in server
    assert server["read_only"] is True
    assert server["environment"]["BOOKSTACK_MCP_TRANSPORT"] == "http"
    assert server["environment"]["BOOKSTACK_MCP_OAUTH_ISSUER"] == (
        "http://localhost:8080/realms/bookstack-mcp"
    )
    assert server["environment"]["BOOKSTACK_MCP_PUBLIC_URL"] == "http://localhost:8000"
    assert server["environment"]["BOOKSTACK_MCP_ALLOWED_HOSTS"] == (
        f"{allowed_hosts or 'localhost'},bookstack-mcp"
    )
    assert set(keycloak["networks"]) == {"default", "vibepod"}
    assert all(port["host_ip"] == "127.0.0.1" for port in keycloak["ports"])
    assert config["networks"]["vibepod"]["external"] is True
    assert config["networks"]["vibepod"]["name"] == (network or "vibepod-network")
