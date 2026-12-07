#!/bin/bash
# PROTOTYPE. Jellyfin's sign-in commands for the kelso gateway, as the bundle
# would ship them (an `app` volume, mounted read-only in `main`).
#
#   sign-in.sh list            -> list_accounts
#   sign-in.sh start <account> -> start_session
#   sign-in.sh end             -> end_session, the session JSON on stdin
#
# Jellyfin has no trusted header and no way to mint a token for a user
# without their password, except Quick Connect: a new "device" asks for a
# code, an administrator approves it for a named user, and the device trades
# its secret for that user's token. An API key counts as an administrator, so
# the gateway needs only the key, never a user's password.
#
# The image has curl and bash, but no jq or python, so JSON is read with grep.
set -euo pipefail

J=http://127.0.0.1:8096
# The bundle's `gateway_key` config secret. Its default, "unset-{hex:8}", is
# a harmless placeholder: Jellyfin mints API keys itself, after its first-run
# wizard, so the operator makes one in the dashboard and sets it later.
KEY="${JELLYFIN_GATEWAY_KEY:-unset}"
case "$KEY" in unset*)
  echo "gateway_key is not set: make an API key in Jellyfin's dashboard, then kelso config jellyfin gateway_key=<key>" >&2
  exit 1 ;;
esac

admin() { curl -fsS -H "Authorization: MediaBrowser Token=\"$KEY\"" "$@"; }
# The first "key": "value" in stdin, spaces after the colon allowed.
field() { grep -o "\"$1\": *\"[^\"]*\"" | head -1 | sed 's/.*: *"//; s/"$//'; }

case "${1:-}" in
list)
  # Every user is an app account; Jellyfin's user name is the account name.
  admin "$J/Users" | grep -o '"Name":"[^"]*","ServerId"' | cut -d'"' -f4 |
    sed 's/.*/{"account":"&"}/' | paste -sd, - | sed 's/^/[/; s/$/]/'
  ;;

start)
  account="$2"
  uid=$(admin "$J/Users" | grep -o "\"Name\":\"$account\",\"ServerId\":\"[^\"]*\",\"Id\":\"[^\"]*\"" | field Id || true)
  [ -n "$uid" ] || { echo "Jellyfin has no user named $account" >&2; exit 1; }

  # One device per app session: Jellyfin keeps one token per device id, and
  # the dashboard lists each visitor's browser as its own device.
  device="kelso-$(head -c 12 /dev/urandom | od -An -tx1 | tr -d ' \n')"
  auth="Authorization: MediaBrowser Client=\"Jellyfin Web\", Device=\"kelso gateway\", DeviceId=\"$device\", Version=\"12.1.0\""

  init=$(curl -fsS -X POST "$J/QuickConnect/Initiate" -H "$auth")
  code=$(echo "$init" | field Code)
  secret=$(echo "$init" | field Secret)
  admin -X POST "$J/QuickConnect/Authorize?code=$code&userId=$uid" >/dev/null
  out=$(curl -fsS -X POST "$J/Users/AuthenticateWithQuickConnect" -H "$auth" \
    -H 'Content-Type: application/json' -d "{\"Secret\":\"$secret\"}")

  token=$(echo "$out" | field AccessToken)
  server=$(echo "$out" | field ServerId)
  # No headers or cookies: the web client sends its token itself, from
  # browser storage. `handoff` is for handoff.html, which builds Jellyfin's
  # own keys from it (only the page knows the address the visitor uses).
  printf '{"headers":{},"cookies":[],"handoff":{"device_id":"%s","token":"%s","user_id":"%s","server_id":"%s"}}\n' \
    "$device" "$token" "$uid" "$server"
  ;;

end)
  # stdin is exactly what `start` printed. Deleting the device ends its
  # token: a real sign-out, not a forgotten one.
  device=$(field device_id || true)
  [ -n "$device" ] || { echo "no device_id in the session" >&2; exit 1; }
  admin -X DELETE "$J/Devices?id=$device"
  ;;

*)
  echo "usage: $0 list | start <account> | end" >&2; exit 2 ;;
esac
