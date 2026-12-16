"""The tool reference generator: its output must not depend on the environment."""

import importlib.util
from pathlib import Path
from types import ModuleType

import pytest

SCRIPT = Path(__file__).parents[2] / "scripts" / "gen_tool_docs.py"


def _generator() -> ModuleType:
    spec = importlib.util.spec_from_file_location("gen_tool_docs", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


async def test_reference_ignores_settings_in_the_environment(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    generator = _generator()
    clean = await generator.render()
    secret = tmp_path / "secret"
    secret.write_text("from-a-file\n", encoding="utf-8")
    monkeypatch.setenv("BOOKSTACK_TOKEN_ID_FILE", str(secret))
    monkeypatch.setenv("BOOKSTACK_TOKEN_SECRET_FILE", str(secret))
    monkeypatch.setenv("BOOKSTACK_MCP_MAX_READ_CHARS", "5000")
    monkeypatch.setenv("BOOKSTACK_MCP_SCOPE", "book:1=read")
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text("BOOKSTACK_MCP_READ_ONLY=true\n", encoding="utf-8")
    monkeypatch.setenv("BOOKSTACK_MCP_ENV_FILE", ".env")
    assert await generator.render() == clean
