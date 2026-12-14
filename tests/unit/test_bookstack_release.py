"""scripts/bookstack_release.py: is there a BookStack release newer than the nightly matrix?"""

import http.client
import importlib.util
import json
import urllib.error
import urllib.parse
from collections.abc import Callable
from email.message import Message
from pathlib import Path
from types import ModuleType

import pytest

ROOT = Path(__file__).parents[2]
SCRIPT = ROOT / "scripts" / "bookstack_release.py"


def _script() -> ModuleType:
    spec = importlib.util.spec_from_file_location("bookstack_release", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


release = _script()

WORKFLOW = """\
jobs:
  bookstack:
    strategy:
      matrix:
        # the tested versions
        bookstack-image-tag:
          - version-v26.09.3
          # an older one
          - "version-v26.05.5"  # quoted

          - version-v26.12
        other: [1]
    env:
      BOOKSTACK_IMAGE_TAG: ${{ matrix.bookstack-image-tag }}
    steps:
      - run: echo
"""


@pytest.mark.parametrize(
    ("tag", "version"),
    [
        ("version-v26.12", (26, 12, 0)),
        ("version-v26.09.3", (26, 9, 3)),
        ("version-v27.01.10", (27, 1, 10)),
        ("amd64-version-v27.01", None),
        ("arm64v8-version-v27.01", None),
        ("version-v27.01-ls12", None),
        ("v27.01-ls12", None),
        ("version-v27.1", None),
        ("version-v2701", None),
        ("latest", None),
    ],
)
def test_only_release_tags_have_a_version(tag: str, version: tuple[int, int, int] | None) -> None:
    assert release.release_version(tag) == version


def test_the_matrix_is_read_from_the_workflow() -> None:
    assert release.matrix_tags(WORKFLOW) == [
        "version-v26.09.3",
        "version-v26.05.5",
        "version-v26.12",
    ]


def test_the_nightly_workflow_has_a_matrix_of_release_tags() -> None:
    tags = release.matrix_tags(release.WORKFLOW.read_text(encoding="utf-8"))
    assert tags
    assert all(release.release_version(tag) for tag in tags)


@pytest.mark.parametrize(
    ("workflow", "error"),
    [
        ("jobs: {}\n", "found 0"),
        (WORKFLOW + "        bookstack-image-tag:\n          - version-v26.12\n", "found 2"),
        ("matrix:\n  bookstack-image-tag:\n  other: 1\n", "empty"),
        ("matrix:\n  bookstack-image-tag:\n    - latest\n", "not release tags"),
    ],
)
def test_a_matrix_that_cannot_be_read_is_an_error(workflow: str, error: str) -> None:
    with pytest.raises(ValueError, match=error):
        release.matrix_tags(workflow)


def _hub(*names: str) -> bytes:
    return json.dumps({"count": len(names), "results": [{"name": n} for n in names]}).encode()


def test_docker_hub_tag_names_are_read() -> None:
    body = _hub("version-v26.12", "amd64-version-v26.12")
    assert release.hub_tags(body) == ["version-v26.12", "amd64-version-v26.12"]


@pytest.mark.parametrize("body", [b"{}", b"[]", b'{"results": {}}'])
def test_an_unexpected_docker_hub_answer_is_an_error(body: bytes) -> None:
    with pytest.raises(ValueError, match="no list of results"):
        release.hub_tags(body)


TESTED = ["version-v26.12", "version-v26.09.3", "version-v26.05.5"]


@pytest.mark.parametrize(
    ("published", "newer"),
    [
        (["version-v26.12", "version-v26.09.3", "version-v26.09.2"], None),
        (["version-v26.12.0"], None),
        (["amd64-version-v27.01", "arm64v8-version-v27.01", "version-v27.01-ls3"], None),
        (["amd64-version-v27.01", "version-v26.12.1", "version-v26.12"], "version-v26.12.1"),
        (["version-v26.12.1", "version-v27.03", "version-v27.01.2"], "version-v27.03"),
        ([], None),
    ],
)
def test_the_newest_release_newer_than_the_matrix_is_found(
    published: list[str], newer: str | None
) -> None:
    assert release.newer_tag(TESTED, published) == newer


def _run(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, fetch: Callable[[], bytes]
) -> tuple[int, Path]:
    workflow = tmp_path / "nightly.yml"
    workflow.write_text(WORKFLOW, encoding="utf-8")
    output = tmp_path / "github_output"
    output.write_text("earlier=1\n", encoding="utf-8")
    monkeypatch.setattr(release, "fetch", fetch)
    code = release.main(["--workflow", str(workflow), "--github-output", str(output)])
    return code, output


def test_main_writes_the_newer_tag_for_the_workflow(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, output = _run(
        monkeypatch, tmp_path, lambda: _hub("amd64-version-v27.01", "version-v27.01")
    )

    assert code == 0
    assert output.read_text(encoding="utf-8") == (
        "earlier=1\ntag=version-v27.01\ntested=version-v26.12\n"
    )
    assert capsys.readouterr().out == "version-v27.01\n"


def test_main_writes_an_empty_tag_when_the_matrix_is_current(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, output = _run(monkeypatch, tmp_path, lambda: _hub("version-v26.12", "version-v26.09.3"))

    assert code == 0
    assert output.read_text(encoding="utf-8") == "earlier=1\ntag=\ntested=version-v26.12\n"
    assert capsys.readouterr().out == ""


def test_docker_hub_is_asked_for_the_tags_pushed_last() -> None:
    query = urllib.parse.parse_qs(urllib.parse.urlsplit(release.HUB_URL).query)
    assert query == {"page_size": ["50"], "name": ["version-v"], "ordering": ["last_updated"]}


def _raise(error: Exception) -> Callable[[], bytes]:
    def fetch() -> bytes:
        raise error

    return fetch


UNAVAILABLE = urllib.error.HTTPError(release.HUB_URL, 503, "Service\nUnavailable", Message(), None)


@pytest.mark.parametrize(
    ("fetch", "reason"),
    [
        (_raise(urllib.error.URLError("[Errno -3] Temporary failure")), "Temporary failure"),
        (_raise(TimeoutError("The read operation timed out")), "timed out"),
        (_raise(UNAVAILABLE), "HTTP Error 503: Service Unavailable"),
        (
            _raise(http.client.IncompleteRead(b'{"results": [', 4096)),
            "IncompleteRead(13 bytes read, 4096 more expected)",
        ),
        (lambda: b"<html>busy</html>", "Expecting value"),
        (lambda: b'{"detail": "rate limited"}', "no list of results"),
    ],
    ids=["dns", "timeout", "http-503", "truncated", "not-json", "no-results"],
)
def test_a_docker_hub_failure_is_a_one_line_error(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    fetch: Callable[[], bytes],
    reason: str,
) -> None:
    code, output = _run(monkeypatch, tmp_path, fetch)

    assert code == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    [line] = captured.err.splitlines()
    assert line.startswith("error: cannot read the BookStack tags on Docker Hub (https://")
    assert reason in line
    assert output.read_text(encoding="utf-8") == "earlier=1\n"


def test_an_unreadable_matrix_is_a_one_line_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    workflow = tmp_path / "nightly.yml"
    workflow.write_text("jobs: {}\n", encoding="utf-8")

    assert release.main(["--workflow", str(workflow)]) == 1
    [line] = capsys.readouterr().err.splitlines()
    assert line == (
        f"error: cannot read the tested versions from {workflow}: expected one "
        "'bookstack-image-tag:' list in the workflow, found 0"
    )
