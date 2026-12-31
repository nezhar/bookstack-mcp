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


def _defined(path: Path) -> set[str]:
    """What `path` defines, dotted from the top of the module: classes, functions and assigned
    names, `Class.method`, `Class.field` and what methods assign on `self`; methods and fields
    also without their class. A note may also name a parameter, an argument given by name or a
    string, such as a variable's name. For a file that is not Python, each word in it."""
    text = path.read_text(encoding="utf-8")
    if path.suffix != ".py":
        return set(re.findall(r"[A-Za-z_]\w*", text))
    names: set[str] = set()

    def targets(node: ast.AST) -> list[ast.expr]:
        if isinstance(node, ast.Assign):
            return node.targets
        return [node.target] if isinstance(node, ast.AnnAssign | ast.TypeAlias) else []

    def visit(body: list[ast.stmt], prefix: str) -> None:
        for node in body:
            if isinstance(node, ast.ClassDef):
                names.add(prefix + node.name)
                visit(node.body, f"{prefix}{node.name}.")
            elif isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
                names.add(prefix + node.name)
                for inner in ast.walk(node):
                    for target in targets(inner):
                        if isinstance(target, ast.Attribute) and prefix:
                            names.add(prefix + target.attr)
            elif isinstance(node, ast.If | ast.Try):
                visit([*node.body, *node.orelse], prefix)
            else:
                names.update(prefix + t.id for t in targets(node) if isinstance(t, ast.Name))

    tree = ast.parse(text)
    visit(tree.body, "")
    names |= {name.rsplit(".", 1)[-1] for name in names}
    for node in ast.walk(tree):
        if isinstance(node, ast.arg | ast.keyword) and node.arg:
            names.add(node.arg)
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            names.add(node.value)
    return names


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


def test_every_symbol_a_code_line_names_is_defined_in_its_file() -> None:
    # On a Code line, `path`, `name`, `Class.method`; `path`, ...: each name defined in the file
    # before it, up to the next `;`. A name with no file before it is looked up in all of src/.
    sources = set[str]().union(*(_defined(path) for path in (ROOT / "src").rglob("*.py")))
    checked, missing = 0, []
    for line in _CODE_LINE.findall(_doc()):
        for segment in line.split(";"):
            defined = sources
            for item in _TICKED.findall(segment):
                if _PATH.fullmatch(item):
                    if (ROOT / item).is_file():
                        defined = _defined(ROOT / item)
                    continue
                symbol = _SYMBOL.fullmatch(item)
                if symbol is None:
                    continue  # code in a note, such as `mcp.disable(tags={"write"})`
                if "." in symbol.group(1) and symbol.group(1)[0].islower():
                    continue  # a call in a note, such as `mcp.disable(...)`
                checked += 1
                if symbol.group(1) not in defined:
                    missing.append(f"{symbol.group(1)} ({segment.strip()[:60]!r})")
    assert checked > 50
    assert missing == []
