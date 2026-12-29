#!/bin/sh
# Run beside a matching Linux build of ./bouncer.
set -eu
cd "$(dirname "$0")"
test -x ./bouncer || { echo 'Run go build -o bouncer . first.' >&2; exit 1; }
sudo -n true 2>/dev/null || sudo -v
credential=/etc/credstore.encrypted/bouncer-key
case "${1-}" in
  --keep-key)
    sudo test -s "$credential" || { echo 'Run ./install.sh to set the relay key.' >&2; exit 1; }
    ;;
  "")
    key=$(systemd-ask-password --timeout=0 'Paste the relay key from gateway Settings:')
    case "$key" in
      *[!0-9a-f]*) key='' ;;
    esac
    if [ "${#key}" != 64 ]; then
      echo 'Expected the 64 hex digits shown in gateway Settings.' >&2
      exit 1
    fi
    sudo mkdir -p /etc/credstore.encrypted
    printf '%s' "$key" | sudo systemd-creds encrypt --with-key=host - "$credential"
    unset key
    ;;
  *) echo 'Usage: ./install.sh [--keep-key]' >&2; exit 1 ;;
esac
sudo install -m 0755 ./bouncer /usr/local/bin/bouncer
sudo install -m 0644 bouncer.service /etc/systemd/system/bouncer.service
sudo systemctl daemon-reload
sudo systemctl enable bouncer.service
sudo systemctl restart bouncer.service
sudo systemctl --no-pager status bouncer.service
