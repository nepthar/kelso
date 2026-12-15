#!/bin/sh
# Records ../traefik_baseline.json against the pinned Traefik on a disposable
# Docker host: ./run.sh <ssh-host>. Uses ~/traefik-baseline and ports 18000,
# 14430 and 18443 there, and removes both when done. Takes about 5 minutes.
set -eu
host=$1
here=$(cd "$(dirname "$0")" && pwd)
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT

mkdir "$work/up" "$work/up/traefik" "$work/up/srv" "$work/up/rec" "$work/up/log"
chmod 777 "$work/up/rec" "$work/up/log"
cp "$here/compose.yml" "$here/probe.py" "$work/up/"
cp "$here/servers.py" "$work/up/srv/"
(cd "$here/../../../gw" && uv run --frozen python "$here/gen.py" .) >"$work/up/traefik/dynamic.yml"
cert() {
  openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -nodes -days 2 \
    -subj "/CN=$1" -keyout "$2.key" -out "$2.crt" 2>/dev/null
  chmod 644 "$2.key"
}
cert "Kelso Gateway admin" "$work/up/traefik/admin"
cert echo "$work/up/srv/upstream"

ssh "$host" 'test ! -e traefik-baseline' || {
  echo "~/traefik-baseline already exists on $host: remove it (cd ~/traefik-baseline && docker compose down; rm -rf ~/traefik-baseline) and rerun." >&2
  exit 1
}
scp -rq "$work/up" "$host:traefik-baseline"
trap 'ssh "$host" "cd traefik-baseline && docker compose down; cd && rm -rf traefik-baseline"; rm -rf "$work"' EXIT
ssh "$host" 'cd traefik-baseline && docker compose up -d --quiet-pull && sleep 3'
ssh "$host" 'export PATH=$HOME/.local/bin:$PATH; cd traefik-baseline && TIMEOUTS=1 python3 probe.py' >"$work/raw.json"
python3 "$here/normalise.py" "$work/raw.json" >"$here/../traefik_baseline.json"
