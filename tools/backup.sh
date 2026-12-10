#!/usr/bin/env bash
# Nightly second copy of the black box onto a USB stick labelled CAMPBACKUP.
# Safe to run any time; does nothing if the stick is not plugged in.
set -euo pipefail
SRC=/var/lib/camphub
DEV=/dev/disk/by-label/CAMPBACKUP
MNT=/mnt/campbackup

[ -e "$DEV" ] || { echo "no CAMPBACKUP stick; skipping"; exit 0; }
mkdir -p "$MNT"
mountpoint -q "$MNT" || mount "$DEV" "$MNT"
trap 'sync; umount "$MNT" 2>/dev/null || true' EXIT

mkdir -p "$MNT/camphub"
# Consistent copy of the live database (safe while services write to it).
# Run sqlite as camphub so it never leaves root-owned -wal/-shm files behind.
runuser -u camphub -- sqlite3 "$SRC/camphub.db" ".backup '$SRC/.backup.db'"
cp -f "$SRC/.backup.db" "$MNT/camphub/camphub.db.tmp"
mv -f "$MNT/camphub/camphub.db.tmp" "$MNT/camphub/camphub.db"
rm -f "$SRC/.backup.db"
# Audio: add new files, never delete on the stick (it keeps what the Pi prunes).
rsync -rt --ignore-existing "$SRC/audio/" "$MNT/camphub/audio/"
echo "backup done: $(date -u +%FT%TZ)"
