#!/bin/sh
# Usage: ./capacity.sh [slots [memory limit in MiB]]
set -eu
cd "$(dirname "$0")"
slots=${1:-256}
limit=${2:-128}
tmp=$(mktemp -d)
trap 'if [ -n "${id:-}" ]; then docker rm -f "$id" >/dev/null; fi; rm -rf "$tmp"' EXIT
export GOOS=linux CGO_ENABLED=0
go build -o "$tmp/relay" .
go test -c -o "$tmp/load" ./relay
id=$(docker run -d --network none --memory="${limit}m" --memory-swap="${limit}m" \
  -v "$tmp:/test:ro" -e BOUNCER_KEY=loopback-test-only-0123456789abcdef \
  alpine:3 /test/relay -slots "$slots")
docker run --rm --network "container:$id" -v "$tmp:/test:ro" \
  -e BOUNCER_TEST_SLOTS="$slots" alpine:3 /test/load -test.run '^TestCapacity$' -test.v -test.timeout=2m
docker exec "$id" cat /sys/fs/cgroup/memory.peak | awk '{print "Peak:", $1/1048576, "MiB"}'
