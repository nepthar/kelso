#!/bin/sh
# Compiles the frontend into /out/bin, unless /out/bin/frontend.hash says it
# was compiled from this source, for this machine, with this Go.
set -eu
cd /src
hash=$({
  uname -m
  go version
  find . -type f -exec sha256sum {} + | LC_ALL=C sort -k2
} | sha256sum | cut -d' ' -f1)
# Fails, as it must, if 65534 made bin first: with no capabilities, root cannot
# change a folder it does not own.
mkdir -p /out/bin
chmod 0755 /out/bin
if [ -x /out/bin/frontend ] && [ "$(cat /out/bin/frontend.hash 2>/dev/null)" = "$hash" ]; then
  echo "The frontend is up to date."
  exit 0
fi
echo "Compiling the frontend. On a Raspberry Pi this can take a few minutes."
# Go writes about 150 MB of scratch files while compiling; kept off /tmp, which
# would hold them in memory.
rm -rf /cache/tmp
mkdir /cache/tmp
# Low parallelism leaves memory for the other apps on a small host.
GOTMPDIR=/cache/tmp CGO_ENABLED=0 GOTOOLCHAIN=local GOMAXPROCS=2 \
  go build -p 1 -trimpath -ldflags="-s -w" -o /out/bin/frontend.new .
chmod 0755 /out/bin/frontend.new
mv -f /out/bin/frontend.new /out/bin/frontend
echo "$hash" >/out/bin/frontend.hash
echo "Compiled the frontend."
