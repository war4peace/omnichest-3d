#!/usr/bin/env bash
# Builds the Mac helper, "OmniChest 3D Helper.app", on the test Mac over SSH,
# and brings it back zipped:
#
#     scripts/build-mac-app.sh VERSION BUILT_AT OUT.zip
#
# VERSION is the helper's (0.1.4+abc1234), BUILT_AT its build time
# (2026-11-29T12:00:00Z). The menu bar is compiled by Apple's compiler, which
# this server does not have, so the helper's sources go to the Mac (`ssh
# helper-mac`, or HELPER_MAC_HOST), are vetted and tested there, built for Apple
# Silicon and macOS 13 or later, put together as an app, signed the basic way
# and zipped. scripts/build-helper.sh runs it for the Mac's build.
set -euo pipefail

cd "$(dirname "$0")/.."
REPO="$PWD"
MAC="${HELPER_MAC_HOST:-helper-mac}"

if [ $# -ne 3 ]; then
    echo "usage: scripts/build-mac-app.sh VERSION BUILT_AT OUT.zip" >&2
    exit 2
fi
version=$1
built_at=$2
out=$3
# Both go into Info.plist and the linker's command line as they are.
if ! [[ "$version" =~ ^[0-9]+(\.[0-9]+){2,3}(\+[0-9A-Za-z.-]+)?$ ]]; then
    echo "not a helper version like 0.1.4 or 0.1.4+abc1234: '$version'" >&2
    exit 2
fi
if ! [[ "$built_at" =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9:]{8}(Z|[+-][0-9]{2}:[0-9]{2})$ ]]; then
    echo "not a build time like 2026-11-29T12:00:00Z: '$built_at'" >&2
    exit 2
fi
case "$out" in /*) ;; *) out="$REPO/$out" ;; esac
# The build time as touch(1) on the Mac takes it, in UTC: every file in
# the zip is dated to it.
stamp="$(date -u -d "$built_at" +%Y%m%d%H%M.%S)"

# A folder of its own on the Mac, emptied each time, so nothing of an
# earlier build is compiled into this one.
remote="omnichest-helper-build"

# The licences of the code compiled into it, written here, where the
# module cache is the one go.sum was checked against, and put in the
# app's Resources.
notices="$(mktemp)"
trap 'rm -f "$notices"' EXIT
"$REPO/scripts/helper-notices.sh" darwin "$notices"

echo "==> sending helper/ to $MAC"
tar -C "$REPO/helper" -cf - . |
    ssh "$MAC" "rm -rf ~/$remote && mkdir -p ~/$remote/src && tar -C ~/$remote/src -xf -"
ssh "$MAC" "cat > ~/$remote/THIRD-PARTY-NOTICES.txt" < "$notices"

echo "==> vet, test and build on $MAC ($version)"
ssh "$MAC" bash -s -- "$remote" "$version" "$built_at" "$stamp" <<'REMOTE'
set -euo pipefail
remote=$1 version=$2 built_at=$3 stamp=$4
export PATH="/usr/local/go/bin:$PATH"
cd ~/"$remote/src"

go vet ./...
go test -race ./...

# Apple's compiler marks a program with the macOS it is built on unless told
# otherwise: built the plain way, the menu bar's part said 27.2 and no older
# Mac would start it. 13.0 is the oldest Go 1.27 builds for.
export CGO_ENABLED=1 GOOS=darwin GOARCH=arm64
export CGO_CFLAGS="-O2 -mmacosx-version-min=13.0" CGO_LDFLAGS="-mmacosx-version-min=13.0"

# One ID for every build (LC_UUID). macOS keeps an app's leave to use the
# local network by it, and the linker gives each build its own: an update
# then had every connection refused within seconds, its switch still on,
# until the person turned that off and on. With one ID, three updates in a
# row were never cut off, and one with another ID was. Never change it: it
# is uuid5(DNS, org.omnichest3d.helper).
app_id="3F754759-4AF2-5F84-B3BF-0D39F6044C83"
app="$HOME/$remote/out/OmniChest 3D Helper.app"
mkdir -p "$app/Contents/MacOS" "$app/Contents/Resources"
go build -trimpath -buildvcs=false \
    -ldflags "-s -w -B 0x${app_id//-/} -X main.version=$version -X main.buildTime=$built_at" \
    -o "$app/Contents/MacOS/OmniChest 3D Helper" .
built_id="$(otool -l "$app/Contents/MacOS/OmniChest 3D Helper" | awk '$1 == "uuid" {print $2; exit}')"
if [ "$built_id" != "$app_id" ]; then
    echo "the program's ID is $built_id, not $app_id, so macOS would cut it off after this update" >&2
    exit 1
fi
minos="$(otool -l "$app/Contents/MacOS/OmniChest 3D Helper" | awk '/LC_BUILD_VERSION/ {b=1} b && $1 == "minos" {print $2; exit}')"
if [ "$minos" != "13.0" ]; then
    echo "the program is marked for macOS $minos, not 13.0" >&2
    exit 1
fi

# The app's icon, from the pictures Windows' and Linux' helpers use.
iconset="$HOME/$remote/AppIcon.iconset"
mkdir -p "$iconset"
cp winres/icon-16.png "$iconset/icon_16x16.png"
cp winres/icon-32.png "$iconset/icon_16x16@2x.png"
cp winres/icon-32.png "$iconset/icon_32x32.png"
cp winres/icon-64.png "$iconset/icon_32x32@2x.png"
cp winres/icon-128.png "$iconset/icon_128x128.png"
cp winres/icon-256.png "$iconset/icon_128x128@2x.png"
cp winres/icon-256.png "$iconset/icon_256x256.png"
iconutil -c icns -o "$app/Contents/Resources/AppIcon.icns" "$iconset"
cp ~/"$remote/THIRD-PARTY-NOTICES.txt" "$app/Contents/Resources/THIRD-PARTY-NOTICES.txt"

# The numbers alone, which is what macOS compares; the whole version is
# the helper's own (main.version).
numbers="${version%%+*}"
cat > "$app/Contents/Info.plist" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
	<key>CFBundleIdentifier</key>
	<string>org.omnichest3d.helper</string>
	<key>CFBundleName</key>
	<string>OmniChest 3D Helper</string>
	<key>CFBundleDisplayName</key>
	<string>OmniChest 3D Helper</string>
	<key>CFBundleExecutable</key>
	<string>OmniChest 3D Helper</string>
	<key>CFBundleIconFile</key>
	<string>AppIcon</string>
	<key>CFBundlePackageType</key>
	<string>APPL</string>
	<key>CFBundleInfoDictionaryVersion</key>
	<string>6.0</string>
	<key>CFBundleShortVersionString</key>
	<string>$numbers</string>
	<key>CFBundleVersion</key>
	<string>$numbers</string>
	<key>LSMinimumSystemVersion</key>
	<string>13.0</string>
	<key>LSUIElement</key>
	<true/>
	<key>NSLocalNetworkUsageDescription</key>
	<string>The helper talks to your OmniChest 3D server, which is on your network.</string>
</dict>
</plist>
PLIST
plutil -lint "$app/Contents/Info.plist"

# Signed the basic way: no developer, but the app sealed, which macOS
# needs to start it at all on Apple Silicon. No time stamp, which would
# make every build differ.
codesign --force --sign - --timestamp=none "$app"
codesign --verify --strict "$app"

# Zipped so two builds of one commit are the same bytes: the zip keeps
# each file's times, written and last read, which differed between two
# builds when nothing else did, so every file and folder is dated to the
# build time, and the zip's times written in UTC, which no change of the
# Mac's clock to summer time moves. Nothing but the files themselves
# goes in: no extended attributes, which macOS adds to files as it
# likes, no resource forks, no download mark.
TZ=UTC find "$app" -exec touch -h -a -m -t "$stamp" {} +
cd "$HOME/$remote/out"
TZ=UTC ditto -c -k --keepParent --norsrc --noextattr --noacl --noqtn \
    "OmniChest 3D Helper.app" "$HOME/$remote/OmniChest3D-Helper-Mac.zip"
REMOTE

echo "==> fetching the zip"
mkdir -p "$(dirname "$out")"
scp -q "$MAC:$remote/OmniChest3D-Helper-Mac.zip" "$out"
echo "built $out"
echo "  version $version, $(($(stat -c %s "$out") / 1024)) KB, sha256 $(sha256sum "$out" | cut -d' ' -f1)"
