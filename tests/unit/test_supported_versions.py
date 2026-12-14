"""The supported BookStack releases are listed once, in `server.SUPPORTED_RELEASES`: the README,
AGENTS.md, the integration workflow and the compose fixture must name the same ones."""

import re
from pathlib import Path

from bookstack_mcp.client import parse_version
from bookstack_mcp.server import OLDEST_SUPPORTED_VERSION, SUPPORTED_RELEASES, SUPPORTED_VERSIONS

ROOT = Path(__file__).parents[2]
_IMAGE_TAG = re.compile(r"version-v\d+\.\d+(?:\.\d+)?")
_RELEASE = re.compile(r"version-v(\d+\.\d+)(?:\.\d+)?")


def _release(tag: str) -> str:
    """`version-v26.09.3` and `version-v26.12` -> `26.09` and `26.12`."""
    match = _RELEASE.fullmatch(tag)
    assert match is not None, tag
    return match.group(1)


def _matrix_tags() -> list[str]:
    workflow = (ROOT / ".github" / "workflows" / "integration.yml").read_text(encoding="utf-8")
    matrix = workflow.split("bookstack-image-tag:", 1)[1].split("env:", 1)[0]
    return _IMAGE_TAG.findall(matrix)


def test_releases_are_oldest_first() -> None:
    assert list(SUPPORTED_RELEASES) == sorted(SUPPORTED_RELEASES, key=parse_version)
    assert parse_version(OLDEST_SUPPORTED_VERSION) == parse_version(SUPPORTED_RELEASES[0])
    *older, newest = SUPPORTED_RELEASES
    assert f"{', '.join(older)} and {newest}" == SUPPORTED_VERSIONS


def test_readme_names_the_supported_releases() -> None:
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert f"Supported BookStack versions: {SUPPORTED_VERSIONS}." in readme


def test_readme_names_the_version_assumed_while_bookstack_does_not_answer() -> None:
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assumed = SUPPORTED_RELEASES[0]
    assert f"assumes BookStack {assumed}, so what needs a newer release" in readme
    assert f"the server keeps {assumed} until it is restarted." in readme


def test_agents_md_names_the_supported_releases_and_the_matrix() -> None:
    agents = (ROOT / "AGENTS.md").read_text(encoding="utf-8")
    section = agents.split("## Supported BookStack versions", 1)[1].split("\n## ", 1)[0]
    assert f"BookStack {SUPPORTED_VERSIONS}." in section
    assert sorted(_IMAGE_TAG.findall(section)) == sorted(_matrix_tags())


def test_integration_matrix_runs_each_supported_release_once() -> None:
    assert sorted(_release(tag) for tag in _matrix_tags()) == sorted(SUPPORTED_RELEASES)


def test_compose_fixture_defaults_to_the_newest_release() -> None:
    compose = (ROOT / "tests" / "integration" / "compose.yml").read_text(encoding="utf-8")
    [default] = re.findall(r"\$\{BOOKSTACK_IMAGE_TAG:-([^}]+)\}", compose)
    assert default in _matrix_tags()
    assert _release(default) == SUPPORTED_RELEASES[-1]
