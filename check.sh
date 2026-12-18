#!/usr/bin/env bash
# Runs every test suite at once and shows the output of what failed. Go skips
# packages whose files have not changed. GitHub runs this on a pull request too,
# one NAME to a step, except `docker`.
#
#   ./check.sh           everything; `docker` only if Docker is running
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
      python3 shared-ui/sync.py --check &&
        uv run ruff check kelso tests && uv run ruff format --check kelso tests
      ;;
    kelso) uv run pytest -q -n auto ;;
    ui) bundle_env $ui && cd $ui/ui && uv run pytest -q ;;
    gw) bundle_env $gateway && cd $gateway/gw && uv run pytest -q -n auto ;;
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
    docker) docker info >/dev/null && uv run pytest -q -m docker -n 3 ;;
  esac
}

if [ $# -eq 0 ]; then
  set -- lint kelso ui gw fe bouncer kproxy
  if docker info >/dev/null 2>&1; then
    set -- "$@" docker
  else
    echo "docker   skipped: Docker is not running here"
  fi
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
