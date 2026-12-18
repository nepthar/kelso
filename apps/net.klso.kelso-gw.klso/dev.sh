#!/bin/sh
# Commands for working on kelso-gw from its bundle folder.
#
#   ./dev.sh test [PYTEST_ARGS...]    run gw's tests, then bouncer and fe tests
#   ./dev.sh preview visitor [PORT]   serve the sign-in pages with made-up data
#   ./dev.sh preview admin [PORT]     serve the admin page with made-up data
#   ./dev.sh start                    load and start this folder as a dev app
#   ./dev.sh rig                      run the gateway and a relay here, to visit with curl
#
# gw/ and fe/ are the app's `app` volumes: deploy copies them to the host and
# the app mounts them read-only. Anything a tool writes there travels with them,
# so the virtualenv lives outside the bundle.
set -eu

bundle=$(cd "$(dirname "$0")" && pwd)
# One for each checkout, so two of them can run at once.
checkout=$(printf %s "$bundle" | cksum | cut -d' ' -f1)
export UV_PROJECT_ENVIRONMENT="${XDG_CACHE_HOME:-$HOME/.cache}/kelso-gw/venv-$checkout"
cd "$bundle/gw"

case "${1:-}" in
  test)
    shift
    uv run pytest "$@"
    cd "$bundle/fe"
    (cd bouncer && go test ./...)
    go test -skip '^TestBothHalves$' ./...
    # Apart, and never cached: it runs gw/, which Go does not see.
    exec go test -count=1 -run '^TestBothHalves$' .
    ;;
  preview)
    which=${2:?visitor or admin}
    if [ "$which" = visitor ]; then default=9795; else default=9797; fi
    exec uv run python ../tests/preview.py "$which" "${3:-$default}"
    ;;
  rig)
    cd "$bundle/fe"
    rig=$(mktemp -d)
    trap 'rm -rf "$rig"' EXIT
    go test -c -o "$rig/rig" .
    # It removes the folder when it stops.
    KELSO_GW_RIG="$rig" exec "$rig/rig" -test.v -test.run '^TestRig$'
    ;;
  start)
    exec kelso start --dev "$bundle"
    ;;
  *)
    sed -n '2,8p' "$bundle/dev.sh" | sed 's/^# \{0,1\}//'
    exit 2
    ;;
esac
