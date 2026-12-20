"""Every setting is in the README's configuration table and in .env.example (AGENTS.md)."""

from __future__ import annotations

from pathlib import Path

import pytest

from bookstack_mcp.config import Settings

ROOT = Path(__file__).parents[2]


def _variables() -> list[str]:
    return sorted(
        info.validation_alias
        for info in Settings.model_fields.values()
        if isinstance(info.validation_alias, str)
    )


@pytest.mark.parametrize("variable", _variables())
def test_setting_is_in_the_readme_table(variable: str) -> None:
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert f"| `{variable}` |" in readme


@pytest.mark.parametrize("variable", _variables())
def test_setting_is_in_env_example(variable: str) -> None:
    example = (ROOT / ".env.example").read_text(encoding="utf-8")
    assert f"{variable}=" in example
