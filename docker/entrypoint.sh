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

USER_NAME="$(getent passwd "$PUID" | cut -d: -f1)"

# GPU access: join whatever group owns the render nodes (its gid differs between hosts).
for dev in /dev/dri/renderD*; do
  [ -e "$dev" ] || continue
  gid="$(stat -c %g "$dev")"
  [ "$gid" = "0" ] && continue
  grp="$(getent group "$gid" | cut -d: -f1)"
  if [ -z "$grp" ]; then grp="render$gid"; groupadd -g "$gid" "$grp"; fi
  usermod -aG "$grp" "$USER_NAME"
done

# gosu with a user name (not uid:gid) also applies supplementary groups.
exec gosu "$USER_NAME" "$@"
