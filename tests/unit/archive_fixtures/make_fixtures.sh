#!/usr/bin/env bash
# Rebuilds the three archives tests/unit/test_real_archives.py reads:
# Pack/, as each kind's own program packs it.
#
#   pack.zip  Info-ZIP's zip, deflated
#   pack.rar  RAR5, rar 7.x, compressed (-m5)
#   pack.7z   7-Zip, LZMA2
#
# Compressed on purpose: the archives under tests/unit/rar_volume_fixtures/
# are stored (-m0) so that a file crosses each volume boundary where it
# should, and a stored archive never runs a decompressor. `rar` is not
# free software and the unit suite must not need it, so these are built
# once, here, and checked in; the tests need only unzip, unrar and 7z,
# which the tool needs anyway.
#
# Pack/ is the source and the answer: the tests compare what comes out
# with it, byte for byte. One name carries an en dash, as real vendors'
# names do.
#
# Needs: zip, rar 7.x, 7z. Run from this folder.
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT
cp -r "$here/Pack" "$work/Pack"
find "$work/Pack" -exec touch -d "2026-01-15 03:12:07" {} +
rm -f "$here"/pack.zip "$here"/pack.rar "$here"/pack.7z
(cd "$work" && zip -q -r -X "$here/pack.zip" Pack)
(cd "$work" && rar a -ma5 -m5 -idq "$here/pack.rar" Pack)
(cd "$work" && 7z a -bd -bso0 "$here/pack.7z" Pack)
ls -l "$here"/pack.*
