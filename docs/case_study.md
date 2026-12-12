# Kelso App Case Study - Unifi Network Application

Building `net.klso.unifi-network-application.klso` (about half an hour) from
Linuxserver.io's documentation and sample docker compose file: translating
compose into a manifest, with two containers, volumes, generated secrets,
ports and a route.

The Unifi Network Application manages Ubiquiti wifi access points;
Linuxserver.io packages it as a container you can run on your own hardware,
such as a Raspberry Pi. The finished app is
[apps/net.klso.unifi-network-application.klso](../apps/net.klso.unifi-network-application.klso).

## Step 1. Make the bare kelso app

Bundles you write yourself go in the `local` repo, and the folder name is the
app id: `~/kelso/repos/local/unifi-network-application.klso/manifest.toml`.

```toml
[app]
version = "0.1.0"
description = "The unifi network application"
network_mode = "open"

[adv_config]
# https://unifi.<my domain>
subdomain = { default = "unifi" }
```

`subdomain` is an option every app has; declaring it only changes its default,
and `[adv_config]` keeps it out of the way of someone filling in the config.

## Step 2. General overview

From the [upstream instructions](https://github.com/linuxserver/docker-unifi-network-application) (summer 2026):

- **Image:** `lscr.io/linuxserver/unifi-network-application:latest`, for amd64
  and arm.
- **MongoDB:** the app needs one, of a supported version (3.6 to 7.0 from app
  8.1, plus 8.0 from app 9.0). Upstream says to pin the database version, since
  mongodb does not upgrade across major versions, and that MongoDB above 4.4
  on x86_64 needs a CPU with AVX. They suggest the official mongodb image.

So: two run units, a volume for each, and both images pinned (the app's
current release and the latest mongodb 8). Run units reach each other by name,
so the app finds its database at the hostname `unifi-db`.

## Step 3. Mongodb requirements

### Mongodb init script

Upstream gives an `init-mongo.sh` for the official mongodb image, to be used
as is and mounted read-only at `/docker-entrypoint-initdb.d/init-mongo.sh`. It
logs in as root and creates the app's user. It ships in the bundle as
[`init-mongo.sh`](../apps/net.klso.unifi-network-application.klso/init-mongo.sh),
mounted with an `app` volume: files that come with the bundle. `src` names the
file or folder inside the bundle (default: the volume's name), and `app`
volumes are always read-only, so there is no `:ro`.

### Database environment

Upstream's compose snippet for the database:

```yaml
  unifi-db:
    image: docker.io/mongo:<version tag>
    container_name: unifi-db
    environment:
      - MONGO_INITDB_ROOT_USERNAME=root
      - MONGO_INITDB_ROOT_PASSWORD=
      - MONGO_USER=unifi
      - MONGO_PASS=
      - MONGO_DBNAME=unifi
      - MONGO_AUTHSOURCE=admin
    volumes:
      - /path/to/data:/data/db
      - /path/to/init-mongo.sh:/docker-entrypoint-initdb.d/init-mongo.sh:ro
    restart: unless-stopped
```

The database volume mounts at `/data/db`. Two passwords are needed: for
`root`, which the mongo image creates on first start (the `INITDB` variables
also turn on auth) and `init-mongo.sh` logs in as; and for the `unifi` user
the script creates. Nobody types either, so both are secrets with
`default = "auto"`: kelso generates each on first load, stores it encrypted,
and passes it to every container that references it.

## Step 4. The full compose file

Upstream's compose file for the app:

```yaml
---
services:
  unifi-network-application:
    image: lscr.io/linuxserver/unifi-network-application:latest
    container_name: unifi-network-application
    environment:
      - PUID=1000
      - PGID=1000
      - TZ=Etc/UTC
      - MONGO_USER=unifi
      - MONGO_PASS=
      - MONGO_HOST=unifi-db
      - MONGO_PORT=27017
      - MONGO_DBNAME=unifi
      - MONGO_AUTHSOURCE=admin
      - MEM_LIMIT=1024 #optional
      - MEM_STARTUP=1024 #optional
      - MONGO_TLS= #optional
    volumes:
      - /path/to/unifi-network-application/data:/config
    ports:
      - 8443:8443
      - 3478:3478/udp
      - 10001:10001/udp
      - 8080:8080
      - 1900:1900/udp #optional
      - 8843:8843 #optional
      - 8880:8880 #optional
      - 6789:6789 #optional
      - 5514:5514/udp #optional
    restart: unless-stopped
```

Upstream's port descriptions name the `routes` and `ports`; skip the ones you
don't need. Three choices:

- **Pinned host ports.** Access points find the controller on fixed ports
  (8080 device communication, 3478/udp STUN, 10001/udp discovery), so they are
  pinned with `"host:container"` instead of letting kelso pick.
- **Ports for the devices, one `admin` route.** STUN, discovery and device
  communication aren't web pages, so they are `ports`: reachable on this
  machine's address, never published. The web UI is a route with
  `admin = true`, so it isn't handed to the default gateway provider and
  nothing is published by accident. To publish it at
  `https://admin-unifi.<your domain>`:
  `kelso config unifi-network-application route.admin=<provider>`.
- **Logs get their own volume.** Linuxserver keeps everything under `/config`,
  logs included. Mounting `/config/logs` as a `logs` volume keeps them out of
  backups, which only capture `data` volumes.

The manifest:

```toml
[app]
version      = "1.0.0"
display_name = "Unifi Network Application"
network_mode = "open"

[adv_config]
subdomain = { default = "unifi" }

[config]
mongo_pass      = { desc = "MongoDB Password", secret = true, default = "auto" }
mongo_root_pass = { desc = "MongoDB root password", secret = true, default = "auto" }

[volumes]
db_data     = { kind = "data", desc = "MongoDB data" }
app_data    = { kind = "data", desc = "Unifi Network Application data" }
app_logs    = { kind = "logs", desc = "Unifi Network Application logs" }
init_script = { kind = "app", src = "init-mongo.sh", desc = "First run initialization script for mongodb" }

[run.unifi-db]
image = "docker.io/mongo:8.3.7"
volumes = { db_data = "/data/db", init_script = "/docker-entrypoint-initdb.d/init-mongo.sh" }

[run.unifi-db.env]
MONGO_INITDB_ROOT_USERNAME = "root"
MONGO_INITDB_ROOT_PASSWORD = "${mongo_root_pass}"
MONGO_USER = "unifi"
MONGO_PASS = "${mongo_pass}"
MONGO_DBNAME = "unifi"
MONGO_AUTHSOURCE = "admin"

[run.main]
image = "lscr.io/linuxserver/unifi-network-application:10.6.109"
volumes = { app_data = "/config/data", app_logs = "/config/logs" }

[run.main.routes]
admin = { port = "8443:8443", admin = true, scheme = "https" }

[run.main.ports]
stun         = { port = "3478:3478/udp" }
ap_discovery = { port = "10001:10001/udp" }
device_comm  = { port = "8080:8080" }
discover_l2  = { port = "1900:1900/udp" }

[run.main.env]
PUID = "1000"
PGID = "1000"
TZ = "Etc/UTC"
MONGO_USER = "unifi"
MONGO_PASS = "${mongo_pass}"
MONGO_HOST = "unifi-db"
MONGO_PORT = "27017"
MONGO_DBNAME = "unifi"
MONGO_AUTHSOURCE = "admin"
MEM_LIMIT = "1024"
MEM_STARTUP = "1024"
MONGO_TLS = ""
```

## Step 5. Problems with raspberry Pi

On a Raspberry Pi, `kelso start unifi-network-application` doesn't work:
`kelso logs unifi-network-application` shows mongodb using CPU extensions the
Pi's arm chip lacks. Walk the mongo version back until one runs.

`init-mongo.sh` only runs against an empty database, so reset between
attempts. `kelso rm --reset` deletes every volume and unloads the app, keeping
its configuration, secrets and routes:

```bash
kelso stop unifi-network-application
kelso rm --reset unifi-network-application
kelso start unifi-network-application   # loads the edited manifest
```

8.0.11 is >= 8 and runs on the Pi. Healthchecks let `kelso up` (and the status
shown everywhere) know when each container is ready, not merely running:

```toml
[run.unifi-db]
image = "docker.io/mongo:8.0.11"
volumes = { db_data = "/data/db", init_script = "/docker-entrypoint-initdb.d/init-mongo.sh" }
# `ping` needs no credentials.
healthcheck = ["mongosh", "--quiet", "--eval", "db.adminCommand('ping')"]

...

[run.main]
image = "lscr.io/linuxserver/unifi-network-application:10.6.109"
volumes = { app_data = "/config/data", app_logs = "/config/logs" }
healthcheck = "curl -fsk https://localhost:8443/status || exit 1"
```

Set the bundle's `version` to what it runs, `10.6.109`: `kelso update`
compares it.

## Step 6. Publish!

Push the bundle's folder to GitHub; anyone can then
`kelso repo add github://<user>/<repo>/<folder>` to run it.
