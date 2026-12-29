"""Who reads Config.stl_out_path, the one folder the library was before it
could be several.

A reader of the field would assume that there is one library, where each
pack and each job has its own. This is the list of the modules that may
read the field, and a module that starts reading it fails here: config.py
and library_folders.py, where the field is the first library and the
default one's starting value.
"""

import ast
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]

#: Every module that reads the field, and the slice that takes it off.
STILL_READING = {
    "config.py": "for good: the first library, which library_paths starts from",
    "library_folders.py": "for good: the default library starts as the first",
}


def readers(package: Path) -> set[str]:
    """The modules under `package` that read `stl_out_path` off a Config:
    `config.stl_out_path`, however the config was reached
    (`request.app.state.config.stl_out_path` included), and
    `self.stl_out_path` inside config.py. Read from the syntax tree, so a
    comment or a string naming the field is not a read, and a pack row's
    own `stl_out_path` is not either."""
    found = set()
    for path in sorted(package.rglob("*.py")):
        relative = path.relative_to(package).as_posix()
        for node in ast.walk(ast.parse(path.read_text())):
            if not (isinstance(node, ast.Attribute) and node.attr == "stl_out_path"):
                continue
            owner = node.value
            name = owner.id if isinstance(owner, ast.Name) else getattr(owner, "attr", None)
            if name == "config" or (relative == "config.py" and name == "self"):
                found.add(relative)
                break
    return found


def test_only_the_modules_still_listed_read_the_one_library_folder():
    found = readers(REPO_ROOT / "omnichest3d")

    assert sorted(found - set(STILL_READING)) == [], "a new reader of config.stl_out_path: read the pack's own library"
    assert sorted(set(STILL_READING) - found) == [], "no longer reads it: take it off STILL_READING"


def test_the_guard_sees_a_read_and_not_a_mention(tmp_path):
    (tmp_path / "reads.py").write_text("def f(request):\n    return request.app.state.config.stl_out_path\n")
    (tmp_path / "mentions.py").write_text(
        "# config.stl_out_path is the first library\nNOTE = 'config.stl_out_path'\n"
        "def g(pack):\n    return pack.stl_out_path\n"
    )

    assert readers(tmp_path) == {"reads.py"}
