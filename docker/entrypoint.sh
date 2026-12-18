#!/bin/sh
# Run as PUID:PGID (Unraid default 99:100 = nobody:users).
set -e
PUID="${PUID:-99}"
PGID="${PGID:-100}"

if ! getent group "$PGID" >/dev/null; then groupadd -g "$PGID" qgf; fi
if ! getent passwd "$PUID" >/dev/null; then
  useradd -u "$PUID" -g "$PGID" -d /config -s /usr/sbin/nologin -M qgf
fi

mkdir -p "$CONFIG_DIR" "$CACHE_DIR" "$TMP_DIR"
chown "$PUID:$PGID" "$CONFIG_DIR" "$CACHE_DIR" "$TMP_DIR"

exec gosu "$PUID:$PGID" "$@"
