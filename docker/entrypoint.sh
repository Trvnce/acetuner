#!/bin/sh
# Si arranca como root, deja /data a nombre de PUID:PGID y baja a ese usuario
# (en el NAS no hay forma cómoda de hacer el chown a mano).
set -e
if [ "$(id -u)" = "0" ]; then
  mkdir -p "$ACETUNER_DATA"
  chown -R "$PUID:$PGID" "$ACETUNER_DATA"
  exec su-exec "$PUID:$PGID" "$@"
fi
exec "$@"
