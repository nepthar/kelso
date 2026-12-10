#!/bin/sh
# /venv is a temp volume. uv sync recreates it if the image Python no longer matches.
set -eu

uv sync --frozen --no-dev --project /app
# Traefik makes a new certificate at every start unless it is given one, and a
# browser's exception is for one certificate.
if [ ! -s /traefik/admin.crt ] || [ ! -s /traefik/admin.key ]; then
  openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -nodes \
    -days 3650 -subj "/CN=Kelso Gateway admin" \
    -keyout /traefik/admin.key -out /traefik/admin.crt 2>/dev/null
fi
/venv/bin/python /app/db.py
exec /venv/bin/python /app/server.py
