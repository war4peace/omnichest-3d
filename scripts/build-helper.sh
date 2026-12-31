#!/usr/bin/env bash
# Builds the helper for Windows, Linux, a Mac or all three, and puts each where
# the WebUI serves it from (architecture.md, "The helper"):
#
#     scripts/build-helper.sh [windows|linux|mac|all]     (all when none is named)
#
# It cross-compiles Windows' and Linux' programs: Go builds both on this Linux
# server, so a release needs no Windows machine. CGO is off, which is what keeps
# that true. The Mac's menu bar is compiled by Apple's compiler, so the Mac helper
# is built on the test Mac over SSH (scripts/build-mac-app.sh; `ssh helper-mac`, or
# HELPER_MAC_HOST), last, and a Mac that does not answer stops only its build. The
# output is omnichest3d/webui/helper/<platform>/, which is ignored by git - each
# program is a build artifact, not source. Beside each program go helper.json and
# THIRD-PARTY-NOTICES.txt, the licences of the code compiled into it
# (scripts/helper-notices.sh).
set -euo pipefail

cd "$(dirname "$0")/.."
REPO="$PWD"
GO="${GO:-/usr/local/go/bin/go}"
PYTHON="${PYTHON:-$REPO/.venv/bin/python}"
# Both are used after this script has moved into helper/, so a relative
# one would stop working there.
case "$PYTHON" in /*) ;; *) PYTHON="$REPO/$PYTHON" ;; esac
DEST_ROOT="$REPO/omnichest3d/webui/helper"

# The Mac is "darwin" in what is built, as Go and the helper name it.
case "${1:-all}" in
    windows) platforms=(windows) ;;
    linux) platforms=(linux) ;;
    mac) platforms=(darwin) ;;
    all) platforms=(windows linux darwin) ;;
    *)
        echo "usage: scripts/build-helper.sh [windows|linux|mac|all]" >&2
        exit 2
        ;;
esac

if ! command -v "$GO" >/dev/null 2>&1; then
    echo "Go is not installed at $GO. Set GO=/path/to/go, or install it (see docs/developer-notes.md)." >&2
    exit 1
fi

# The helper's own version, and each platform's own: it moves only when
# that platform's helper changes, so a release of the tool that leaves
# it alone rebuilds it to the same version and the same bytes, and no
# computer is offered an update it does not need. Checked before
# anything is built.
for platform in "${platforms[@]}"; do
    version="$(tr -d '[:space:]' < "helper/VERSION.$platform" 2>/dev/null || true)"
    if ! [[ "$version" =~ ^[0-9]+\.[0-9]+\.[0-9]+(\.[0-9]+)?$ ]]; then
        echo "helper/VERSION.$platform holds no version like 0.1.1 or 0.1.1.1: '$version'" >&2
        exit 1
    fi
done

# sources lists, from the repository's root, what one platform's build
# compiles out of helper/: the Go files and embedded files of every
# package it builds for that platform (`go list -deps` with its GOOS, so
# Linux's own files are not Windows' and the other way round), go.mod and
# go.sum, which pin everything from outside, its version file, for Windows
# the resources go-winres builds the program's icon and version
# information from, and for the Mac the script that puts its app together
# and the pictures its icon is made of. The Mac's is listed with CGO on:
# without it the menu bar's file for the Mac is left out without a word,
# and listing needs no compiler. A file that calls Apple's code (`import
# "C"`) is in CgoFiles, not GoFiles, and C and Objective-C files beside it
# in their own lists, so all of them are named: with GoFiles alone a
# change to one of the Mac's five such files moved nothing, and the zip
# served would have been kept. With CGO off, as Windows and Linux are
# listed, those lists are empty.
sources() {
    local platform=$1 arch=amd64 cgo=0
    if [ "$platform" = darwin ]; then
        arch=arm64 cgo=1
    fi
    (
        cd "$REPO/helper"
        GOOS="$platform" GOARCH="$arch" CGO_ENABLED="$cgo" "$GO" list -deps \
            -f '{{if not .Standard}}{{$d := .Dir}}{{range .GoFiles}}{{$d}}/{{.}}
{{end}}{{range .CgoFiles}}{{$d}}/{{.}}
{{end}}{{range .CFiles}}{{$d}}/{{.}}
{{end}}{{range .MFiles}}{{$d}}/{{.}}
{{end}}{{range .HFiles}}{{$d}}/{{.}}
{{end}}{{range .EmbedFiles}}{{$d}}/{{.}}
{{end}}{{end}}' .
    ) | while IFS= read -r path; do
        case "$path" in "$REPO/helper/"*) echo "${path#"$REPO/"}" ;; esac
    done
    echo "helper/go.mod"
    echo "helper/go.sum"
    echo "helper/VERSION.$platform"
    if [ "$platform" = windows ]; then
        echo "helper/winres"
    fi
    if [ "$platform" = darwin ]; then
        echo "scripts/build-mac-app.sh"
        # The notices it writes are in the app, so in the zip's bytes.
        echo "scripts/helper-notices.sh"
        local size
        for size in 16 32 64 128 256; do
            echo "helper/winres/icon-$size.png"
        done
    fi
}

# package_dirs are the folders of those files, each on its own: a file
# deleted from one changes the build without being among the files left.
package_dirs() {
    local file
    for file in "$@"; do
        case "$file" in *.go) echo ":(glob)$(dirname "$file")/*" ;; esac
    done | sort -u
}

# last_change prints the last commit to what `platform`'s build compiles
# (the repository's HEAD would give an unchanged helper a new version with
# every commit outside it), with "-dirty" after it when the working tree
# changes any of it, or "unknown". A Linux-only change leaves the Windows
# build's commit, version, time and bytes as they were, and the other way
# round; a change both compile moves both.
last_change() {
    local platform=$1 commit deleted
    local -a files dirs
    mapfile -t files < <(sources "$platform")
    if [ "${#files[@]}" -le 3 ]; then
        echo "go list found nothing the $platform build compiles" >&2
        return 1
    fi
    mapfile -t dirs < <(package_dirs "${files[@]}")
    commit="$(git log -1 --format=%h -- "${files[@]}" 2>/dev/null || true)"
    deleted="$(git log -1 --format=%h --diff-filter=D -- "${dirs[@]}" 2>/dev/null || true)"
    if [ -n "$deleted" ] && { [ -z "$commit" ] || git merge-base --is-ancestor "$commit" "$deleted" 2>/dev/null; }; then
        commit="$deleted"
    fi
    if [ -z "$commit" ]; then
        commit="unknown"
    fi
    if ! git diff --quiet HEAD -- "${files[@]}" 2>/dev/null ||
        [ -n "$(git ls-files --others --exclude-standard -- "${files[@]}" 2>/dev/null)" ]; then
        commit="$commit-dirty"
    fi
    echo "$commit"
}

# A helper that changed since the last release carries the number of the
# release it changes in, the tool's next one: on the 0.1.4-experimental
# branch, a helper changed since v0.1.3 is 0.1.4, as the tool will be
# when the branch is folded. One left alone keeps its number, so it is
# rebuilt to the same bytes and no computer is offered an update. Off
# such a branch (main, for an emergency patch), its number must at least
# be newer than the release's. Checked before the tests run and anything
# is built.
release="$(git describe --tags --abbrev=0 --match 'v[0-9]*' 2>/dev/null || true)"
release_version="${release#v}"
branch_version="$(git branch --show-current 2>/dev/null |
    sed -nE 's/^([0-9]+\.[0-9]+\.[0-9]+(\.[0-9]+)?)-experimental$/\1/p')"
newer_than() {
    [ "$1" != "$2" ] && [ "$(printf '%s\n%s\n' "$1" "$2" | sort -V | tail -n 1)" = "$1" ]
}
if [ -n "$release" ]; then
    for platform in "${platforms[@]}"; do
        version="$(tr -d '[:space:]' < "helper/VERSION.$platform")"
        commit="$(last_change "$platform")"
        if [ "$commit" = unknown ] || { [[ "$commit" != *-dirty ]] &&
            git merge-base --is-ancestor "$commit" "$release" 2>/dev/null; }; then
            continue
        fi
        if [ -n "$branch_version" ] && [ "$version" != "$branch_version" ]; then
            echo "the $platform helper changed since $release, so it takes this branch's number:" \
                "helper/VERSION.$platform says $version, where it is $branch_version" >&2
            exit 1
        fi
        if ! newer_than "$version" "$release_version"; then
            echo "the $platform helper changed since $release, so its number is newer than" \
                "$release_version: helper/VERSION.$platform says $version" >&2
            exit 1
        fi
    done
fi

echo "==> go vet and go test -race (helper)"
cd "$REPO/helper"
"$GO" vet ./...
# -race here as well as in check.sh: nothing should be shipped that the
# race detector has not seen.
"$GO" test -race ./...
cd "$REPO"

build() {
    local platform=$1
    local version file_version commit dirty="" full built_at dest program goos_flags
    version="$(tr -d '[:space:]' < "helper/VERSION.$platform")"
    # The last commit to what THIS build compiles (last_change).
    commit="$(last_change "$platform")"
    if [[ "$commit" == *-dirty ]]; then
        dirty="yes"
    fi
    full="$version+$commit"
    # The COMMIT's time, not the clock, for a clean tree. Two builds of one
    # commit are then byte-identical, so the hash on the download page means
    # something a second person can reproduce. A dirty tree has no commit
    # that describes it, so it keeps the wall clock, which is also what
    # makes "rebuild and reinstall" work while the helper is being changed.
    built_at=""
    if [ -z "$dirty" ] && [ "$commit" != unknown ]; then
        built_at="$(git log -1 --format=%cI "$commit" 2>/dev/null || true)"
    fi
    if [ -z "$built_at" ]; then
        built_at="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
    fi

    dest="$DEST_ROOT/$platform"
    mkdir -p "$dest"
    # The licences of what is compiled into it, which each asks to go
    # with a copy handed on; the Computers page links them beside the hash.
    # Written first, aside, and put beside the program once it is built:
    # a module whose licence cannot be found stops the build before
    # anything served changes.
    notices_tmp="$(mktemp)"
    "$REPO/scripts/helper-notices.sh" "$platform" "$notices_tmp"
    local arch=amd64
    if [ "$platform" = darwin ]; then
        arch=arm64
        program="OmniChest3D-Helper-Mac.zip"
        echo "==> build for mac ($full)"
        if ! build_mac "$full" "$built_at" "$dest" "$program" "$dirty"; then
            mac_failed="yes"
            rm -f "$notices_tmp"
            return 0
        fi
    fi
    cd "$REPO/helper"
    if [ "$platform" = darwin ]; then
        :
    elif [ "$platform" = windows ]; then
        program="OmniChest3D-Helper.exe"
        # Windows wants four numbers in a file version; an emergency
        # patch's 0.x.y.1 has them already.
        file_version="$version"
        if [[ "$version" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]]; then
            file_version="$version.0"
        fi
        echo "==> resources for windows (icon, manifest, version)"
        # Without GOOS set, deliberately: a tool built from a tool
        # directive is built for the target platform, so GOOS=windows
        # here would produce a Windows go-winres that cannot run on this
        # server.
        "$GO" tool go-winres make --arch amd64 --product-version "$full" --file-version "$file_version"
        goos_flags="-H=windowsgui "
    else
        program="OmniChest3D-Helper"
        goos_flags=""
    fi
    if [ "$platform" != darwin ]; then
        echo "==> build for $platform ($full)"
        CGO_ENABLED=0 GOOS="$platform" GOARCH=amd64 "$GO" build \
            -trimpath -buildvcs=false \
            -ldflags "${goos_flags}-s -w -X main.version=$full -X main.buildTime=$built_at" \
            -o "$dest/$program" .
        # No UPX, and Windows' version resource stays: both are what
        # antivirus software looks at when deciding whether an unsigned
        # program is suspicious.
        chmod 0755 "$dest/$program"
    fi
    cd "$REPO"

    local size sha
    size="$(stat -c %s "$dest/$program")"
    sha="$(sha256sum "$dest/$program" | cut -d' ' -f1)"
    "$PYTHON" - "$dest" "$full" "$size" "$sha" "$built_at" "$platform/$arch" <<'PY'
import json, sys
from pathlib import Path

dest, version, size, sha, built_at, go = sys.argv[1:7]
Path(dest, "helper.json").write_text(
    json.dumps(
        {"version": version, "size": int(size), "sha256": sha, "built_at": built_at, "go": go},
        indent=2,
    )
    + "\n"
)
PY
    mv -f "$notices_tmp" "$dest/THIRD-PARTY-NOTICES.txt"
    echo "built $dest/$program"
    echo "  version $full, $((size / 1024 / 1024)) MB, sha256 $sha"
}

# build_mac builds the Mac's app, zipped, on the test Mac
# (scripts/build-mac-app.sh, which vets and tests it there first), beside
# the zip served, and puts it in its place. A Mac that does not answer
# over SSH, or a build that fails, is said, and only the Mac's build
# stops. Two builds of one commit were the same bytes when measured; one
# that is not, of the clean commit the zip served is of, is said, and the
# zip served is kept, so its hash stays true for everyone who has it.
# Every step's failure is answered here, as the caller's `if` turns `set
# -e` off in here.
build_mac() {
    local full=$1 built_at=$2 dest=$3 program=$4 dirty=$5
    local mac="${HELPER_MAC_HOST:-helper-mac}" reason served=""
    if ! reason="$(ssh -o ConnectTimeout=10 -o BatchMode=yes "$mac" true 2>&1)"; then
        echo "the Mac ($mac) did not answer over SSH, so the Mac helper was not built: ${reason:-no answer}" >&2
        return 1
    fi
    if ! HELPER_MAC_HOST="$mac" "$REPO/scripts/build-mac-app.sh" "$full" "$built_at" "$dest/$program.new"; then
        rm -f "$dest/$program.new"
        echo "the Mac helper's build failed on $mac (above), so it was not built" >&2
        return 1
    fi
    if [ -f "$dest/$program" ] && [ -f "$dest/helper.json" ]; then
        served="$("$PYTHON" -c 'import json, sys; print(json.load(open(sys.argv[1])).get("version", ""))' "$dest/helper.json" 2>/dev/null || true)"
    fi
    if [ -z "$dirty" ] && [ "$served" = "$full" ] && ! cmp -s "$dest/$program" "$dest/$program.new"; then
        echo "this build of $full is not the same bytes as the one served, built from the same commit:" \
            "the one served is kept" >&2
        rm -f "$dest/$program.new"
        return 0
    fi
    mv -f "$dest/$program.new" "$dest/$program"
}

mac_failed=""
notices_tmp=""
trap 'rm -f "$notices_tmp"' EXIT
for platform in "${platforms[@]}"; do
    build "$platform"
done
if [ -n "$mac_failed" ]; then
    exit 1
fi
