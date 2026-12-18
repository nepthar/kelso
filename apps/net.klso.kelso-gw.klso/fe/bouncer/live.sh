#!/bin/sh
# ./live.sh [SSH_HOST PUBLIC_IPV4:UDP_PORT [DURATION]]
set -eu
cd "$(dirname "$0")"
tmp=$(mktemp -d)
remote=
cleanup() {
  rm -rf "$tmp"
  if [ -n "$remote" ]; then ssh "$host" "rm -f '$remote/run'; rmdir '$remote'"; fi
}
trap cleanup EXIT
duration=${3:-30m}
if [ "$#" -eq 0 ]; then
  GOOS=linux CGO_ENABLED=0 go test -tags live -c -o "$tmp/run" ./relay
  docker run --rm --network none -v "$tmp:/test:ro" -e BOUNCER_TARGET=127.0.0.1:43011 \
    -e BOUNCER_DURATION=10s alpine:3 /test/run -test.run '^TestLiveHome$' -test.v -test.timeout=5m
  exit
fi
host=$1
case "$host" in -*|"") echo "Invalid SSH host" >&2; exit 1 ;; esac
target=${2:?supply the VPS public IPv4 address and spare UDP port}
case $(ssh "$host" uname -m) in
  x86_64) arch=amd64 ;;
  aarch64) arch=arm64 ;;
  *) echo "Expected a Linux amd64 or arm64 VPS" >&2; exit 1 ;;
esac
GOOS=linux GOARCH=$arch CGO_ENABLED=0 go test -tags live -c -o "$tmp/run" ./relay
dir=$(ssh "$host" 'mktemp -d /tmp/bouncer.XXXXXXXX')
suffix=${dir#/tmp/bouncer.}
case "$suffix" in *[!a-zA-Z0-9]*|"") exit 1 ;; esac
test "$dir" = "/tmp/bouncer.$suffix"
remote=$dir
scp -q "$tmp/run" "$host:$remote/run"
BOUNCER_SSH=$host BOUNCER_WORKER="$remote/run" BOUNCER_TARGET=$target BOUNCER_DURATION=$duration \
  go test -tags live -count=1 -v -timeout=0 -run '^TestLiveHome$' ./relay
