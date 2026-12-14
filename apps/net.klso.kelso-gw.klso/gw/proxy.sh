#!/bin/sh
set -eu

refuse() {
  echo "kelso-gw cannot start: $1" >&2
  echo "${2:-Set it with \`kelso config kelso-gw --edit\`.}" >&2
  exit 1
}

GW_DOMAIN=$(printf '%s' "${GW_DOMAIN:-}" | tr '[:upper:]' '[:lower:]' | tr -d '[:space:]')
[ -n "$GW_DOMAIN" ] || refuse "domain is not set"
[ -n "${GW_ACME_EMAIL:-}" ] || refuse "acme_email is not set"
[ -n "${GW_DNS_API_TOKEN:-}" ] || refuse "dns_api_token is not set"
for path in /acme/* /log/* /traefik/admin.key; do
  if [ -e "$path" ] && [ ! -w "$path" ]; then
    refuse "$path belongs to another user." "See \"Running without root\" in kelso-gw's README."
  fi
done
case "${GW_DNS_PROVIDER:-}" in
  cloudflare) export CF_DNS_API_TOKEN="$GW_DNS_API_TOKEN" ;;
  "") refuse "dns_provider is not set" ;;
  *) refuse "dns_provider \"$GW_DNS_PROVIDER\" is not one kelso-gw knows; it knows: cloudflare" ;;
esac
unset GW_DNS_API_TOKEN

set -- \
  --entrypoints.web.address=:8000 \
  --entrypoints.websecure.address=:4443 \
  --entrypoints.websecure.http.middlewares=gw-public@file \
  --entrypoints.admin.address=:8443 \
  --ping=true \
  --providers.file.directory=/traefik \
  --providers.file.watch=true \
  --log.level=INFO \
  --accesslog=true \
  --accesslog.format=json \
  --accesslog.filepath=/log/access.log \
  --accesslog.fields.defaultmode=drop \
  --accesslog.fields.names.StartUTC=keep \
  --accesslog.fields.names.ClientHost=keep \
  --accesslog.fields.names.RequestHost=keep \
  --accesslog.fields.names.RequestMethod=keep \
  --accesslog.fields.names.RequestPath=keep \
  --accesslog.fields.names.DownstreamStatus=keep \
  --accesslog.fields.names.Duration=keep \
  --accesslog.fields.names.entryPointName=keep \
  --global.aliasheadersstrategy=delete \
  --global.checknewversion=false \
  --global.sendanonymoususage=false \
  "--certificatesresolvers.dns.acme.email=$GW_ACME_EMAIL" \
  --certificatesresolvers.dns.acme.storage=/acme/acme.json \
  "--certificatesresolvers.dns.acme.dnschallenge.provider=$GW_DNS_PROVIDER" \
  --entrypoints.websecure.http.tls.certresolver=dns \
  "--entrypoints.websecure.http.tls.domains[0].main=$GW_DOMAIN" \
  "--entrypoints.websecure.http.tls.domains[0].sans=*.$GW_DOMAIN"

if [ -n "${GW_ACME_CA:-}" ]; then
  set -- "$@" "--certificatesresolvers.dns.acme.caserver=$GW_ACME_CA"
fi

exec traefik "$@"
