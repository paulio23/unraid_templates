#!/bin/sh
set -e
# Run as the owner of the media files instead of root (99:100 is nobody:users on Unraid).
if [ "$(id -u)" = 0 ]; then
  exec setpriv --reuid="$PUID" --regid="$PGID" --clear-groups python3 /app/server.py
fi
exec python3 /app/server.py
