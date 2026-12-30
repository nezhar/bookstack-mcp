"""VibePod networking is opt-in and changes nothing else in the local stack."""

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).parents[2]


def test_vibepod_overlay_gives_the_server_its_public_name_on_the_network() -> None:
    override = yaml.safe_load((ROOT / "compose.vibepod.yaml").read_text())
    assert set(override["services"]) == {"bookstack-mcp"}
    server = override["services"]["bookstack-mcp"]
    assert set(server) == {"environment", "networks"}
    assert set(server["environment"]) == {"BOOKSTACK_MCP_ALLOWED_HOSTS"}
    assert set(server["networks"]) == {"default", "vibepod"}
    assert server["networks"]["vibepod"]["aliases"] == [
        "bookstack-mcp",
        "bookstack-mcp.localhost",
    ]
    assert override["networks"]["vibepod"] == {
        "external": True,
        "name": "${VIBEPOD_NETWORK:-vibepod-network}",
    }


@pytest.mark.parametrize("network", [None, "my-vibepod-network"])
@pytest.mark.parametrize("allowed_hosts", [None, "proxy.example.test"])
def test_vibepod_merged_compose_keeps_loopback_ports_and_hardening(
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
    assert server["read_only"] is True
    assert server["environment"]["BOOKSTACK_MCP_TRANSPORT"] == "http"
    assert "BOOKSTACK_MCP_OAUTH_ISSUER" not in server["environment"]
    assert server["environment"]["BOOKSTACK_MCP_PUBLIC_URL"] == (
        "http://bookstack-mcp.localhost:8000"
    )
    assert server["environment"]["BOOKSTACK_MCP_ALLOWED_HOSTS"] == (
        f"{allowed_hosts or 'localhost'},bookstack-mcp"
    )
    assert set(server["networks"]) == {"default", "vibepod"}
    assert all(port["host_ip"] == "127.0.0.1" for port in server["ports"])
    assert config["networks"]["vibepod"]["external"] is True
    assert config["networks"]["vibepod"]["name"] == (network or "vibepod-network")
