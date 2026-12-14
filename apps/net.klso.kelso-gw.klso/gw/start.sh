#!/bin/sh
# /venv is a temp volume; uv sync recreates it if the image's Python changed.
set -eu

refuse() {
  echo "kelso-gw cannot start: $1" >&2
  exit 1
}

for path in /data/* /traefik/* /venv/*; do
  if [ -e "$path" ] && [ ! -w "$path" ]; then
    refuse "$path belongs to another user. See \"Running without root\" in kelso-gw's README."
  fi
done
socket=${KELSO_GATEWAY_SOCKET:-}
if [ -S "$socket" ] && [ ! -w "$socket" ]; then
  refuse "it runs in group $(id -g) and kelso's sockets are in group $(stat -c %g "$socket"). Set that group in user under [run.main.compose] in its manifest."
fi

uv sync --frozen --no-dev --project /app
# Else Traefik makes a new certificate every start, and a browser's exception
# is for one certificate.
if [ ! -s /traefik/admin.crt ] || [ ! -s /traefik/admin.key ]; then
  openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -nodes \
    -days 3650 -subj "/CN=Kelso Gateway admin" \
    -keyout /traefik/admin.key -out /traefik/admin.crt 2>/dev/null
fi
/venv/bin/python /app/db.py
exec /venv/bin/python /app/server.py
