#!/usr/bin/env bash
# Runs every unit test suite at once and shows the output of what failed. Go
# skips packages whose files have not changed. GitHub runs this on a pull
# request too, one NAME to a step, except `docker`.
#
#   ./check.sh           all unit suites (no Docker)
#   ./check.sh NAME...   only some: lint kelso ui gw fe bouncer kproxy docker
set -uo pipefail
cd "$(dirname "$0")"
gateway=apps/net.klso.kelso-gw.klso
ui=apps/net.klso.kelso-ui.klso

# As dev.sh does: an environment inside a bundle would stop it from loading.
bundle_env() {
  local checkout
  checkout=$(printf %s "$PWD/$1" | cksum | cut -d' ' -f1)
  export UV_PROJECT_ENVIRONMENT=${XDG_CACHE_HOME:-$HOME/.cache}/kelso-gw/venv-$checkout
}

run() {
  case $1 in
    lint)
      local py_paths=(kelso tests $gateway/gw $gateway/tests $ui/ui $ui/tests)
      python3 shared-ui/sync.py --check &&
        uv run --no-sync ruff check "${py_paths[@]}" &&
        uv run --no-sync ruff format --check "${py_paths[@]}"
      ;;
    kelso) uv run --no-sync pytest -q -n "$pytest_workers" ;;
    ui) bundle_env $ui && cd $ui/ui && uv run pytest -q ;;
    gw) bundle_env $gateway && cd $gateway/gw && uv run --no-sync pytest -q -n "$pytest_workers" ;;
    # TestBothHalves apart, and never cached: it runs gw/, which Go does not see.
    fe)
      bundle_env $gateway && cd $gateway/fe && go vet ./... &&
        go test -race -skip '^TestBothHalves$' ./... &&
        go test -race -count=1 -run '^TestBothHalves$' .
      ;;
    bouncer | kproxy)
      local module=$1
      if [[ $1 == bouncer ]]; then module=$gateway/fe/bouncer; fi
      cd "$module" && go vet ./... && go test -race ./...
      ;;
    # What needs real containers, kelso-gw with a Bouncer relay among it.
    docker) docker info >/dev/null && uv run --no-sync pytest -q -m docker -n 3 ;;
  esac
}

default_run=0
if [ $# -eq 0 ]; then
  default_run=1
  set -- lint kelso ui gw fe bouncer kproxy
fi
for name; do
  case $name in
    lint | kelso | ui | gw | fe | bouncer | kproxy | docker) ;;
    *)
      sed -n '6,7s/^# *//p' check.sh >&2
      exit 2
      ;;
  esac
done

pytest_workers=auto
case " $* " in *" kelso "*)
  case " $* " in *" gw "*)
    cpus=$(nproc 2>/dev/null || sysctl -n hw.ncpu 2>/dev/null || echo 4)
    pytest_workers=$((cpus > 3 ? cpus / 2 : 2))
    ;;
  esac
  ;;
esac
logs=$(mktemp -d)
trap 'rm -rf "$logs"' EXIT
# Else two checks that use one environment would set it up at the same time.
case " $* " in *" lint "* | *" kelso "* | *" docker "*) uv sync --quiet || exit 1 ;; esac
case " $* " in *" gw "* | *" fe "*)
  (bundle_env $gateway && cd $gateway/gw && uv sync --quiet) || exit 1
  ;;
esac
for name; do
  (
    start=$SECONDS
    (run "$name") >"$logs/$name" 2>&1 && result=ok || result=FAILED
    took=$((SECONDS - start))
    echo "$result ${took}s" >"$logs/$name.result"
    printf '%-8s %-6s %ss\n' "$name" "$result" "$took"
  ) &
done
wait
if [ "$default_run" -eq 1 ]; then
  printf '%-8s %s\n' docker "skipped (run ./check.sh docker for container tests)"
fi
failed=0
for name; do
  read -r result _ <"$logs/$name.result"
  [ "$result" = ok ] || failed=1
done
for name; do
  grep -q ^ok "$logs/$name.result" || { printf '\n== %s\n' "$name"; cat "$logs/$name"; }
done
exit $failed
