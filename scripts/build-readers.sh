#!/usr/bin/env bash
# Builds the two readers that are written in C, each into a library beside its
# source, which Python loads:
#
# - the FBX reader: ufbx, vendored in omnichest3d/rendering/ufbx/ at v0.23.1, and
#   the tool's wrapper over it (rendering/fbx_mesh.py). Without it every FBX is
#   read by assimp alone, and FBX 6.1 files, of 2010 and earlier, go without a
#   thumbnail.
# - the fast reader of a .3mf's mesh, omnichest3d/rendering/native/threemf_scan.c
#   (rendering/threemf_text.py). Without it a large .3mf takes many times as long
#   to open.
#
# The server log says once which one is missing. The libraries are build
# artifacts and ignored by git, as the Windows helper is
# (scripts/build-helper.sh).
#
# Run it after a checkout that changes either folder, and on a new install. It
# needs a C compiler (Debian/Ubuntu: apt install gcc).
set -euo pipefail

cd "$(dirname "$0")/.."
READERS="omnichest3d/rendering"
CC="${CC:-cc}"

if ! command -v "$CC" >/dev/null 2>&1; then
    echo "No C compiler at $CC. Install one (apt install gcc), or set CC=/path/to/cc." >&2
    exit 1
fi

# build OUT SOURCE...: into a temporary file and then moved, so a server reading
# the library mid-build never loads half of one.
build() {
    local out="$1"
    shift
    "$CC" -O2 -fPIC -shared -I"$(dirname "$out")" -o "$out.tmp" "$@" -lm
    mv -f "$out.tmp" "$out"
    echo "built $out"
}

build "$READERS/ufbx/libomnichest_ufbx.so" "$READERS/ufbx/omnichest_ufbx.c" "$READERS/ufbx/ufbx.c" &
FBX=$!
build "$READERS/native/libomnichest_threemf.so" "$READERS/native/threemf_scan.c"
wait "$FBX"
