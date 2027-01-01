# Jellyfin - Media server

> Jellyfin is the volunteer-built media solution that puts you in control of
> your media. Stream to any device from your own server, with no strings
> attached. ~ https://jellyfin.org

Metadata (artwork and subtitles) goes in the `bulk` volume; check where `bulk`
lives on your host.

## Behind a gateway

TV and phone apps cannot answer a gateway's sign-in page, so `[sign_in.main]`
leaves open their discovery, branding, public user, and Quick Connect polling
paths (`/QuickConnect/Connect` is polled continuously, so it is open rather
than rate-limited). Password login and Quick Connect initiation are
`login_paths`, which the gateway rate-limits per address.

Once signed in, clients send their Jellyfin token in a header or query
parameter (`?ApiKey=` is used on `/socket`). `[sign_in.main.check]` has the
gateway verify that token against `/Users/Me` before passing requests through.
`/items/*/images` stays open because Swiftfin fetches artwork without a token
(Jellyfin already serves item images by ID without auth).

Tested with Infuse and Swiftfin on iOS. TODO: Roku, Android TV, and static API
keys.

## manifest.toml
```toml klso_path="manifest.toml"
[app]
version      = "12.1"
display_name = "Jellyfin Media Server"
description  = "Stream your own movies, shows and music to any device"
network_mode = "open"

[config]
admin_user = { default = "admin", desc = "Initial Jellyfin administrator username" }
admin_pass = { secret = true, desc = "Initial Jellyfin administrator password (first start only)" }

[adv_config]
subdomain         = { default = "jelly" }
api_key           = { secret = true, default = "{hex:32}", desc = "Jellyfin API key for gateway sign-in" }
ui_culture        = { default = "en-US", desc = "Initial Jellyfin UI locale (first start only)" }
metadata_country  = { default = "US", desc = "Initial metadata country code (first start only)" }
metadata_language = { default = "en", desc = "Initial preferred metadata language (first start only)" }

[volumes]
config     = { kind = "data", desc = "Server config, users, playback state" }
metadata   = { kind = "bulk", desc = "Artwork and subtitles" }
cache      = { kind = "temp", desc = "Transcode and image cache; safe to lose" }
trickplay  = { kind = "temp", desc = "Trickplay images so you can seek through the timeline" }
media      = { kind = "host",  desc = "The library itself; bind to the media share", readonly = true }
sign_in    = { kind = "app", src = "sign_in.py" }

[run.main]
image   = "jellyfin/jellyfin:12.1"
volumes = { config = "/config", metadata = "/metadata", cache = "/cache", media = "/media", trickplay = "/config/data/trickplay" }

[run.main.routes]
# Pinned rather than kelso-allocated: TVs and phones already point at :8096,
# and jellyfin's own autodiscovery advertises that port.
main = { port = "8096:8096" }

[run.main.compose]
# Run as the owner of the media share rather than root.
user = "1000:1000"

[run.main.env]
# Autodiscovery hands clients this address instead of the container's own.
# kelso fills it in from the `main` route once the app is loaded.
JELLYFIN_PublishedServerUrl = "${routes.main}"

# Jellyfin's image has no python and no JSON tool, so setup and sign-in run here.
[run.sign-in]
image       = "python:3.13-alpine"
cmd         = ["python", "/sign_in.py", "--serve"]
volumes     = { sign_in = "/sign_in.py", config = "/config" }
healthcheck = "test -f /tmp/ready"

[run.sign-in.env]
JELLYFIN_PublishedServerUrl = "${routes.main}"
JELLYFIN_API_KEY           = "${api_key}"
JELLYFIN_ADMIN_USER        = "${admin_user}"
JELLYFIN_ADMIN_PASS        = "${admin_pass}"
JELLYFIN_UI_CULTURE        = "${ui_culture}"
JELLYFIN_METADATA_COUNTRY  = "${metadata_country}"
JELLYFIN_METADATA_LANGUAGE = "${metadata_language}"

[run.sign-in.compose]
# Match main's UID so SQLite WAL/SHM files in /config/data stay writable by Jellyfin.
user = "1000:1000"

[commands.sign-in]
cmd      = "python /sign_in.py"
run_unit = "sign-in"
desc     = "Answers a gateway's sign-in request, JSON on stdin"

[commands.accounts]
cmd      = "python /sign_in.py --list"
run_unit = "sign-in"
desc     = "List Jellyfin user accounts"

[sign_in.main]
kind = "session"
open_paths = [
  "/system/info/public",
  "/users/public",
  "/quickconnect/connect",
  "/quickconnect/enabled",
  "/branding/configuration",
  "/branding/splashscreen",
  "/userimage",
  "/items/*/images",
]
login_paths = [
  "/users/authenticatebyname",
  "/users/authenticatewithquickconnect",
  "/quickconnect/initiate",
]

[sign_in.main.commands]
session  = "sign-in"
accounts = "accounts"

[sign_in.main.check]
path    = "/Users/Me"
headers = ["Authorization", "X-Emby-Authorization", "X-Emby-Token", "X-MediaBrowser-Token"]
query   = ["api_key", "ApiKey"]
```

## sign_in.py

Runs inside the `sign-in` sidecar (Jellyfin's image has no Python or JSON
tool). On startup (`--serve`), it waits for Jellyfin, registers Kelso's generated
`api_key` in Jellyfin's database, and completes the first-time wizard if needed.
On demand, it handles gateway browser sign-in/sign-out (JSON on stdin) and
lists enabled Jellyfin users (`--list`).

```python klso_path="sign_in.py"
from datetime import datetime, timezone
import http.client
import json
import os
from pathlib import Path
import signal
import sqlite3
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

JELLYFIN = "http://main:8096"
DB_PATH = Path("/config/data/jellyfin.db")
READY_PATH = Path("/tmp/ready")
API_KEY_NAME = "kelso-sign-in"
KEY = os.environ.get("JELLYFIN_API_KEY", "")
ADMIN_USER = os.environ.get("JELLYFIN_ADMIN_USER", "")
ADMIN_PASS = os.environ.get("JELLYFIN_ADMIN_PASS", "")
UI_CULTURE = os.environ.get("JELLYFIN_UI_CULTURE", "en-US")
METADATA_COUNTRY = os.environ.get("JELLYFIN_METADATA_COUNTRY", "US")
METADATA_LANGUAGE = os.environ.get("JELLYFIN_METADATA_LANGUAGE", "en")


def call(method, path, *, device=None, body=None, auth=True):
  data = json.dumps(body).encode() if body is not None else None
  request = urllib.request.Request(JELLYFIN + path, data, method=method)
  if device:
    header = 'MediaBrowser Client="Jellyfin Web", Device="kelso-gw", '
    header += f'DeviceId="{device}", Version="kelso"'
    request.add_header("Authorization", header)
  elif auth:
    request.add_header("Authorization", f'MediaBrowser Token="{KEY}"')
  if body is not None:
    request.add_header("Content-Type", "application/json")
  try:
    with urllib.request.urlopen(request, timeout=10) as response:
      text = response.read()
  except urllib.error.HTTPError as e:
    sys.exit(f"Jellyfin answered {e.code} to {method} {path.split('?')[0]}")
  except urllib.error.URLError as e:
    sys.exit(f"Could not reach Jellyfin: {e.reason}")
  return json.loads(text) if text else None


def list_accounts():
  return [u["Name"] for u in call("GET", "/Users?isDisabled=false")]


def end(device):
  devices = call("GET", "/Devices")["Items"]
  # Jellyfin Web can rename the device after the gateway creates it.
  if any(d["Id"] == device for d in devices):
    call("DELETE", "/Devices?" + urllib.parse.urlencode({"id": device}))


def start(asked):
  device, name = asked["app_session_id"], asked["app_account"]
  users = [u for u in call("GET", "/Users") if u["Name"].lower() == name.lower()]
  if not users:
    return {"refused": f"Jellyfin has no user named {name}"}
  if users[0]["Policy"]["IsDisabled"]:
    return {"refused": f"{name} is disabled in Jellyfin"}
  end(device)
  if not call("GET", "/QuickConnect/Enabled"):
    sys.exit("Quick Connect is off; turn it on in Jellyfin's dashboard, General")
  code = call("POST", "/QuickConnect/Initiate", device=device)
  query = urllib.parse.urlencode({"code": code["Code"], "userId": users[0]["Id"]})
  call("POST", "/QuickConnect/Authorize?" + query)
  signed = call(
    "POST",
    "/Users/AuthenticateWithQuickConnect",
    device=device,
    body={"Secret": code["Secret"]},
  )
  server = {
    "Id": signed["ServerId"],
    "ManualAddress": asked["origin"],
    "manualAddressOnly": True,
    "LastConnectionMode": 2,
    "DateLastAccessed": int(time.time() * 1000),
    "UserId": signed["User"]["Id"],
    "AccessToken": signed["AccessToken"],
  }
  credentials = json.dumps({"Servers": [server]})
  storage = {"jellyfin_credentials": credentials, "_deviceId2": device}
  return {"local_storage": storage, "session": True, "session_token": signed["AccessToken"]}


def wait_for_jellyfin():
  # Both /System/Ping and /System/Info/Public can answer before the API is ready.
  while True:
    try:
      with urllib.request.urlopen(JELLYFIN + "/Branding/Configuration", timeout=5) as response:
        if response.status == 200:
          return
    except (urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError):
      pass
    time.sleep(1)


def ensure_setup():
  info = call("GET", "/System/Info/Public", auth=False)
  if info.get("StartupWizardCompleted"):
    return
  if not ADMIN_USER.strip() or not ADMIN_PASS.strip():
    sys.exit("Set admin_user and a non-empty admin_pass before starting Jellyfin")
  call(
    "POST",
    "/Startup/Configuration",
    body={
      "UICulture": UI_CULTURE,
      "MetadataCountryCode": METADATA_COUNTRY,
      "PreferredMetadataLanguage": METADATA_LANGUAGE,
    },
    auth=False,
  )
  # GET /Startup/User triggers UserManager.InitializeAsync so POST /Startup/User finds the first user.
  call("GET", "/Startup/User", auth=False)
  call("POST", "/Startup/User", body={"Name": ADMIN_USER, "Password": ADMIN_PASS}, auth=False)
  url = os.environ["JELLYFIN_PublishedServerUrl"]
  route = urllib.parse.urlsplit(url)
  network = call("GET", "/System/Configuration/Network")
  network["EnableRemoteAccess"] = True
  network["EnablePublishedServerUriByRequest"] = False
  network["PublishedServerUriBySubnet"] = [f"all={url}"]
  if route.scheme == "https":
    network["PublicHttpsPort"] = route.port or 443
  else:
    network["PublicHttpPort"] = route.port or 80
  call("POST", "/System/Configuration/Network", body=network)
  call("POST", "/Startup/Complete", auth=False)
  print(f"Completed Jellyfin first-time setup for {ADMIN_USER}", file=sys.stderr, flush=True)


def ensure_api_key():
  if not KEY:
    sys.exit("JELLYFIN_API_KEY is unset")
  conn = sqlite3.connect(DB_PATH, timeout=30)
  try:
    with conn:
      exists = conn.execute("SELECT 1 FROM ApiKeys WHERE AccessToken = ?", (KEY,)).fetchone()
      if not exists:
        conn.execute("DELETE FROM ApiKeys WHERE Name = ?", (API_KEY_NAME,))
        now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S.0000000")
        conn.execute(
          "INSERT INTO ApiKeys (DateCreated, DateLastActivity, Name, AccessToken) VALUES (?, ?, ?, ?)",
          (now, "0001-01-01 00:00:00", API_KEY_NAME, KEY),
        )
  finally:
    conn.close()
  call("GET", "/Users")


def serve():
  READY_PATH.unlink(missing_ok=True)
  for sig in (signal.SIGTERM, signal.SIGINT):
    signal.signal(sig, lambda *_: sys.exit(0))
  wait_for_jellyfin()
  ensure_api_key()
  ensure_setup()
  READY_PATH.write_text("ok\n")
  signal.pause()


def main():
  args = sys.argv[1:]
  if args == ["--serve"]:
    serve()
    return
  if not KEY:
    sys.exit("JELLYFIN_API_KEY is unset")
  if args == ["--list"]:
    for name in list_accounts():
      print(name)
    return
  if args:
    sys.exit(f"Unknown arguments: {' '.join(args)}")
  asked = json.load(sys.stdin)
  do = asked.get("do")
  if do == "start":
    print(json.dumps(start(asked)))
  elif do == "end":
    end(asked["app_session_id"])
    print("{}")
  else:
    sys.exit(f"Unknown request: {do}")


if __name__ == "__main__":
  main()
```

## Loading

Kelso binds a host directory rather than mounting NFS itself. Mount your media
share on the host, declare it in `config.toml`, then bind it and set the
initial admin password:

```toml
[host_volume.media]
path = "/mnt/my-media"
readonly = true
```

```
kelso config jellyfin volume.media=media
kelso config jellyfin admin_pass=-
kelso start jellyfin
```

On first start, the `sign-in` sidecar runs Jellyfin's setup wizard with
`admin_user` and `admin_pass` (and the locale defaults in `[adv_config]`) and
registers Kelso's generated `api_key`.

The wizard enables remote access and sets the same published server URI for
internal and external clients to the full `main` route URL. It sets the matching
public port and leaves Jellyfin listening on HTTP port 8096. The gateway handles
TLS. For an existing server or after a route change, update the saved URI and
public port under **Dashboard → Networking**. The sidecar leaves completed
setups alone. Jellyfin's environment override tracks the route on reload.

## Signing in through the gateway

Behind `kelso-gw`, a domain account's grant signs its browser in via Quick
Connect using the auto-generated API key—no user passwords are used, and
signing out deletes the device to revoke its session.

In **Apps**, open Jellyfin, choose **Give access**, pick the person, and link
a Jellyfin username (`kelso cmd jellyfin accounts` lists enabled users). Only
the web client uses gateway sign-in; TV and phone apps sign in directly.

## Hardware transcoding

This bundle does not pass a GPU through. For Intel or AMD hardware transcoding
(VA-API / QSV), add `devices` to the existing `[run.main.compose]` table:

```toml
[run.main.compose]
user    = "1000:1000"
devices = ["/dev/dri/renderD128:/dev/dri/renderD128", "/dev/dri/card0:/dev/dri/card0"]
```

Loading the edited bundle will prompt because `devices` exposes host hardware.
Ensure UID `1000` can open `/dev/dri` (usually membership in the `render`
group), then enable hardware acceleration in Jellyfin's dashboard.
