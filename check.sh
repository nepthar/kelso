#!/usr/bin/env bash
# Runs what GitHub checks on a pull request, all at once, and shows the output
# of what failed. Go skips packages whose files have not changed.
#
#   ./check.sh           everything
#   ./check.sh NAME...   only some: lint kelso ui gw fe bouncer kproxy
set -uo pipefail
cd "$(dirname "$0")"
gateway=apps/net.klso.kelso-gw.klso

run() {
  case $1 in
    lint)
      python3 shared-ui/sync.py --check &&
        uv run ruff check kelso tests && uv run ruff format --check kelso tests
      ;;
    kelso) uv run pytest -q -n auto ;;
    ui) cd apps/net.klso.kelso-ui.klso/ui && uv run pytest -q ;;
    gw) cd "$gateway/gw" && uv run pytest -q -n auto ;;
    # The second run is for changes in gw/, which Go does not see.
    fe)
      cd "$gateway/fe" && go vet ./... && go test -race ./... &&
        go test -race -count=1 -run TestBothHalves .
      ;;
    bouncer | kproxy) cd "$1" && go vet ./... && go test -race ./... ;;
  esac
}

[ $# -gt 0 ] || set -- lint kelso ui gw fe bouncer kproxy
for name; do
  case $name in
    lint | kelso | ui | gw | fe | bouncer | kproxy) ;;
    *)
      sed -n '5,6s/^# *//p' check.sh >&2
      exit 2
      ;;
  esac
done

logs=$(mktemp -d)
trap 'rm -rf "$logs"' EXIT
# Else each `uv run` in this folder would set it up at the same time.
uv sync --quiet || exit 1
for name; do
  (
    start=$SECONDS
    (run "$name") >"$logs/$name" 2>&1 && result=ok || result=FAILED
    echo "$result $((SECONDS - start))s" >"$logs/$name.result"
  ) &
done
wait
failed=0
for name; do
  read -r result took <"$logs/$name.result"
  printf '%-8s %-6s %s\n' "$name" "$result" "$took"
  [ "$result" = ok ] || failed=1
done
for name; do
  grep -q ^ok "$logs/$name.result" || { printf '\n== %s\n' "$name"; cat "$logs/$name"; }
done
exit $failed
