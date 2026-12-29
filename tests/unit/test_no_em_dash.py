"""No em-dash in anything a person reads.

What a user of the tool reads holds no em-dash. No template may write
one outside its comments, and no string in the code may hold one outside
a docstring: messages, refusals, job summaries, the pre-check report,
log lines and the command line's words alike. Comments and the documents
are not read by a user of the tool, and keep theirs.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2] / "omnichest3d"
DASH = "—"

#: Strings that hold the character as data, not words: a name's edges
#: stripped of any dash (execution/merge.py, a merged pack's name).
DATA = {(Path("execution/merge.py"), " -–—_&,.([{")}


def _template_text(source: str) -> str:
    """A template without what no reader sees: its comments, and the
    comments in its scripts."""
    source = re.sub(r"\{#.*?#\}", "", source, flags=re.S)
    source = re.sub(r"<!--.*?-->", "", source, flags=re.S)

    def uncommented(script: re.Match) -> str:
        body = re.sub(r"/\*.*?\*/", "", script.group(0), flags=re.S)
        return re.sub(r"(?m)^\s*//.*$", "", body)

    return re.sub(r"<script\b.*?</script>", uncommented, source, flags=re.S)


def test_no_template_writes_an_em_dash():
    found = []
    for path in sorted((ROOT / "webui" / "templates").rglob("*.html")):
        for line in _template_text(path.read_text()).splitlines():
            if DASH in line or "&mdash;" in line:
                found.append(f"{path.relative_to(ROOT)}: {line.strip()[:100]}")
    assert not found, "em-dashes a reader sees:\n  " + "\n  ".join(found)


def _docstrings(tree: ast.AST) -> set[int]:
    found = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            body = node.body
            if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
                found.add(id(body[0].value))
    return found


def test_no_string_in_the_code_holds_an_em_dash():
    found = []
    for path in sorted(ROOT.rglob("*.py")):
        tree = ast.parse(path.read_text())
        docs = _docstrings(tree)
        relative = path.relative_to(ROOT)
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Constant)
                and isinstance(node.value, str)
                and (DASH in node.value or "&mdash;" in node.value)
                and id(node) not in docs
                and (relative, node.value) not in DATA
            ):
                found.append(f"{relative}:{node.lineno}: {node.value.strip()[:100]!r}")
    assert not found, "em-dashes in strings:\n  " + "\n  ".join(found)


HELPER = Path(__file__).resolve().parents[2] / "helper"


def test_the_helper_writes_none_either():
    """The helper's strings are Go, which the test above does not read;
    its tray is read more than any page."""
    found = []
    for path in sorted(HELPER.rglob("*.go")):
        if path.name.endswith("_test.go"):
            continue
        text = re.sub(r"/\*.*?\*/", "", path.read_text(), flags=re.S)
        for line in text.splitlines():
            code = line.split("//", 1)[0] if not re.search(r"[\"`][^\"`]*//", line) else line
            if DASH in code:
                found.append(f"{path.relative_to(HELPER)}: {line.strip()[:100]}")
    assert not found, "em-dashes in the helper:\n  " + "\n  ".join(found)


def test_the_scripts_write_none_either():
    found = []
    for path in sorted((ROOT / "webui" / "static").glob("*.js")):
        if "three" in path.name or path.name.endswith(".min.js"):
            continue
        text = re.sub(r"/\*.*?\*/", "", path.read_text(), flags=re.S)
        for line in text.splitlines():
            code = line.split("//", 1)[0] if not re.search(r"['\"`][^'\"`]*//", line) else line
            if DASH in code:
                found.append(f"{path.name}: {line.strip()[:100]}")
    assert not found, "em-dashes in scripts:\n  " + "\n  ".join(found)
