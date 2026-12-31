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
stopped() {
  sudo journalctl --no-pager -u bouncer.service -n 20 >&2
  echo 'The relay did not stay up. The log above says why. Fix that, then run ./install.sh --keep-key.' >&2
  exit 1
}
sudo systemctl restart bouncer.service || stopped
sleep 2
systemctl is-active --quiet bouncer.service || stopped
run=$(systemctl show -p InvocationID --value bouncer.service)
echo 'The relay started. Waiting up to 45 seconds for the gateway to connect.'
waited=0
while [ "$waited" -lt 45 ]; do
  systemctl is-active --quiet bouncer.service || stopped
  if sudo journalctl -o cat "_SYSTEMD_INVOCATION_ID=$run" | grep -q 'home connected$'; then
    echo 'The gateway connected with this key. The relay is set up.'
    exit 0
  fi
  sleep 1
  waited=$((waited + 1))
done
cat <<'END'
The relay is running, but no gateway has connected with this key yet.
In the gateway, save this machine's address under Settings, Relay. Check that
UDP 43010 is allowed in here. Settings shows "relay connected" once the
gateway is through, and `sudo journalctl -u bouncer -f` here shows
"home connected".
END
