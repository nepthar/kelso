"""Serves the controller over plain http against a real kelso-fe fed made-up traffic, for a look.

  ./dev.sh preview 9799

It builds kelso-fe, starts it with `-dev` on a throwaway certificate and a
control socket only, and injects steady household traffic plus attack waves
that come and go: credential stuffing on /wp-login.php from one /24, a path
scanner from scattered addresses, and a scraper from a datacenter range. The
admin password is "preview-password". 127.0.0.1, the admin's own address, is
in the household traffic. kelso-fe stops when this does.
"""

import asyncio
import os
import random
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

port = int(sys.argv[1])
bundle = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(bundle / "ctl"))

import db  # noqa: E402
import httpx2  # noqa: E402
from server import Config, Controller, serve  # noqa: E402

# A Unix socket's path must be under 104 bytes on macOS.
scratch = Path(tempfile.mkdtemp(prefix="kfe-", dir="/tmp"))
sock = str(scratch / "c.sock")
cache = (
  Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / "kelso-fe/preview"
)
cache.mkdir(parents=True, exist_ok=True)
binary = cache / "kelso-fe"

SAFARI = (
  "Mozilla/5.0 (iPhone; CPU iPhone OS 18_1 like Mac OS X) AppleWebKit/605.1.15 "
  "(KHTML, like Gecko) Version/18.1 Mobile/15E148 Safari/604.1"
)
FIREFOX = (
  "Mozilla/5.0 (Macintosh; Intel Mac OS X 14.5; rv:132.0) Gecko/20100101 Firefox/132.0"
)
CHROME = (
  "Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 (KHTML, like Gecko) "
  "Chrome/131.0.0.0 Mobile Safari/537.36"
)
EDGE = (
  "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
  "Chrome/131.0.0.0 Safari/537.36 Edg/131.0.0.0"
)
HOUSEHOLD = [
  ("127.0.0.1", FIREFOX),
  ("192.168.1.40", SAFARI),
  ("192.168.1.41", EDGE),
  ("192.168.1.77", CHROME),
  ("172.58.12.9", SAFARI),
  ("100.64.20.3", CHROME),
]
PAGES = {
  "photos.example.com": ["/", "/api/assets", "/api/server/ping", "/photos/2b81"],
  "mealie.example.com": ["/", "/recipes", "/api/users/self", "/g/home/r/lasagne"],
  "jellyfin.example.com": ["/web/index.html", "/Users/Me/Items", "/Videos/88/stream"],
  "notes.example.com": ["/", "/drafts/kelso", "/static/app.css"],
}
SCANNED = [
  "/.env",
  "/.git/config",
  "/phpmyadmin/",
  "/wp-admin/setup-config.php",
  "/.aws/credentials",
  "/server-status",
  "/config.json",
  "/vendor/phpunit/eval-stdin.php",
]


def household():
  ip, agent = random.choice(HOUSEHOLD)
  host = random.choice(list(PAGES))
  return {
    "ip": ip,
    "host": host,
    "method": "GET",
    "path": random.choice(PAGES[host]),
    "headers": {
      "User-Agent": agent,
      "Accept-Language": "en-GB,en;q=0.9",
      "Referer": f"https://{host}/",
    },
    "status": random.choice([200, 200, 200, 304]),
    "duration_ms": random.uniform(2, 80),
  }


def stuffing():
  return {
    "ip": f"203.0.113.{random.randint(10, 60)}",
    "host": "photos.example.com",
    "method": "POST",
    "path": "/wp-login.php",
    "headers": {"User-Agent": "python-requests/2.31.0"},
    "status": 200,
    "duration_ms": random.uniform(20, 60),
  }


def scanner():
  ip = f"{random.choice([45, 85, 91, 185, 193])}.{random.randint(1, 254)}.{random.randint(1, 254)}.{random.randint(1, 254)}"
  return {
    "ip": ip,
    "host": random.choice(list(PAGES)),
    "method": "GET",
    "path": random.choice(SCANNED),
    "headers": {
      "User-Agent": random.choice(
        ["Mozilla/5.0 zgrab/0.x", "curl/8.4.0", "Go-http-client/1.1"]
      )
    },
    "status": 404,
    "duration_ms": random.uniform(0.5, 3),
  }


def scraper():
  return {
    "ip": f"198.51.100.{random.randint(200, 215)}",
    "host": "mealie.example.com",
    "method": "GET",
    "path": f"/g/home/r/recipe-{random.randint(1, 4000)}",
    "query": "print=1",
    "headers": {
      "User-Agent": "Mozilla/5.0 (compatible; DataForSeoBot/1.0; +https://dataforseo.com)",
      "Accept-Language": "en-US",
    },
    "status": 200,
    "duration_ms": random.uniform(30, 200),
  }


# (generator, requests a second, and when in each 120-second cycle it runs)
WAVES = [(stuffing, 10, 10, 45), (scanner, 5, 50, 70), (scraper, 7, 75, 105)]


def traffic(stop: threading.Event):
  """A quarter-second's worth of made-up requests, four times a second."""
  client = httpx2.Client(
    transport=httpx2.HTTPTransport(uds=sock), base_url="http://kelso-fe"
  )
  started = time.monotonic()
  while not stop.wait(0.25):
    t = (time.monotonic() - started) % 120
    batch = [household() for _ in range(random.choice([0, 0, 1, 1, 2]))]
    for make, rate, start, end in WAVES:
      if start <= t < end:
        batch += [make() for _ in range(random.randint(0, rate // 2))]
    if batch:
      random.shuffle(batch)
      try:
        answer = client.post("/v1/dev_inject", json={"requests": batch})
        if answer.status_code != 200:
          print(f"dev_inject: {answer.status_code} {answer.text}", file=sys.stderr)
      except httpx2.TransportError as e:
        print(f"dev_inject: {e}", file=sys.stderr)


def start_fe() -> subprocess.Popen:
  subprocess.run(["go", "build", "-o", str(binary), "."], cwd=bundle / "fe", check=True)
  key, cert = scratch / "key.pem", scratch / "cert.pem"
  subprocess.run(
    [
      "openssl",
      "req",
      "-x509",
      "-newkey",
      "ec",
      "-pkeyopt",
      "ec_paramgen_curve:prime256v1",
      "-nodes",
      "-days",
      "1",
      "-subj",
      "/CN=kelso-fe preview",
      "-keyout",
      key,
      "-out",
      cert,
    ],
    check=True,
    capture_output=True,
  )
  proc = subprocess.Popen(
    [binary, "gateway", "-dev", "-control", sock, "-cert", cert, "-key", key]
  )
  for _ in range(100):
    if os.path.exists(sock) or proc.poll() is not None:
      break
    time.sleep(0.1)
  if not os.path.exists(sock):
    proc.terminate()
    sys.exit(f"kelso-fe did not open its control socket at {sock}")
  return proc


proc = start_fe()
stop = threading.Event()
try:
  db.migrate(scratch / "controller.db")
  ctl = Controller(
    Config(
      data_dir=scratch,
      socket_path=sock,
      admin_password="preview-password",
      instance_id="f00d",
      dev_mode=True,
    )
  )
  threading.Thread(target=traffic, args=(stop,), daemon=True).start()
  print(f"http://localhost:{port}  password: preview-password  kelso-fe pid {proc.pid}")
  try:
    asyncio.run(serve(ctl, "127.0.0.1", port))
  except KeyboardInterrupt:
    pass
finally:
  stop.set()
  proc.terminate()
  proc.wait(5)
