"""Templates escape everything: never `|safe`, `Markup` or `autoescape false`; no script, no
inline style or event handler (the CSP allows neither)."""

from __future__ import annotations

import re
from importlib import resources
from pathlib import Path

import jinja2
import pytest

from bookstack_mcp.ui.app import make_templates

UI = Path(__file__).parents[2] / "src" / "bookstack_mcp" / "ui"


def test_templates_never_mark_text_safe() -> None:
    folder = resources.files("bookstack_mcp.ui") / "templates"
    names = []
    for template in folder.iterdir():
        names.append(template.name)
        text = template.read_text(encoding="utf-8")
        assert not re.search(
            r"\|\s*safe|Markup|autoescape\s+false|<script|\sstyle=|\son\w+=|javascript:",
            text,
            re.I,
        ), template.name
    assert {"base.html", "login.html", "password.html", "error.html"} <= set(names)


def test_ui_code_never_marks_text_safe() -> None:
    for path in UI.rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        assert not re.search(r"Markup|markupsafe|autoescape\s*=\s*False", text), path.name


def test_autoescape_is_on() -> None:
    env = make_templates()
    assert env.from_string("{{ name }}").render(name="<b>&</b>") == "&lt;b&gt;&amp;&lt;/b&gt;"
    assert env.from_string('<a title="{{ name }}">').render(name='"x') == '<a title="&#34;x">'


def test_undefined_names_fail() -> None:
    with pytest.raises(jinja2.UndefinedError):
        make_templates().from_string("{{ missing }}").render()
