#!/bin/sh
# Starts Traefik with a wildcard certificate by DNS-01, which needs the DNS
# provider's token under the name that provider reads.
set -eu

refuse() {
  echo "kelso-gw cannot start: $1" >&2
  echo "Set it with \`kelso config kelso-gw --edit\`." >&2
  exit 1
}

GW_DOMAIN=$(printf '%s' "${GW_DOMAIN:-}" | tr '[:upper:]' '[:lower:]' | tr -d '[:space:]')
[ -n "$GW_DOMAIN" ] || refuse "domain is not set"
[ -n "${GW_ACME_EMAIL:-}" ] || refuse "acme_email is not set"
[ -n "${GW_DNS_API_TOKEN:-}" ] || refuse "dns_api_token is not set"
case "${GW_DNS_PROVIDER:-}" in
  cloudflare) export CF_DNS_API_TOKEN="$GW_DNS_API_TOKEN" ;;
  "") refuse "dns_provider is not set" ;;
  *) refuse "dns_provider \"$GW_DNS_PROVIDER\" is not one kelso-gw knows; it knows: cloudflare" ;;
esac
unset GW_DNS_API_TOKEN

sans="*.$GW_DOMAIN"
for sub in $(printf '%s' "${GW_EXTRA_WILDCARDS:-}" | tr '[:upper:],' '[:lower:] '); do
  sans="$sans,*.$sub.$GW_DOMAIN"
done

set -- \
  --entrypoints.web.address=:80 \
  --entrypoints.websecure.address=:443 \
  --entrypoints.admin.address=:8443 \
  --ping=true \
  --providers.file.directory=/traefik \
  --providers.file.watch=true \
  --log.level=INFO \
  --global.aliasheadersstrategy=delete \
  --global.checknewversion=false \
  --global.sendanonymoususage=false \
  "--certificatesresolvers.dns.acme.email=$GW_ACME_EMAIL" \
  --certificatesresolvers.dns.acme.storage=/acme/acme.json \
  "--certificatesresolvers.dns.acme.dnschallenge.provider=$GW_DNS_PROVIDER" \
  --entrypoints.websecure.http.tls.certresolver=dns \
  "--entrypoints.websecure.http.tls.domains[0].main=$GW_DOMAIN" \
  "--entrypoints.websecure.http.tls.domains[0].sans=$sans"

if [ -n "${GW_ACME_CA:-}" ]; then
  set -- "$@" "--certificatesresolvers.dns.acme.caserver=$GW_ACME_CA"
fi

exec traefik "$@"
