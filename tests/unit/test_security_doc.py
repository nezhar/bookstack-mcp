"""docs/security.md names each control's code and the tests that prove it: every file and test
it cites exists."""

import ast
import re
from pathlib import Path

ROOT = Path(__file__).parents[2]
DOC = ROOT / "docs" / "security.md"

_TEST = re.compile(r"`(tests/[\w/]+\.py)::(\w+)`")
_FILE = re.compile(r"`((?:src|tests|deploy|docs|scripts|\.github)/[\w./-]+|Dockerfile|uv\.lock)`")
# Made by whoever deploys the compose example, and git-ignored.
_LOCAL = {"deploy/secrets/"}


def _test_names(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    return {
        node.name
        for node in tree.body
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
        and node.name.startswith("test_")
    }


def test_every_cited_test_exists() -> None:
    cited = sorted(set(_TEST.findall(DOC.read_text(encoding="utf-8"))))
    assert len(cited) > 100
    missing = [
        f"{path}::{name}"
        for path, name in cited
        if not (ROOT / path).is_file() or name not in _test_names(ROOT / path)
    ]
    assert missing == []


def test_every_cited_file_exists() -> None:
    cited = sorted(set(_FILE.findall(DOC.read_text(encoding="utf-8"))))
    assert cited
    missing = [path for path in cited if path not in _LOCAL and not (ROOT / path).exists()]
    assert missing == []
