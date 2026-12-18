#!/bin/sh
# Run the real app image locally against a media folder (read-only), for development.
# Host ffmpeg builds (e.g. Fedora's ffmpeg-free) often lack HEVC; the image's ffmpeg does not.
#
#   MEDIA_DIR=/path/to/plex/media CONFIG_DIR=./config scripts/dev-container.sh
#
# MEDIA_DIR is mounted at /media; PATH_MAP defaults to Plex's /data -> /media.
# Paths containing ':' or ',' (e.g. GVFS SMB mounts) are passed through a symlink.
set -eu
: "${MEDIA_DIR:?set MEDIA_DIR to the folder Plex sees as /data}"
CONFIG_DIR="${CONFIG_DIR:-$PWD/config}"
CACHE_DIR="${CACHE_DIR:-$CONFIG_DIR/cache}"
PORT="${PORT:-18082}"
IMAGE="${IMAGE:-quotegifr-plex:dev}"
ENGINE="$(command -v podman || command -v docker)"
mkdir -p "$CONFIG_DIR" "$CACHE_DIR"

LINK="$CONFIG_DIR/.media-link"
ln -sfn "$MEDIA_DIR" "$LINK"

GPU=""
[ -d /dev/dri ] && GPU="--device /dev/dri"

"$ENGINE" rm -f qgf-dev >/dev/null 2>&1 || true
# shellcheck disable=SC2086
exec "$ENGINE" run --rm --name qgf-dev --network host --security-opt label=disable $GPU \
  -e PUID=0 -e PGID=0 -e DEV_AUTH_BYPASS="${DEV_AUTH_BYPASS:-false}" -e PATH_MAP="${PATH_MAP:-/data:/media}" \
  -e PUBLIC_URL="${PUBLIC_URL:-http://127.0.0.1:$PORT}" \
  -e HWACCEL="${HWACCEL:-auto}" -e VAAPI_DEVICE="${VAAPI_DEVICE:-/dev/dri/renderD128}" \
  ${LIBVA_DRIVER_NAME:+-e LIBVA_DRIVER_NAME=$LIBVA_DRIVER_NAME} \
  -e SYNC_INTERVAL_MIN="${SYNC_INTERVAL_MIN:-30}" --env-file "${ENV_FILE:-.env}" \
  -v "$CONFIG_DIR:/config" -v "$CACHE_DIR:/cache" -v "$LINK:/media:ro" \
  --mount type=tmpfs,destination=/tmp/quotegifr,tmpfs-size=536870912 \
  "$IMAGE" uvicorn --factory quotegifr.main:app --host 127.0.0.1 --port "$PORT"
