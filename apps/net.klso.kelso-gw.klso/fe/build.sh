#!/bin/sh
# Compiles the frontend into /out, unless /out/frontend.hash says it was
# compiled from this source, for this machine, with this Go.
set -eu
cd /src
hash=$({
  uname -m
  go version
  find . -type f -exec sha256sum {} + | LC_ALL=C sort -k2
} | sha256sum | cut -d' ' -f1)
if [ -f /out/frontend ] && [ "$(cat /out/frontend.hash 2>/dev/null)" = "$hash" ]; then
  echo "The frontend is up to date."
  exit 0
fi
echo "Compiling the frontend. On a Raspberry Pi this can take a few minutes."
# Low parallelism leaves memory for the other apps on a small host.
CGO_ENABLED=0 GOTOOLCHAIN=local GOMAXPROCS=2 \
  go build -p 1 -trimpath -ldflags="-s -w" -o /out/frontend.new .
chmod 0755 /out/frontend.new
mv -f /out/frontend.new /out/frontend
echo "$hash" >/out/frontend.hash
echo "Compiled the frontend."
