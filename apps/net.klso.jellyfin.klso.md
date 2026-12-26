# Jellyfin - Media server

> Jellyfin is the volunteer-built media solution that puts you in control of
> your media. Stream to any device from your own server, with no strings
> attached. ~ https://jellyfin.org

Jellyfin presents and streams your media library. Also consider auditing
where you place your "bulk" data - this kelso app uses a bulk volume to 
place metadata.

## Behind a gateway

A TV or phone app cannot answer a gateway's sign-in page, so `[sign_in.main]`
leaves open the paths these apps use to find the server and sign in: its
public info, the public user list and its pictures, branding, Quick Connect
and the password login. The password login and starting or using a Quick Connect code are login
paths: a gateway counts each request to them against the visitor's address,
and refuses an address that sends too many. `/QuickConnect/Connect` only reads a
code's state, and clients ask it again and again while they wait, so it is
open and not counted.

After it signs in, such an app sends Jellyfin's token with every call, in
`Authorization`, `X-Emby-Authorization`, `X-Emby-Token`,
`X-MediaBrowser-Token`, `?api_key=` or
`?ApiKey=`, which its web client uses on `/socket`. `check`
has a gateway ask Jellyfin's `/Users/Me` whether a token is real, and let its
requests through when it is.

Swiftfin fetches posters and backdrops with no token at all, so
`/items/*/images` is open too. Jellyfin serves an item's images to anyone who
knows its id, with or without a gateway.

Infuse and Swiftfin on iOS work this way. TODO: Roku and Android TV apps, and
a static API key, are not tried yet.

## manifest.toml
```toml klso_path="manifest.toml"
[app]
version      = "12.1"
display_name = "Jellyfin Media Server"
description  = "Stream your own movies, shows and music to any device"
network_mode = "open"

[adv_config]
subdomain = { default = "jelly" }
api_key   = { secret = true, default = "", desc = "An API key made in Jellyfin's dashboard, for a gateway's sign-in" }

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

# Jellyfin's image has no python and no JSON tool, so the sign-in command runs here.
[run.sign-in]
image   = "python:3.13-alpine"
cmd     = ["python", "-c", "import signal; signal.signal(signal.SIGTERM, lambda *_: exit()); signal.pause()"]
volumes = { sign_in = "/sign_in.py" }
env     = { JELLYFIN_API_KEY = "${api_key}" }

[commands.sign-in]
cmd      = "python /sign_in.py"
run_unit = "sign-in"
desc     = "Answers a gateway's sign-in request, JSON on stdin"

[sign_in.main]
kind    = "session"
command = "sign-in"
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

[sign_in.main.check]
path    = "/Users/Me"
headers = ["Authorization", "X-Emby-Authorization", "X-Emby-Token", "X-MediaBrowser-Token"]
query   = ["api_key", "ApiKey"]
```

## sign_in.py
```python klso_path="sign_in.py"
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

JELLYFIN = "http://main:8096"
KEY = os.environ.get("JELLYFIN_API_KEY", "")


def call(method, path, device=None, body=None):
  if device:
    auth = 'MediaBrowser Client="Jellyfin Web", Device="kelso-gw", '
    auth += f'DeviceId="{device}", Version="kelso"'
  else:
    auth = f'MediaBrowser Token="{KEY}"'
  data = json.dumps(body).encode() if body is not None else None
  request = urllib.request.Request(JELLYFIN + path, data, method=method)
  request.add_header("Authorization", auth)
  request.add_header("Content-Type", "application/json")
  try:
    with urllib.request.urlopen(request, timeout=10) as response:
      text = response.read()
  except urllib.error.HTTPError as e:
    sys.exit(f"Jellyfin answered {e.code} to {method} {path.split('?')[0]}")
  return json.loads(text) if text else None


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
  end(device)
  if not call("GET", "/QuickConnect/Enabled"):
    sys.exit("Quick Connect is off; turn it on in Jellyfin's dashboard, General")
  code = call("POST", "/QuickConnect/Initiate", device)
  query = urllib.parse.urlencode({"code": code["Code"], "userId": users[0]["Id"]})
  call("POST", "/QuickConnect/Authorize?" + query)
  signed = call(
    "POST", "/Users/AuthenticateWithQuickConnect", device, {"Secret": code["Secret"]}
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


asked = json.load(sys.stdin)
if not KEY:
  sys.exit("Set an API key: kelso config jellyfin api_key=-")
if asked["do"] == "start":
  print(json.dumps(start(asked)))
else:
  end(asked["app_session_id"])
  print("{}")
```

## Loading

The media share has to be mounted on the host first — kelso binds a directory,
it does not speak NFS. Mount your media through fstab, autofs, or
a systemd `.mount` unit, declare it in config.toml, then bind the app volume:

```toml
[host_volume.media]
path = "/mnt/my-media"
readonly = true
```

```
kelso config jellyfin volume.media=media
kelso start jellyfin
```

Until that bind exists, `kelso ps` reports jellyfin as needing config and
refuses to start it.

## Signing in through the gateway

Behind kelso-gw, a domain account's grant can sign its
owner in to Jellyfin as one of its users, with kind `session`: the
gateway runs `sign_in.py`, which starts a Quick Connect sign-in as a new
device with the app session ID, approves it for the user with an
API key, and gives the browser what Jellyfin's web client keeps after a
sign-in. Signing out of the gateway deletes that device, which ends its
session. No password is stored.

1. In Jellyfin's dashboard, check that Quick Connect is on (General), and make
   an API key (API Keys).
2. `kelso config jellyfin api_key=-` and paste it, then `kelso restart jellyfin`.
3. On **App sharing**, choose **Add person** beside Jellyfin, pick the
   person and expand **Link an account in jellyfin**. Enter the Jellyfin
   username. Jellyfin checks the name when the visitor signs in.

Only the web client is signed in this way; Jellyfin's apps on TVs and phones
still sign in on their own.

## Hardware transcoding

This bundle does not pass a GPU through. To use Intel or AMD hardware
transcoding (VA-API / QSV), add `devices` to the `[run.main.compose]` table the
manifest already has. TOML allows a table only once, so add the key to it rather
than writing a second `[run.main.compose]`:

```toml
[run.main.compose]
user    = "1000:1000"
devices = ["/dev/dri/renderD128:/dev/dri/renderD128", "/dev/dri/card0:/dev/dri/card0"]
```

`devices` is not on kelso's allowlist, so loading the edited bundle warns about
it and asks before continuing. That is expected: a device is host hardware the
container can reach. The user it runs as must be able to open the device, which
on most distros means being in the `render` group; check with
`ls -l /dev/dri`. Then enable hardware acceleration in Jellyfin's own
dashboard.
