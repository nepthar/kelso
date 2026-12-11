#!/bin/sh
# Commands for working on kelso-fe from its bundle folder.
#
#   ./dev.sh test [GO_TEST_ARGS...]   run the Go test suite with -race
#   ./dev.sh test-ctl [PYTEST_ARGS...] run the controller's tests
#   ./dev.sh preview [PORT]           the controller against a real kelso-fe and made-up traffic
#   ./dev.sh build                    build the kelso-fe binary into /tmp/kelso-fe
#   ./dev.sh start                    load and start this folder as a dev app
#
# ctl/ is the controller's `app` volume: deploy copies it to the host and the
# app mounts it. Anything a tool writes there travels with it, so the
# virtualenv lives outside the bundle.
set -eu

bundle=$(cd "$(dirname "$0")" && pwd)
export UV_PROJECT_ENVIRONMENT="${XDG_CACHE_HOME:-$HOME/.cache}/kelso-fe/venv"

case "${1:-}" in
  test)
    shift
    cd "$bundle/fe"
    exec go test -race "$@" ./...
    ;;
  test-ctl)
    shift
    cd "$bundle/ctl"
    exec uv run pytest "$@"
    ;;
  preview)
    cd "$bundle/ctl"
    exec uv run python ../tests/preview.py "${2:-9799}"
    ;;
  build)
    cd "$bundle/fe"
    exec go build -trimpath -ldflags="-s -w" -o /tmp/kelso-fe .
    ;;
  start)
    exec kelso start --dev "$bundle"
    ;;
  *)
    sed -n '2,8p' "$bundle/dev.sh" | sed 's/^# \{0,1\}//'
    exit 2
    ;;
esac
