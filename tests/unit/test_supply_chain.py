"""What CI builds from is pinned, and CI checks it: the supply-chain controls of
docs/security.md."""

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[2]
WORKFLOWS = sorted((ROOT / ".github" / "workflows").glob("*.yml"))

_USES = re.compile(r"^\s*(?:-\s+)?uses:\s*(\S+)", re.MULTILINE)
_PINNED_ACTION = re.compile(r"[\w.-]+/[\w./-]+@[0-9a-f]{40}")
# An image with its registry host and a fixed tag; `lscr.io/linuxserver/bookstack:$TAG` in an
# issue text names no image a workflow runs.
_REGISTRY_IMAGE = re.compile(r"\b(?:[a-z0-9-]+\.)+[a-z]{2,}/[a-z0-9._/-]+:[\w.-]+(?:@\S+)?")
_DIGEST = re.compile(r"@sha256:[0-9a-f]{64}$")
_UV_SYNC = re.compile(r"\buv sync\b[^\n]*")


def _text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _step(workflow: str, name: str) -> str:
    """The `run:` text of the step called `name`."""
    step = rf"- name: {re.escape(name)}\n(.*?)(?=\n\s*- (?:name|uses):|\Z)"
    match = re.search(step, workflow, re.DOTALL)
    assert match is not None, name
    return match.group(1)


def test_the_workflows_are_found() -> None:
    assert {path.name for path in WORKFLOWS} >= {"ci.yml", "integration.yml", "nightly.yml"}


def test_every_action_is_pinned_to_a_commit() -> None:
    uses = [(path.name, ref) for path in WORKFLOWS for ref in _USES.findall(_text(path))]
    assert uses
    assert [(name, ref) for name, ref in uses if not _PINNED_ACTION.fullmatch(ref)] == []


def test_every_image_a_workflow_runs_by_tag_is_pinned_by_digest() -> None:
    images = [
        (path.name, image) for path in WORKFLOWS for image in _REGISTRY_IMAGE.findall(_text(path))
    ]
    assert any(name == "integration.yml" and "/keycloak/" in image for name, image in images)
    assert [(name, image) for name, image in images if not _DIGEST.search(image)] == []


def test_checkouts_keep_no_credentials_and_tokens_only_read() -> None:
    for path in WORKFLOWS:
        workflow = _text(path)
        assert workflow.count("uses: actions/checkout@") == workflow.count(
            "persist-credentials: false"
        ), path.name
        assert "\npermissions:\n  contents: read\n" in workflow, path.name


def test_dependencies_install_from_the_lockfile_only() -> None:
    syncs = [(path.name, sync) for path in WORKFLOWS for sync in _UV_SYNC.findall(_text(path))]
    assert syncs
    unlocked = [
        (name, sync) for name, sync in syncs if not re.search(r"--(?:frozen|locked)\b", sync)
    ]
    assert unlocked == []
    ci = _text(ROOT / ".github" / "workflows" / "ci.yml")
    assert "uv lock --check" in _step(ci, "Lockfile is current")


def test_ci_audits_the_locked_dependencies_and_scans_for_secrets() -> None:
    ci = _text(ROOT / ".github" / "workflows" / "ci.yml")
    audit = _step(ci, "Dependency audit")
    assert "uv export --frozen" in audit
    assert "pip-audit -r" in audit
    assert re.search(r"uses: trufflesecurity/trufflehog@[0-9a-f]{40}", ci)


def test_base_images_are_pinned_by_digest() -> None:
    dockerfiles = sorted(ROOT.glob("Dockerfile"))
    compose = ROOT / "deploy" / "compose.yml"
    if not dockerfiles and not compose.exists():
        pytest.skip("no Dockerfile or deploy/compose.yml")
    images = [
        (path.name, line.split()[1])
        for path in dockerfiles
        for line in _text(path).splitlines()
        if line.startswith("FROM ")
    ]
    if compose.exists():
        built_here = re.compile(r"bookstack-mcp:[\w.-]+")
        images += [
            ("compose.yml", image)
            for image in re.findall(r"^\s*image:\s*(\S+)", _text(compose), re.MULTILINE)
            if not built_here.fullmatch(image)
        ]
    assert images
    assert [(name, image) for name, image in images if not _DIGEST.search(image)] == []
