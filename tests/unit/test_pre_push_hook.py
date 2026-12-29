"""The pre-push hook's decision (.githooks/pre-push), in a scratch repo.

It decides between three things - nothing, the one-second
tests/unit/test_docs.py, or the full nine-minute scripts/check.sh - by
comparing the tree being pushed with the tree check.sh last passed on.
Getting that wrong in one direction wastes nine minutes; in the other it
pushes something nothing checked, which is the failure the hook exists
to prevent. So every branch is pinned here, with the real hook and stubs
standing in for the two things it can run.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
ZERO = "0" * 40

#: Spelled in two halves on purpose. tests/unit/test_docs.py scans every
#: source file for `<document>.md, "<heading>"` citations, and a literal
#: filename followed by the text written into it reads to that scan as a
#: citation of a heading that does not exist.
README = "README" + ".md"


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=repo, check=True, capture_output=True, text=True
    ).stdout.strip()


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """A repository holding the real hook, a check.sh that only says it
    ran, and a python that only says what it was asked to run."""
    root = tmp_path / "repo"
    (root / ".githooks").mkdir(parents=True)
    shutil.copy(REPO_ROOT / ".githooks" / "pre-push", root / ".githooks" / "pre-push")
    (root / "scripts").mkdir()
    check = root / "scripts" / "check.sh"
    check.write_text("#!/usr/bin/env bash\necho FULL-CHECK\n")
    check.chmod(0o755)
    (root / ".venv" / "bin").mkdir(parents=True)
    python = root / ".venv" / "bin" / "python"
    python.write_text('#!/usr/bin/env bash\necho "DOCS-CHECK $*"\n')
    python.chmod(0o755)
    (root / ".gitignore").write_text(".venv/\n")
    (root / "docs").mkdir()
    (root / "docs" / "notes.md").write_text("# notes\n")
    (root / README).write_text("# readme\n")
    (root / "app.py").write_text("x = 1\n")
    _git(root, "init", "-q", "-b", "main")
    _git(root, "config", "user.email", "t@example.invalid")
    _git(root, "config", "user.name", "t")
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "first")
    return root


def _stamp(repo: Path, tree: str | None = None) -> None:
    """Record a tree as checked, the way a green check.sh does."""
    tree = tree or _git(repo, "rev-parse", "HEAD^{tree}")
    Path(_git(repo, "rev-parse", "--absolute-git-dir"), "omnichest-checked-tree").write_text(tree + "\n")


def _commit(repo: Path, path: str, text: str) -> None:
    target = repo / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", f"change {path}")


def _push(
    repo: Path, sha: str | None = None, *, python: str | None = None, refs: list[str] | None = None, ok: bool = True
) -> str:
    """Run the hook with the one line of stdin git gives it for a push of
    `sha` to main, and return what it printed.

    `python` is the PYTHON the hook runs the doc tests with: None for
    none, as on this machine, or what CI sets for check.sh. Either way the
    test's, never the one pytest was started with: under CI's PYTHON the
    hook ran the real interpreter in this scratch repository, which has no
    tests/, and the docs-only case failed on the first Actions runner.

    `refs` pushes several (ref, sha) lines instead of one; `ok` is whether
    the hook must let the push through. The worktrees the hook makes go
    under the test's own temporary folder, which must be empty again
    afterwards."""
    sha = sha or _git(repo, "rev-parse", "HEAD")
    env = {name: value for name, value in os.environ.items() if name not in ("PYTHON", "PYTHONPATH")}
    if python is not None:
        env["PYTHON"] = python
    scratch = repo.parent / "hook-tmp"
    scratch.mkdir(exist_ok=True)
    env["TMPDIR"] = str(scratch)
    lines = refs or [f"refs/heads/main {sha}"]
    result = subprocess.run(
        [str(repo / ".githooks" / "pre-push"), "origin", "http://example.invalid"],
        cwd=repo,
        input="".join(f"{ref} {ref_sha} {ref} {ZERO}\n" for ref, ref_sha in (line.split() for line in lines)),
        capture_output=True,
        text=True,
        env=env,
    )
    assert (result.returncode == 0) == ok, (result.returncode, result.stdout, result.stderr)
    assert list(scratch.iterdir()) == [], "the hook left a worktree behind"
    assert _git(repo, "worktree", "list").count("\n") == 0, _git(repo, "worktree", "list")
    return result.stdout + result.stderr


def test_with_nothing_recorded_the_full_check_runs(repo):
    assert "FULL-CHECK" in _push(repo)


def test_the_tree_that_just_passed_is_not_checked_again(repo):
    _stamp(repo)

    out = _push(repo)

    assert "FULL-CHECK" not in out and "DOCS-CHECK" not in out
    assert "nothing to re-run" in out


def test_a_documentation_edit_after_the_check_runs_only_the_doc_tests(repo):
    """Code checked, docs edited, pushed."""
    _stamp(repo)
    _commit(repo, "docs/notes.md", "# notes\n\nmore\n")
    _commit(repo, README, "# readme\n\nmore\n")
    for page in ("CHANGELOG", "CONTRIBUTING"):
        _commit(repo, page + ".md", "# more\n")

    out = _push(repo)

    assert "DOCS-CHECK -m pytest tests/unit/test_docs.py -q" in out
    assert "FULL-CHECK" not in out


def test_a_documentation_edit_runs_the_records_tests_too_where_there_are_any(repo):
    """The private repository's records have tests of their own, which the
    public one lacks."""
    _commit(repo, "tests/unit/test_records.py", "")
    _stamp(repo)
    _commit(repo, "docs/notes.md", "# notes\n\nmore\n")

    assert "DOCS-CHECK -m pytest tests/unit/test_docs.py tests/unit/test_records.py -q" in _push(repo)


def test_the_doc_tests_run_with_the_python_ci_names(repo):
    """A CI sets PYTHON for check.sh, and the hook runs the doc tests with that interpreter rather than the venv's."""
    ci_python = repo.parent / "ci-python"
    ci_python.write_text('#!/usr/bin/env bash\necho "CI-DOCS-CHECK $*"\n')
    ci_python.chmod(0o755)
    _stamp(repo)
    _commit(repo, "docs/notes.md", "# notes\n\nmore\n")

    out = _push(repo, python=str(ci_python))

    assert "CI-DOCS-CHECK -m pytest tests/unit/test_docs.py -q" in out
    assert "FULL-CHECK" not in out


def test_a_code_change_after_the_check_runs_everything(repo):
    _stamp(repo)
    _commit(repo, "docs/notes.md", "# notes\n\nmore\n")
    _commit(repo, "app.py", "x = 2\n")

    out = _push(repo)

    assert "FULL-CHECK" in out
    assert "app.py changed since the last green check" in out


def test_markdown_outside_what_test_docs_reads_still_runs_everything(repo):
    """The docs-only list is exactly what test_docs.py reads. A markdown
    file anywhere else might one day be packaged or embedded, and then it
    is not a document."""
    _stamp(repo)
    _commit(repo, "omnichest3d/webui/static/help.md", "# help\n")

    assert "FULL-CHECK" in _push(repo)


@pytest.mark.parametrize("moved", ["app.py", "omnichest3d/rendering/ufbx/LICENSE" + ".md"])
def test_a_file_moved_into_the_documents_still_runs_everything(repo, moved):
    """Git's diff finds a rename and names only where the file went, so a
    module, or a licence a package ships, moved to docs/<name>.md read as
    one document, and the suite did not run."""
    if moved != "app.py":
        _commit(repo, moved, "Permission is hereby granted, line\n" * 40)
    _stamp(repo)
    _git(repo, "mv", moved, "docs/moved" + ".md")
    _git(repo, "commit", "-qm", "move")

    out = _push(repo)

    assert "FULL-CHECK" in out
    assert f"{moved} changed since the last green check" in out


def test_a_recorded_tree_git_no_longer_has_runs_everything(repo):
    """The recorded tree is a loose object nothing refers to, so a gc can
    prune it - and a record that cannot be compared proves nothing."""
    _stamp(repo, "0123456789abcdef0123456789abcdef01234567")

    assert "FULL-CHECK" in _push(repo)


def test_a_branch_delete_pushes_nothing_to_check(repo):
    _stamp(repo)
    result = subprocess.run(
        [str(repo / ".githooks" / "pre-push"), "origin", "http://example.invalid"],
        cwd=repo,
        input=f"(delete) {ZERO} refs/heads/old {_git(repo, 'rev-parse', 'HEAD')}\n",
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0
    assert "FULL-CHECK" not in result.stdout


def test_check_sh_records_the_tree_git_would_commit(repo):
    """The fingerprint check.sh takes: on a clean tree it is exactly
    HEAD's tree, and an untracked file that is not ignored counts - it was
    on disk when the checks ran, so it was tested."""
    script = (REPO_ROOT / "scripts" / "check.sh").read_text()
    body = script[script.index("checked_tree() {") : script.index("STAMP=")]
    probe = repo / "probe.sh"
    probe.write_text("#!/usr/bin/env bash\nset -euo pipefail\n" + body + "checked_tree\n")
    probe.chmod(0o755)
    _git(repo, "add", "probe.sh")
    _git(repo, "commit", "-qm", "probe")

    def fingerprint() -> str:
        return subprocess.run(
            [str(probe)], cwd=repo, check=True, capture_output=True, text=True
        ).stdout.strip()

    assert fingerprint() == _git(repo, "rev-parse", "HEAD^{tree}")
    (repo / "new_test.py").write_text("assert True\n")
    assert fingerprint() != _git(repo, "rev-parse", "HEAD^{tree}")
    # …and the real index was left exactly as it was.
    assert _git(repo, "status", "--porcelain") == "?? new_test.py"


def _python_that_reads(repo: Path, fail_on: str | None = None) -> None:
    """The stand-in interpreter, made to say where it ran and what the
    document it would test says there - and to fail, as test_docs.py
    would, when that document holds `fail_on`."""
    python = repo / ".venv" / "bin" / "python"
    script = (
        "#!/usr/bin/env bash\n"
        'echo "DOCS-CHECK $* in $PWD with PYTHONPATH=$PYTHONPATH"\n'
        'echo "SAW $(cat docs/notes.md)"\n'
    )
    if fail_on:
        script += f'grep -q "{fail_on}" docs/notes.md && exit 1\nexit 0\n'
    python.write_text(script)


def test_the_doc_tests_run_against_the_pushed_commit_not_the_working_tree(repo):
    """A commit with a broken document was pushed because the file on
    disk had been fixed since and not committed - the doc tests read the
    working tree. They read the commit now, in a worktree of it, with
    that worktree first on PYTHONPATH."""
    _python_that_reads(repo, fail_on="BROKEN")
    _stamp(repo)
    _commit(repo, "docs/notes.md", "# notes\n\nBROKEN\n")
    (repo / "docs" / "notes.md").write_text("# notes\n\nfixed on disk, never committed\n")

    out = _push(repo, ok=False)

    assert "SAW # notes  BROKEN" in out.replace("\n", " ")
    assert "fixed on disk" not in out
    assert "nothing was pushed" in out
    ran_in = out.split(" in ", 1)[1].split(" with ", 1)[0]
    assert ran_in != str(repo) and f"PYTHONPATH={ran_in}" in out


def test_a_good_commit_is_not_refused_for_an_edit_not_yet_saved(repo):
    _python_that_reads(repo, fail_on="BROKEN")
    _stamp(repo)
    _commit(repo, "docs/notes.md", "# notes\n\ngood\n")
    (repo / "docs" / "notes.md").write_text("# notes\n\nBROKEN half-way through an edit\n")

    out = _push(repo)

    assert "SAW # notes  good" in out.replace("\n", " ")


def test_the_full_check_runs_against_the_pushed_commit_not_the_working_tree(repo):
    """The same gap in the other branch: check.sh ran in this checkout, so
    a commit whose code was broken passed on a fix left uncommitted. (The
    stub stays executable: rewriting a file keeps its mode.)"""
    _commit(repo, "scripts/check.sh", '#!/usr/bin/env bash\necho "FULL-CHECK saw $(cat app.py)"\n')
    _stamp(repo)
    _commit(repo, "app.py", "x = 2\n")
    (repo / "app.py").write_text("x = 3  # on disk only\n")

    out = _push(repo)

    assert "FULL-CHECK saw x = 2" in out
    assert "on disk only" not in out


def test_a_full_check_that_fails_on_the_pushed_commit_refuses_the_push(repo):
    _commit(repo, "scripts/check.sh", "#!/usr/bin/env bash\ngrep -q 'x = 1' app.py\n")
    _stamp(repo)
    _commit(repo, "app.py", "x = 2\n")
    (repo / "app.py").write_text("x = 1\n")

    assert "nothing was pushed" in _push(repo, ok=False)


def test_each_tree_pushed_is_checked_once(repo):
    """Two refs at one commit are one run; two docs-only commits are two."""
    _stamp(repo)
    _commit(repo, "docs/notes.md", "# notes\n\none\n")
    first = _git(repo, "rev-parse", "HEAD")
    _commit(repo, "docs/notes.md", "# notes\n\ntwo\n")
    second = _git(repo, "rev-parse", "HEAD")

    same = _push(repo, refs=[f"refs/heads/main {first}", f"refs/heads/copy {first}"])
    both = _push(repo, refs=[f"refs/heads/main {first}", f"refs/heads/next {second}"])

    assert same.count("DOCS-CHECK") == 1
    assert both.count("DOCS-CHECK") == 2


def test_check_sh_records_into_the_git_folder_a_worktree_shares(repo, tmp_path):
    """The hook runs check.sh in a worktree, and a record left in that
    worktree's private git folder went when the worktree was removed: the
    next push of the same tree would have run everything again."""
    script = (REPO_ROOT / "scripts" / "check.sh").read_text()
    line = next(text for text in script.splitlines() if text.strip().startswith('STAMP="$(git'))
    probe = f"#!/usr/bin/env bash\nset -euo pipefail\n{line.strip()}\necho \"$STAMP\"\n"
    worktree = tmp_path / "wt"
    _git(repo, "worktree", "add", "-q", "--detach", str(worktree), "HEAD")
    try:
        where = subprocess.run(
            ["bash", "-c", probe], cwd=worktree, check=True, capture_output=True, text=True
        ).stdout.strip()
    finally:
        _git(repo, "worktree", "remove", "--force", str(worktree))

    assert where == str(Path(_git(repo, "rev-parse", "--absolute-git-dir")) / "omnichest-checked-tree")
