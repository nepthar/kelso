#!/bin/sh
# Builds kelso-fe into /cache (temp volume) and runs the gateway data plane.
set -eu

refuse() {
  echo "kelso-fe cannot start: $1" >&2
  echo "Set it with \`kelso config kelso-fe --edit\`." >&2
  exit 1
}

FE_DOMAIN=$(printf '%s' "${FE_DOMAIN:-}" | tr '[:upper:]' '[:lower:]' | tr -d '[:space:]')
[ -n "$FE_DOMAIN" ] || refuse "domain is not set"
[ -n "${FE_ACME_EMAIL:-}" ] || refuse "acme_email is not set"
[ -n "${CF_DNS_API_TOKEN:-}" ] || refuse "dns_api_token is not set"
case "${FE_DNS_PROVIDER:-}" in
  cloudflare) ;;
  "") refuse "dns_provider is not set" ;;
  *) refuse "dns_provider \"$FE_DNS_PROVIDER\" is not one kelso-fe knows; it knows: cloudflare" ;;
esac

export GOCACHE=/cache/gocache
export GOMODCACHE=/cache/gomodcache
mkdir -p "$GOCACHE" "$GOMODCACHE"

cd /fe
CGO_ENABLED=0 go build -trimpath -ldflags="-s -w" -o /cache/kelso-fe .

set -- \
  gateway \
  -listen :443 \
  -control /run/kelso-fe/control.sock \
  -domain "$FE_DOMAIN" \
  -acme-email "$FE_ACME_EMAIL" \
  -acme-dir /acme

if [ -n "${FE_ACME_CA:-}" ]; then
  set -- "$@" -acme-ca "$FE_ACME_CA"
fi
if [ -n "${FE_RELAY_ADDR:-}" ]; then
  set -- "$@" -relay "$FE_RELAY_ADDR"
fi
if [ -n "${FE_RELAY_PIN:-}" ]; then
  set -- "$@" -relay-pin "$FE_RELAY_PIN"
fi

exec /cache/kelso-fe "$@"
