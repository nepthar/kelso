#!/bin/sh
# /venv is a temp volume. uv sync recreates it if the image Python no longer matches.
set -eu

uv sync --frozen --no-dev --project /app
/venv/bin/python /app/tls.py /data/tls
/venv/bin/python /app/db.py
exec /venv/bin/python /app/server.py
