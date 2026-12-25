"""The local Compose stack supplies OAuth without an external Keycloak."""

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).parents[2]


@pytest.mark.parametrize("source", ["exports", "dotenv", "both"])
def test_compose_resolves_bookstack_settings_without_an_oauth_export(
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
    assert resolved["BOOKSTACK_MCP_OAUTH_ISSUER"] == ("http://localhost:8080/realms/bookstack-mcp")
    if source != "exports":
        assert resolved["BOOKSTACK_MCP_SCOPE"] == "book:1=read"
    assert not any(key.startswith("BOOKSTACK_") for key in services["keycloak"]["environment"])


def test_local_compose_supplies_keycloak_and_defaults() -> None:
    services = yaml.safe_load((ROOT / "compose.yaml").read_text())["services"]
    assert set(services) == {"bookstack-mcp", "keycloak"}
    server = services["bookstack-mcp"]
    env = server["environment"]
    assert env["BOOKSTACK_MCP_OAUTH_ISSUER"] == (
        "${BOOKSTACK_MCP_OAUTH_ISSUER:-http://localhost:8080/realms/bookstack-mcp}"
    )
    assert env["BOOKSTACK_MCP_PUBLIC_URL"] == ("${BOOKSTACK_MCP_PUBLIC_URL:-http://localhost:8000}")
    for name in ("BOOKSTACK_URL", "BOOKSTACK_TOKEN_ID", "BOOKSTACK_TOKEN_SECRET"):
        assert env[name] == f"${{{name}:?Set {name}}}"
    assert server["env_file"] == [{"path": ".env", "required": False}]


def test_local_compose_shares_loopback_without_publishing_to_the_lan() -> None:
    services = yaml.safe_load((ROOT / "compose.yaml").read_text())["services"]
    server, keycloak = services["bookstack-mcp"], services["keycloak"]
    assert server["network_mode"] == "service:keycloak"
    assert "ports" not in server
    assert keycloak["ports"] == ["127.0.0.1:8000:8000", "127.0.0.1:8080:8080"]
    assert server["depends_on"]["keycloak"] == {
        "condition": "service_healthy",
        "restart": True,
    }
    assert keycloak["environment"]["KC_HOSTNAME"] == "http://localhost:8080"
    assert keycloak["environment"]["KC_HEALTH_ENABLED"] == "true"
    assert keycloak["command"] == ["start-dev", "--import-realm"]
    assert keycloak["volumes"] == [
        "./deploy/local/bookstack-mcp-realm.json:"
        "/opt/keycloak/data/import/bookstack-mcp-realm.json:ro"
    ]
    assert "/health/ready" in keycloak["healthcheck"]["test"][-1]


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


def test_local_realm_has_a_pkce_client_and_only_loopback_redirects() -> None:
    realm = json.loads((ROOT / "deploy/local/bookstack-mcp-realm.json").read_text())
    assert realm["realm"] == "bookstack-mcp"
    assert realm["enabled"] is True
    assert realm["registrationAllowed"] is False
    assert realm["accessTokenLifespan"] == 300
    [client] = realm["clients"]
    assert client["clientId"] == "bookstack-mcp-local"
    assert client["publicClient"] is True
    assert client["standardFlowEnabled"] is True
    assert client["directAccessGrantsEnabled"] is False
    assert client["implicitFlowEnabled"] is False
    assert client["attributes"]["pkce.code.challenge.method"] == "S256"
    assert client["redirectUris"] == ["http://localhost/*", "http://127.0.0.1/*"]
    assert "basic" in client["defaultClientScopes"]
    [audience] = client["protocolMappers"]
    assert audience["protocolMapper"] == "oidc-audience-mapper"
    assert audience["config"]["included.custom.audience"] == "http://localhost:8000"
    assert audience["config"]["access.token.claim"] == "true"
    assert audience["config"]["id.token.claim"] == "false"
    [user] = realm["users"]
    assert user["enabled"] is True
    assert user["username"] == "local"
    assert user["requiredActions"] == []
    # MCP clients such as Claude Code ask for offline_access; without the role, the token
    # request fails with "Offline tokens not allowed for the user or client".
    assert client["optionalClientScopes"] == ["offline_access"]
    assert user["realmRoles"] == ["offline_access"]
