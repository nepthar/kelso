# Immich - Photo and Video Storage, Sharing, and Backup

> Immich is a self-hosted photo and video management solution. Easily back up,
> organize, and share your photos. ~ [https://immich.app](https://immich.app)

No hardware acceleration yet.

## Loading

The photo library has to be a directory on the host first — kelso binds a path, it does not speak NFS. Mount the share through fstab, autofs, or a systemd `.mount` unit, declare it in config.toml, then bind:

```toml
[host_volume.photos]
path = "/mnt/immich"
```

```
kelso config immich volume.photos=photos
kelso start immich
```

## Behind a gateway

Immich's phone app cannot answer a gateway's passcode page, so `[sign_in.main]`
leaves `/api/` and `/.well-known/immich` open: the app finds the server by
`/.well-known/immich`, then talks to `/api/`. A gateway cannot sign anyone in
to Immich as an account. Immich's own login is what guards `/api/`. That and
the password of a shared link are login paths, so the gateway limits how often
an address can try them.

## manifest.toml

```toml klso_path="manifest.toml"
[app]
version      = "3.1.0"
display_name = "Immich"
description  = "Self-hosted photo and video backup"
network_mode = "open"

[config]
db_password = { desc = "Postgres password", secret = true, default = "{alnum:16}" }

[volumes]
photos = { kind = "host",  desc = "Photo/video library location. bind to a media share" }
db     = { kind = "data", desc = "Postgres data. Note: this must be on a local disk" }
models = { kind = "temp", desc = "ML model cache" }

[run.main]
image   = "ghcr.io/immich-app/immich-server:v3.1.0"
volumes = { photos = "/data" }

[run.main.routes]
main = { port = "2283" }

[run.main.compose]
depends_on = ["redis", "database"]

[run.main.env]
DB_PASSWORD      = "${db_password}"
DB_USERNAME      = "postgres"
DB_DATABASE_NAME = "immich"
# DB_HOSTNAME / REDIS_HOSTNAME default to the sibling unit names below.
# IMMICH_MACHINE_LEARNING_URL defaults to http://immich-machine-learning:3003.

[run.immich-machine-learning]
image   = "ghcr.io/immich-app/immich-machine-learning:v3.1.0"
volumes = { models = "/cache" }

[run.redis]
image = "docker.io/valkey/valkey:9@sha256:8e8d64b405ce18f41b8e5ee20aa4687a8ed0022d1298f2ce31cdcf3a76e09411"
healthcheck = "redis-cli ping || exit 1"

[run.database]
image   = "ghcr.io/immich-app/postgres:14-vectorchord0.4.3-pgvectors0.2.0@sha256:bcf63357191b76a916ae5eb93464d65c07511da41e3bf7a8416db519b40b1c23"
volumes = { db = "/var/lib/postgresql/data" }

[run.database.compose]
shm_size = "128mb"

[run.database.env]
POSTGRES_PASSWORD    = "${db_password}"
POSTGRES_USER        = "postgres"
POSTGRES_DB          = "immich"
POSTGRES_INITDB_ARGS = "--data-checksums"

[sign_in.main]
open_paths  = ["/api/", "/.well-known/immich"]
login_paths = ["/api/auth/login", "/api/shared-links/login"]
```

