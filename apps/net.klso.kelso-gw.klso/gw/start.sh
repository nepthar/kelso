#!/bin/sh
# /venv is a temp volume; uv sync recreates it if the image's Python changed.
set -eu

uv sync --frozen --no-dev --project /app
/venv/bin/python /app/db.py
exec /venv/bin/python /app/server.py
