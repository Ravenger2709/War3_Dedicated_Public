#!/bin/sh
set -eu
umask 077
[ "$(id -u)" -ne 0 ] || { echo 'non-root runtime required' >&2; exit 64; }
# GHost extracts common.j/blizzard.j beside its map configuration. Keep the
# operator configuration read-only and place generated scripts in writable state.
mkdir -p /data/state/mapcfg
for existing in /data/state/mapcfg/*.cfg; do
    [ -L "$existing" ] || continue
    [ -e "$existing" ] || rm -f "$existing"
done
for config in /data/config/maps/*.cfg; do
    [ -f "$config" ] || continue
    ln -sfn "$config" "/data/state/mapcfg/${config##*/}"
done
exec "$@"
