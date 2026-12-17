"""docs/security.md names each control's code and the tests that prove it: every file, test and
symbol it cites exists."""

import ast
import re
from pathlib import Path

ROOT = Path(__file__).parents[2]
DOC = ROOT / "docs" / "security.md"

_TEST = re.compile(r"`(tests/\S+?\.py)::([^\s`]+)`")
_FILE = re.compile(r"`((?:src|tests|deploy|docs|scripts|\.github)/[\w./-]+|Dockerfile|uv\.lock)`")
# Made by whoever deploys the compose example, and git-ignored.
_LOCAL = {"deploy/secrets/"}
_CODE_LINE = re.compile(r"^\s*- Code: (.*)$", re.MULTILINE)
_TICKED = re.compile(r"`([^`]+)`")
_PATH = re.compile(r"[\w./-]+/[\w./-]+|Dockerfile|[\w.-]+\.(?:py|ya?ml|toml|lock|md)")
# `Scope.require` and `Scope.require(..., fresh=True)` name `Scope.require`.
_SYMBOL = re.compile(r"([A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*)(?:\(.*\))?")


def _doc() -> str:
    return DOC.read_text(encoding="utf-8")


def _test_names(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    return {
        node.name
        for node in tree.body
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
        and node.name.startswith("test_")
    }


def test_every_cited_test_exists() -> None:
    cited = sorted(set(_TEST.findall(_doc())))
    assert len(cited) > 100
    unparsed, missing = [], []
    for path, test in cited:
        # A parametrized case, `test_x[case]`, is test_x.
        name = re.sub(r"\[[^\]]*\]$", "", test)
        if not re.fullmatch(r"\w+", name):
            unparsed.append(f"{path}::{test}")
        elif not (ROOT / path).is_file() or name not in _test_names(ROOT / path):
            missing.append(f"{path}::{test}")
    assert unparsed == [], "Cite tests as `tests/<file>.py::<test function>`"
    assert missing == []


def test_every_cited_file_exists() -> None:
    cited = sorted(set(_FILE.findall(_doc())))
    assert cited
    missing = [path for path in cited if path not in _LOCAL and not (ROOT / path).exists()]
    assert missing == []


def test_every_symbol_a_code_line_names_is_in_its_file() -> None:
    # On a Code line, `path`, `name`, `Class.method`; `path`, ...: each name in the file before
    # it, up to the next `;`. A name with no file before it is looked up in all of src/.
    sources = [path.read_text(encoding="utf-8") for path in (ROOT / "src").rglob("*.py")]
    checked, missing = 0, []
    for line in _CODE_LINE.findall(_doc()):
        for segment in line.split(";"):
            texts = sources
            for item in _TICKED.findall(segment):
                if _PATH.fullmatch(item):
                    if (ROOT / item).is_file():
                        texts = [(ROOT / item).read_text(encoding="utf-8")]
                    continue
                symbol = _SYMBOL.fullmatch(item)
                if symbol is None:
                    continue  # code in a note, such as `mcp.disable(tags={"write"})`
                parts = symbol.group(1).split(".")
                checked += 1
                if not any(all(re.search(rf"\b{p}\b", text) for p in parts) for text in texts):
                    missing.append(symbol.group(1))
    assert checked > 50
    assert missing == []
