#!/usr/bin/env bash
# Writes the notices of the code compiled into one platform's helper, the
# licence of each module it holds and of Go itself, as each ships them:
#
#     scripts/helper-notices.sh windows|linux|darwin OUT
#
# Each helper is one program, and each of those licences asks that its
# notice go with a copy handed on in binary form. scripts/build-helper.sh
# writes the result beside each platform's build, where the Computers page
# links it, and scripts/build-mac-app.sh puts it in the Mac app's
# Resources. The modules are the ones `go list -deps` finds in that
# platform's build, as build-helper.sh lists its sources, so a module
# added to the helper is named without anyone remembering to. A module
# with no licence file stops the build. The text depends only on the
# modules go.sum pins and on Go's version, so two builds of one commit
# write the same bytes, and the Mac's zip with them.
set -euo pipefail
cd "$(dirname "$0")/.."
REPO="$PWD"
GO="${GO:-/usr/local/go/bin/go}"

if [ $# -ne 2 ]; then
    echo "usage: scripts/helper-notices.sh windows|linux|darwin OUT" >&2
    exit 2
fi
platform=$1
out=$2
case "$platform" in
    windows) label=Windows arch=amd64 cgo=0 ;;
    linux) label=Linux arch=amd64 cgo=0 ;;
    # Listed with CGO on, as build-helper.sh's sources() lists it: the
    # menu bar's files are left out without it. Listing needs no compiler.
    darwin) label=Mac arch=arm64 cgo=1 ;;
    *)
        echo "usage: scripts/helper-notices.sh windows|linux|darwin OUT" >&2
        exit 2
        ;;
esac
case "$out" in /*) ;; *) out="$PWD/$out" ;; esac

cd "$REPO/helper"
goroot="$("$GO" env GOROOT)"
goversion="$("$GO" env GOVERSION)"
# "<path> <version> <dir>", one a module, in a fixed order.
modules="$(GOOS="$platform" GOARCH="$arch" CGO_ENABLED="$cgo" "$GO" list -deps \
    -f '{{if not .Standard}}{{with .Module}}{{if not .Main}}{{.Path}} {{.Version}} {{.Dir}}{{end}}{{end}}{{end}}' . |
    LC_ALL=C sort -u)"

# licence_files prints the files in `dir` that carry a licence or its
# notice: LICENSE, LICENCE, COPYING, NOTICE, and the PATENTS grant Go's
# own projects ship beside their licence. Sorted, so the order is fixed.
licence_files() {
    find "$1" -maxdepth 1 -type f | LC_ALL=C sort |
        grep -iE '/(licen[cs]e|copying|notice|patents)([._-][^/]*)?$' || true
}

tmp="$(mktemp "$out.XXXXXX")"
trap 'rm -f "$tmp"' EXIT
{
    echo "Third-party notices: the OmniChest 3D helper for $label"
    echo
    echo "The helper is one program. Besides its own code it holds the code"
    echo "below, compiled into it, each under its own license. Each license asks"
    echo "that its notice go with a copy of the program handed on, so they"
    echo "follow here as each one ships them."
    echo
    echo "  Go, its runtime and standard library, $goversion"
    while read -r path version _dir; do
        [ -n "$path" ] || continue
        echo "  $path $version"
    done <<< "$modules"
    section() {  # name, then the files
        local name=$1 file
        shift
        for file in "$@"; do
            echo
            printf '=%.0s' {1..72}
            echo
            echo "$name: $(basename "$file")"
            printf '=%.0s' {1..72}
            echo
            echo
            cat "$file"
        done
    }
    mapfile -t files < <(licence_files "$goroot")
    if [ "${#files[@]}" -eq 0 ]; then
        echo "Go at $goroot has no license file" >&2
        exit 1
    fi
    section "Go $goversion" "${files[@]}"
    while read -r path version dir; do
        [ -n "$path" ] || continue
        mapfile -t files < <(licence_files "$dir")
        if ! printf '%s\n' "${files[@]}" | grep -qiE '/(licen[cs]e|copying)[^/]*$'; then
            echo "$path $version has no license file in $dir" >&2
            exit 1
        fi
        section "$path $version" "${files[@]}"
    done <<< "$modules"
} > "$tmp"
chmod 0644 "$tmp"
mv -f "$tmp" "$out"
trap - EXIT
