#!/bin/sh
set -e
# Run as an ordinary user instead of root, in the groups that own the graphics devices.
if [ "$(id -u)" = 0 ]; then
  groups=$(stat -c %g /dev/dri/renderD* 2>/dev/null | sort -u | paste -sd, -)
  mkdir -p "$WORK_DIR"
  chown "$PUID:$PGID" "$WORK_DIR"
  exec setpriv --reuid="$PUID" --regid="$PGID" --groups="${groups:-$PGID}" python3 /app/server.py
fi
exec python3 /app/server.py
