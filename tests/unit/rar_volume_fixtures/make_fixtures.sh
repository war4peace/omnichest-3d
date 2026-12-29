#!/usr/bin/env bash
# Rebuilds the RAR sets tests/unit/test_rar_volume_chain.py reads. `rar`
# is not free software and the unit suite must not need it, so the sets
# are built once, here, and checked in; unrar - which the tool needs
# anyway - is all the tests use.
#
#   tithe.partN.rar  RAR5, three volumes, a file crossing each boundary
#   other.partN.rar  RAR5, three volumes, the same names, other sizes
#   whole.rar        RAR5, one ordinary archive
#
# No RAR4 set: RAR 7 no longer writes RAR4, so the tests build that
# header byte by byte, as tests/unit/test_rar_volume_header.py does.
#
# Needs: rar 7.x, python3. Run from this folder.
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT
make_pack() {  # $1 folder, $2 size of each model, $3 seed
    mkdir -p "$1/Pack"
    python3 - "$1/Pack" "$2" "$3" <<'PY'
import random, sys
from pathlib import Path
folder, size, seed = Path(sys.argv[1]), int(sys.argv[2]), int(sys.argv[3])
rng = random.Random(seed)
(folder / "readme.txt").write_text("printed at 0.05 mm\n")
for name in ("Fusilier-PoseA.stl", "Fusilier-PoseB.stl"):
    (folder / name).write_bytes(bytes(rng.getrandbits(8) for _ in range(size)))
PY
    touch -d "2026-01-15 03:12:07" "$1/Pack"/*
}
make_pack "$work/tithe" 12000 1
make_pack "$work/other" 12500 2
rm -f "$here"/*.rar
(cd "$work/tithe" && rar a -ma5 -m0 -v10k -idq "$here/tithe.rar" Pack/readme.txt Pack/Fusilier-PoseA.stl Pack/Fusilier-PoseB.stl)
(cd "$work/other" && rar a -ma5 -m0 -v10k -idq "$here/other.rar" Pack/readme.txt Pack/Fusilier-PoseA.stl Pack/Fusilier-PoseB.stl)
(cd "$work/tithe" && rar a -ma5 -m0 -idq "$here/whole.rar" Pack/readme.txt)
ls -l "$here"/*.rar
