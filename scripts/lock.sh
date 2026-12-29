#!/usr/bin/env bash
# Writes requirements.lock and requirements-build.lock, each pin with the
# hashes of its files on PyPI:
#
#     scripts/lock.sh                       keeps every pin as it is
#     scripts/lock.sh --upgrade-package X   moves X, and what X needs
#
# requirements.lock is the whole runtime set, transitives included, from
# requirements.txt; requirements-build.lock is what builds the tool's own
# wheel, from pyproject.toml's [build-system]. The image installs both with
# `pip install --require-hashes`, which refuses a file whose bytes are not
# the ones locked. pip-compile keeps the pins it finds in a lock unless told
# to move one, so a run after a change to requirements.txt moves only what
# that change needs. It resolves for the Python it runs on, which has to be
# the image's 3.14; pip-tools goes into a venv of its own, thrown away after.
set -euo pipefail
cd "$(dirname "$0")/.."
PYTHON="${PYTHON:-python3}"
if ! "$PYTHON" -c 'import sys; sys.exit(sys.version_info[:2] != (3, 14))'; then
    echo "the locks are made with Python 3.14, the image's; $PYTHON is $("$PYTHON" -V 2>&1). Set PYTHON." >&2
    exit 1
fi
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT
"$PYTHON" -m venv "$work/venv"
"$work/venv/bin/pip" install --quiet "pip-tools==7.7.0"
# Named in each lock's header as the way to remake it.
export CUSTOM_COMPILE_COMMAND="scripts/lock.sh"
compile=("$work/venv/bin/pip-compile" --quiet --generate-hashes --strip-extras --allow-unsafe "$@")
"${compile[@]}" --output-file requirements.lock requirements.txt
"${compile[@]}" --all-build-deps --only-build-deps --output-file requirements-build.lock pyproject.toml
echo "wrote requirements.lock and requirements-build.lock"
