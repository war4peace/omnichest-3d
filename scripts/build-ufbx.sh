#!/usr/bin/env bash
# Builds the FBX reader: ufbx, vendored in omnichest3d/rendering/ufbx/ at v0.23.1,
# and the tool's wrapper over it, into
# omnichest3d/rendering/ufbx/libomnichest_ufbx.so, which rendering/fbx_mesh.py
# loads. The library is a build artifact and ignored by git, as the Windows helper
# is (scripts/build-helper.sh).
#
# Without it every FBX is read by assimp alone: FBX 6.1 files, of 2010 and
# earlier, then go without a thumbnail, and the server log says so once.
#
# Run it after a checkout that changes omnichest3d/rendering/ufbx/, and on a
# new install. It needs a C compiler (Debian/Ubuntu: apt install gcc).
set -euo pipefail

cd "$(dirname "$0")/.."
SRC="omnichest3d/rendering/ufbx"
OUT="$SRC/libomnichest_ufbx.so"
CC="${CC:-cc}"

if ! command -v "$CC" >/dev/null 2>&1; then
    echo "No C compiler at $CC. Install one (apt install gcc), or set CC=/path/to/cc." >&2
    exit 1
fi

# Into a temporary file and then moved, so a server reading the library
# mid-build never loads half of one.
"$CC" -O2 -fPIC -shared -I"$SRC" -o "$OUT.tmp" "$SRC/omnichest_ufbx.c" "$SRC/ufbx.c" -lm
mv -f "$OUT.tmp" "$OUT"
echo "built $OUT"
