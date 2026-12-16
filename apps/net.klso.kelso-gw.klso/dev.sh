#!/bin/sh
# Commands for working on kelso-gw from its bundle folder.
#
#   ./dev.sh test [PYTEST_ARGS...]    run gw's tests, then fe's
#   ./dev.sh preview visitor [PORT]   serve the sign-in pages with made-up data
#   ./dev.sh preview admin [PORT]     serve the admin page with made-up data
#   ./dev.sh start                    load and start this folder as a dev app
#
# gw/ and fe/ are the app's `app` volumes: deploy copies them to the host and
# the app mounts them read-only. Anything a tool writes there travels with them,
# so the virtualenv lives outside the bundle.
set -eu

bundle=$(cd "$(dirname "$0")" && pwd)
export UV_PROJECT_ENVIRONMENT="${XDG_CACHE_HOME:-$HOME/.cache}/kelso-gw/venv"
cd "$bundle/gw"

case "${1:-}" in
  test)
    shift
    uv run pytest "$@"
    cd "$bundle/fe"
    exec go test ./...
    ;;
  preview)
    which=${2:?visitor or admin}
    if [ "$which" = visitor ]; then default=9795; else default=9797; fi
    exec uv run python ../tests/preview.py "$which" "${3:-$default}"
    ;;
  start)
    exec kelso start --dev "$bundle"
    ;;
  *)
    sed -n '2,7p' "$bundle/dev.sh" | sed 's/^# \{0,1\}//'
    exit 2
    ;;
esac
