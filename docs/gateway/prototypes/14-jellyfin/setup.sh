#!/bin/bash
# PROTOTYPE ONLY. Jellyfin's first-run wizard through its API, two users
# (admin, family), and an API key for the gateway written to .env as JF_KEY.
# What the operator would do once in Jellyfin's dashboard, then
# `kelso config jellyfin gateway_key=<key>`.
set -euo pipefail
cd "$(dirname "$0")"
docker compose up -d
J=http://127.0.0.1:18096
until curl -sf $J/System/Info/Public >/dev/null; do sleep 1; done

if curl -s $J/System/Info/Public | grep -q '"StartupWizardCompleted":false'; then
  j() { curl -fsS -X POST "$J$1" -H 'Content-Type: application/json' -d "$2"; }
  j /Startup/Configuration '{"UICulture":"en-US","MetadataCountryCode":"US","PreferredMetadataLanguage":"en"}'
  curl -fsS $J/Startup/User >/dev/null
  j /Startup/User '{"Name":"admin","Password":"proto-admin-pw"}'
  j /Startup/RemoteAccess '{"EnableRemoteAccess":true}'
  curl -fsS -X POST $J/Startup/Complete
fi

dev='Authorization: MediaBrowser Client="setup", Device="setup", DeviceId="setup", Version="1"'
tok=$(curl -fsS -X POST $J/Users/AuthenticateByName -H "$dev" -H 'Content-Type: application/json' \
  -d '{"Username":"admin","Pw":"proto-admin-pw"}' | grep -o '"AccessToken":"[^"]*"' | cut -d'"' -f4)
a="Authorization: MediaBrowser Token=\"$tok\""
curl -fsS $J/Users -H "$a" | grep -q '"Name":"family"' ||
  curl -fsS -X POST $J/Users/New -H "$a" -H 'Content-Type: application/json' -d '{"Name":"family","Password":"unused-family-pw"}' >/dev/null
curl -fsS "$J/Auth/Keys" -H "$a" | grep -q '"AppName":"kelso-gateway"' ||
  curl -fsS -X POST "$J/Auth/Keys?app=kelso-gateway" -H "$a"
key=$(curl -fsS "$J/Auth/Keys" -H "$a" | grep -o '"AccessToken":"[^"]*","DeviceId":"[^"]*","AppName":"kelso-gateway"' | cut -d'"' -f4)
echo "JF_KEY=$key" > .env
docker compose up -d
echo "ready: http://jellyfin.localhost:8080"
