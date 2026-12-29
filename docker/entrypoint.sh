#!/bin/sh
# Starts the tool in the image, under tini, which forwards Docker's stop to
# it and reaps what its workers leave.
#
# - The tool runs as PUID and PGID, Unraid's nobody:users, 99 and 100, unless
#   the template says otherwise. Started as another user (`docker run
#   --user`), it runs as that one.
# - The tool's own folders are made its user's: the app data and the
#   database's folder wholly, the first time or after PUID or PGID changes,
#   and the scratch and backup folders themselves when it cannot write
#   them. A library, the download folder, a print folder and the external
#   backups are never touched: they are the user's.
# - A backup folder is used only when the template maps it: empty, the copies
#   go beside the database and no external copy is made. The same for the
#   database's own folder.
# - A folder the template should map and does not is said once, in the
#   server's log: what the tool writes there is gone at the next update.
# - A command typed in the container's console comes through here as well
#   (omnichest3d.sh), and is told nothing of the folders.
set -eu

PUID="${PUID:-99}"
PGID="${PGID:-100}"
number() {
    case "$1" in '' | *[!0-9]*) return 1 ;; esac
}
if ! number "$PUID" || ! number "$PGID"; then
    echo "PUID and PGID are numbers, such as 99 and 100; they are '$PUID' and '$PGID'." >&2
    exit 2
fi

mapped() {
    mountpoint -q "$1" 2>/dev/null
}

if [ -z "${OMNICHEST_DATABASE_PATH:-}" ] && mapped /database; then
    export OMNICHEST_DATABASE_PATH=/database
fi
if [ -z "${OMNICHEST_BACKUP_PATH:-}" ] && mapped /backups; then
    export OMNICHEST_BACKUP_PATH=/backups
fi
if [ -z "${OMNICHEST_EXTERNAL_BACKUP_PATH:-}" ] && mapped /external-backups; then
    export OMNICHEST_EXTERNAL_BACKUP_PATH=/external-backups
fi

for folder in /config /downloads /scratch; do
    if [ "${2:-}" = serve ] && ! mapped "$folder"; then
        echo "$folder is not mapped in the container's settings: what the tool writes there is gone at the next update." >&2
    fi
done

if [ "$(id -u)" != 0 ]; then
    exec "$@"
fi

for folder in "$OMNICHEST_CONFIG_PATH" ${OMNICHEST_DATABASE_PATH:+"$OMNICHEST_DATABASE_PATH"}; do
    mkdir -p "$folder"
    if [ "$(stat -c %u:%g "$folder")" != "$PUID:$PGID" ]; then
        echo "giving $folder to $PUID:$PGID, the user the tool runs as" >&2
        chown -R "$PUID:$PGID" "$folder"
    fi
done
for folder in "$OMNICHEST_STL_TMP_PATH" ${OMNICHEST_BACKUP_PATH:+"$OMNICHEST_BACKUP_PATH"}; do
    mkdir -p "$folder"
    if ! setpriv --reuid="$PUID" --regid="$PGID" --clear-groups test -w "$folder"; then
        echo "giving $folder to $PUID:$PGID, the user the tool runs as" >&2
        chown "$PUID:$PGID" "$folder"
    fi
done

exec setpriv --reuid="$PUID" --regid="$PGID" --clear-groups "$@"
