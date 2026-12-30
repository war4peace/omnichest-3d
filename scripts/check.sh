#!/usr/bin/env bash
# The one definition of "the checks".
#
# Called by .githooks/pre-push, and by a CI wherever one runs, so the two
# can never drift into running different things - which is the usual way a
# green CI badge stops meaning anything.
set -euo pipefail

cd "$(dirname "$0")/.."
PYTHON="${PYTHON:-.venv/bin/python}"

# --- what was checked, so .githooks/pre-push need not check it again ---
#
# The tree these checks run against, as git would commit it: every
# tracked and untracked file that is not ignored, fingerprinted with a
# scratch copy of the index (the real one is never touched). Taken
# BEFORE the checks and again after, and recorded only if the two agree
# and everything passed - a file edited while the suite ran means the
# suite did not test what is on disk now.
#
# The pre-push hook compares this with what is being pushed: the same
# tree needs nothing more, and a difference confined to the documents
# test_docs.py reads needs only that one file rather than the whole suite
# again.
#
# Silent outside a git checkout (a source tarball, a Docker build
# context): there is nothing to record against, and the checks
# themselves do not need git.
checked_tree() {
    local index
    index="$(git rev-parse --git-dir)/omnichest-check-index"
    cp "$(git rev-parse --git-dir)/index" "$index" 2>/dev/null || rm -f "$index"
    GIT_INDEX_FILE="$index" git add -A . >/dev/null 2>&1
    GIT_INDEX_FILE="$index" git write-tree
    rm -f "$index"
}
#
# Recorded in the repository's own git folder, which a worktree shares:
# the pre-push hook runs these checks in a worktree of the commit being
# pushed, and a record left in that worktree's private folder went with
# it when it was removed.
STAMP=""
if git rev-parse --git-dir >/dev/null 2>&1; then
    STAMP="$(git rev-parse --path-format=absolute --git-common-dir)/omnichest-checked-tree"
    TREE_BEFORE="$(checked_tree)"
fi

echo "==> ruff check"
"$PYTHON" -m ruff check .

# tests/unit ONLY, and that is deliberate rather than a shortcut: the
# browser tests need Chromium, and a test that reads real downloads has no
# place in every push. In parallel, one worker
# per core (pytest-xdist, requirements-dev.txt). The suite is CPU-bound, so its
# time is divided by the cores. `worksteal` rather than the default `load`,
# because the tests are very uneven - a thumbnail test that starts a real render
# pool is a hundred times a unit test's cost - and an idle worker takes work from
# a busy one instead of waiting for the slowest queue to drain.
echo "==> build the readers in C (ufbx, .3mf)"
scripts/build-readers.sh
echo "==> pytest tests/unit"
"$PYTHON" -m pytest tests/unit -q -n auto --dist worksteal

# The helper (architecture.md, "The helper"). Its platform-neutral half and
# its Linux half are tested here; the Windows half is only vetted and built,
# since Linux cannot run it. Both matter: the build is what proves it still
# cross-compiles without cgo, which is the whole reason it is written in Go.
GO="${GO:-/usr/local/go/bin/go}"
if ! command -v "$GO" >/dev/null 2>&1; then
    echo "Go is not installed at $GO - the helper cannot be checked." >&2
    echo "Install it (see docs/developer-notes.md, 'Working on it') or set GO=/path/to/go." >&2
    exit 1
fi
# -race, because the helper is a program made of goroutines - a relay
# loop, a UI thread, dialogs queued between them - and the suite is
# clean under it today. Cheap to keep clean, expensive to make clean
# again later.
echo "==> go vet and test -race (helper)"
(cd helper && "$GO" vet ./... && "$GO" test -race ./...)
# The live check runs against a real server, so nothing here runs it -
# but it is compiled, because nothing else compiled it either, and it
# stopped building for four days when opener.Files grew a method.
echo "==> go vet the live check (helper)"
(cd helper && "$GO" vet -tags live ./internal/livecheck/)
echo "==> go build for windows (helper)"
(cd helper && CGO_ENABLED=0 GOOS=windows GOARCH=amd64 "$GO" vet ./... \
    && CGO_ENABLED=0 GOOS=windows GOARCH=amd64 "$GO" build -o /dev/null .)
# The Linux helper is tested above, on this machine, and built here
# the way it is shipped: without cgo, so it is one file that runs on any
# x86-64 desktop.
echo "==> go build for linux (helper)"
(cd helper && CGO_ENABLED=0 GOOS=linux GOARCH=amd64 "$GO" build -o /dev/null .)
# The Mac helper's menu bar is compiled by Apple's compiler, so the Mac build
# is made on the Mac. Every package but the two that hold it is vetted here
# for the Mac as well.
echo "==> go vet for macos (helper, all but the menu bar's packages)"
(cd helper && mac_packages="$(CGO_ENABLED=0 GOOS=darwin GOARCH=arm64 "$GO" list ./... |
    grep -v -e '^omnichest3d/helper$' -e '/internal/macdesk$')" &&
    CGO_ENABLED=0 GOOS=darwin GOARCH=arm64 "$GO" vet $mac_packages)

if [ -n "$STAMP" ]; then
    if [ "$(checked_tree)" = "$TREE_BEFORE" ]; then
        echo "$TREE_BEFORE" > "$STAMP"
        echo "==> all green - recorded tree ${TREE_BEFORE:0:12} as checked"
    else
        echo "==> all green, but files changed while the checks ran - not recorded as checked"
    fi
fi
