#!/bin/sh
# Run as PUID:PGID (like linuxserver.io images) so files on the RAID get the same owner
# as qBittorrent's. The state db lives in /config.
set -e
PUID="${PUID:-1000}"
PGID="${PGID:-1000}"
umask "${UMASK:-022}"
# Optional: publish the patched qBit WebUI ("Overall Progress" column) into a volume that
# qBittorrent also mounts; point qBit's "Use alternative WebUI" at it.
if [ -d /webui ]; then
    if rm -rf /webui/private /webui/public 2>/dev/null && cp -R /opt/tiered-qbit/webui/. /webui/ 2>/dev/null; then
        chmod -R a+rX /webui 2>/dev/null || true
        echo "tiered-qbit: WebUI with Overall Progress column copied to /webui"
    else
        echo "tiered-qbit: cannot write the WebUI to /webui; skipped" >&2
    fi
fi
if [ "$(id -u)" = "0" ]; then
    chown "$PUID:$PGID" /config 2>/dev/null || true
    [ -f "$TIERED_STATE_DB_PATH" ] && chown "$PUID:$PGID" "$TIERED_STATE_DB_PATH"* 2>/dev/null || true
    touch "${TIERED_HEARTBEAT_PATH:-/tmp/tiered-qbit.heartbeat}" 2>/dev/null || true
    chown "$PUID:$PGID" "${TIERED_HEARTBEAT_PATH:-/tmp/tiered-qbit.heartbeat}" 2>/dev/null || true
    chmod 0644 "${TIERED_HEARTBEAT_PATH:-/tmp/tiered-qbit.heartbeat}" 2>/dev/null || true
    exec setpriv --reuid="$PUID" --regid="$PGID" --clear-groups "$@"
fi
exec "$@"
