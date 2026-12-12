# The manifest

Every bundle is a `manifest.toml` plus, optionally, the files it ships with. The
manifest is the whole of what kelso knows about an app: what containers to
run, what storage they need, what the operator has to fill in, and what the
outside world can reach. Everything else — the compose file, the run
directory, the volume links — is generated from it.

This is the reference. For a manifest built from nothing in one sitting, read
the [case study](case_study.md).

A manifest is TOML, and unknown sections and keys are refused rather than
ignored, so a typo is an error at load time instead of a setting that
silently did nothing.

---

## `[app]`

The only required section. Keys kelso does not know are refused.

| Key | Type | Default | Meaning |
| --- | --- | --- | --- |
| `version` | string | **required** | The bundle's version. Yours, not the image's. |
| `app_id` | string | from the filename | Refused if it disagrees with the filename. |
| `display_name` | string | `""` | Shown in the UI and `kelso ps` instead of the id. |
| `description` | string | `""` | One line. Shown in the catalog. |
| `author` | string | `""` | Who made the bundle, e.g. `"Jordan Parker <jordan@parker.sh>"`. Shown in `kelso status APP --all` and the web UI. |
| `url` | string | `""` | Where to read more. Must start with `https://` or `http://`; the web UI links to it. |
| `main` | identifier | `"main"` | Which `[run]` unit is the app itself. Must exist. |
| `network_mode` | `open` \| `restrict` \| `ask` \| `watch` \| `host` | **required** | What the app can reach. See [Network modes](#network-modes). |
| `run_group` | `always` \| `service` \| `network` \| `early_app` \| `app` \| `late_app` | `"app"` | When the app starts among the others. See [Run groups](#run-groups). |

```toml
[app]
version      = "1.4.0"
display_name = "Mealie"
description  = "Manage, save, share recipes and make shopping lists"
network_mode = "open"
```

## `[run.<unit>]`

One container each. A single-container app declares just `[run.main]`; units
reach each other by unit name as hostname, on a private network kelso
creates.

| Key | Type | Default | Meaning |
| --- | --- | --- | --- |
| `image` | string | **required** | Pin a tag. `latest` makes a bundle unreproducible; if you keep it, kelsod checks daily for a newer build, `kelso ps` shows `(newer image)`, and `kelso update` pulls it. |
| `cmd` | list of strings | image default | Overrides the image's command. Passed as written: a `$VAR` in it is the container's to expand, not kelso's or compose's. |
| `volumes` | `{ <volume> = "<path in container>" }` | `{}` | Every name must be declared in `[volumes]`. Nothing may go under `/kelso`, which kelso reserves for future use. |
| `env` | `{ KEY = "value" }` | `{}` | `${…}` placeholders are substituted; see below. |
| `routes` | table of `[run.<unit>.routes.<name>]` | `{}` | HTTP or HTTPS services a gateway provider can publish. |
| `ports` | table of `[run.<unit>.ports.<name>]` | `{}` | Raw TCP or UDP ports, reachable on the host's address only. |
| `restart` | `"yes"` \| `"no"` | `"yes"` | `"yes"` restarts a container that crashes, up to five times since the app was last started; after that it stays down and the app shows as failed. `"no"` leaves it stopped, for one-shot commands. Neither brings it back at boot: kelsod starts apps then, by `run_group`. The exception is `"yes"` in run_group `always`, written as `unless-stopped`, so docker starts it as soon as docker is up. |
| `shell` | list of strings | `["/bin/sh", "-c"]` | How kelso runs anything in this unit: its commands and its shell. It must exist in the image; without it they fail with docker's "not found". |
| `connections` | list of strings | `[]` | [Connections](#connectionsname) to give this unit even though its `env` references none of their properties. |
| `healthcheck` | string or list of strings | the image's own | Run in the container to say it is healthy: exits 0 when it is. A list runs as it is; a string runs in `shell`. See [Healthchecks](#healthchecks). |
| `mem_limit` | string | no limit | The most memory the unit may use, as docker writes it: `"256m"`, `"1g"`. Past it, the kernel kills the container and docker restarts it. `kelso doctor` says when a host cannot enforce one. |
| `cpus` | number | no limit | The most CPUs the unit may use; `0.5` is half of one. |
| `compose` | table | `{}` | The escape hatch. See [Free-form docker options](#free-form-docker-options). |

```toml
[run.main]
image   = "lscr.io/linuxserver/unifi-network-application:10.4.57"
volumes = { app_config = "/config" }
env     = { MONGO_HOST = "unifi-db", MONGO_PASS = "${mongo_pass}" }

[run.unifi-db]
image   = "docker.io/mongo:8.0.11"
volumes = { db_data = "/data/db" }
```

## `[volumes]`

What the app needs to keep, and what kind of thing it is. The operator decides
*where* each kind lives, once, by linking `volumes/<kind>` in the kelso root
somewhere else (see the README) — the manifest only says which
kind it wants. That split is the point: a bundle that says `kind = "bulk"` lands
on the big disk on a machine that has one and in the default root on a machine
that does not, with no change to the bundle.

| Kind | For |
| --- | --- |
| `data` | State the app must not lose. Always backed up. |
| `bulk` | Large data — media libraries, archives. Usually a separate disk. Backed up only when turned on. |
| `logs` | Output that can be rotated away without loss. |
| `temp` | Caches and scratch. Safe to delete when the app is not running. |
| `app` | Files the bundle itself ships. Always mounted read-only. |
| `host` | A directory on the machine, chosen by the operator at load time. |

| Key | Type | Default | Meaning |
| --- | --- | --- | --- |
| `kind` | one of the above | **required** | |
| `desc` | string | `""` | Shown to the operator, and worth writing for `host` volumes. |
| `readonly` | bool | `false` | `app` volumes are always read-only; setting `readonly = false` on one is an error. |
| `src` | string | volume name | `app` volumes only: which file or directory in the bundle to mount. |

```toml
[volumes]
db_data     = { kind = "data", desc = "the recipe database" }
media       = { kind = "host", desc = "where your photo library already lives" }
init_script = { kind = "app", src = "init-mongo.sh" }
```

A `host` volume is not a path — it is a *request*. Kelso will not start the
app until the operator binds it to one of the host volumes they declared:

```
kelso config <app> volume.media=photos
```

## `[connections.<name>]`

Something outside the app that it needs to reach, which kelso provides: the
app names a kind, and kelso works out how to get it there on this machine.
What the app needs to know about one is offered as
`${conn.<name>.<property>}`, which `[run.<unit>.env]` maps to whatever names
the app reads. A connection sets no environment variables itself.

What referencing a connection does depends on its kind. A mounted kind is
mounted only into the units that reference it, or that list it in
`[run.<unit>] connections` when they need the mount but no property. A network
kind is app-wide, not restricted to a single container: every unit can reach
it, whether or not it references it.

| Key | Type | Default | Meaning |
| --- | --- | --- | --- |
| `kind` | string | **required** | One of the kinds below, which decides what other keys it takes. |
| `desc` | string | `""` | Shown to the operator. |

An `http` connection can't have the same name as a run unit: docker answers a
unit's name with its container, so the connection would never be reached.

There are two families of kind. The first mounts something from the host at
`/run/kelso/conn/<name>`, and hands the app control of it, so kelso calls each
one out as a danger on load and on the app's page:

| Kind | Gives the app | Properties |
| --- | --- | --- |
| `kelso.admin` | kelsod's admin API: full control of kelso. | `socket`: the admin socket's path in the container. |
| `kelso.sign_in` | kelsod's sign-in API: starts app sign-ins for apps with `[sign_in]`. For a gateway app. | `socket`: the sign-in socket's path in the container. |
| `kelso.app` | kelsod's app API: reads every recorded metric, with `GET /metrics?prefix=&hours=`, and any app's icon, with `GET /apps/<app>/icon`. | `socket`: the app socket's path in the container. |
| `docker.admin` | The docker daemon: full control of the host. | `socket`: the docker socket's path in the container. `host`: the same as a `DOCKER_HOST` value. |

```toml
[connections]
admin = { kind = "kelso.admin" }

[run.main]
image       = "..."

[run.main.env]
KELSO_SOCKET = "${conn.admin.socket}"
```

A mounted connection does not cross machines. Docker Desktop on macOS mounts
the admin socket but cannot carry connections through it, so an app that must
work there takes kelsod's TCP address as an ordinary config value instead, as
kelso-ui does with `api_address`. Behind kproxy nothing reaches the host, so
such an app runs `open` there.

The second family is what an app may reach over the network. These are what
[`network_mode = "restrict"`](#network-modes) lets through, and they are
app-wide, not restricted to a single container. Which kind to use depends on where
the thing lives: anything on the internet is `web`, and anything on your own
network (the LAN, this machine, a VPN like Tailscale) is `http`, whose
address you set.

| Kind | Keys | Gives the app | Properties |
| --- | --- | --- | --- |
| `web` | `hosts`: a list of domains | Each domain, and every subdomain of it, on the internet, over HTTP and HTTPS. | none |
| `http` | `address`: `host:port`, usually a `${config}` reference | That address on your own network, reached over HTTP by the connection's name. | `host`: that name. `url`: `http://<name>`. |

```toml
[connections]
weather = { kind = "web", hosts = ["api.weather.com"] }
fonts   = { kind = "web", hosts = ["fonts.googleapis.com", "fonts.gstatic.com"] }
```

A `web` host is a domain name, not an IP address or a pattern: `*.weather.com`
is refused, since `weather.com` already means that. A `web` connection never
reaches your own network: when a listed domain resolves to a private address,
the connection is refused, so whoever owns the domain can't later point it at
your router or NAS. `web` connections are allowed in `open` mode, where they
change nothing until the app is run behind kproxy, and refused in `host` mode,
which can't limit what the app reaches.

An `http` connection is how an app reaches something on your own network.
Behind kproxy, the app connects to the connection's name, and kproxy sends
that on to the `host:port` in `address`, usually from config, so it is yours to
set:

```toml
[config]
nas_address = { desc = "The NAS's address as host:port, like 192.168.1.20:5000" }

[connections]
nas = { kind = "http", address = "${nas_address}" }

[run.main]

[run.main.env]
NAS_URL = "${conn.nas.url}"
```

The app calls `http://nas`, and kproxy connects it to whatever `nas_address`
says. The host is a name or an IPv4 address, and the port is required. Kelso
fills `address` in on every start, so `kelso config` takes effect at the next
start, and a value that isn't `host:port` stops the app from starting, naming
the fix.

An address you set is yours. One the bundle supplies, written out in `address`
or as the config's `default`, lets the app pick what it reaches on your
network, so in `restrict` and `ask` mode its access card lists it as a
danger. An address
can't reference a `secret` config value: it is shown in receipts and written
to kproxy's rules file.

- Only HTTP: kproxy finds the name in the `Host` header.
- In `open` mode nothing answers the name, so `${conn.nas.url}` is
  `http://<address>` and `${conn.nas.host}` the address itself. Use the
  properties rather than writing `http://nas`, and the app works in every mode.

## Network modes

`[app] network_mode` decides what an app's containers can reach. It is
app-wide: every unit gets the same.

| Mode | The app reaches | Routes |
| --- | --- | --- |
| `open` | Anything, as a plain docker compose app does. Its units share a private network. | Published as usual. |
| `restrict` | Only its `web` and `http` [connections](#connectionsname), plus its own units. | Published on kproxy, which relays them in. |
| `ask` | As `restrict`, and holds a connection to anything else until you allow or deny it. | As `restrict`. |
| `watch` | Any domain, over HTTP and HTTPS, counting each one. For finding out what an app needs. | As `restrict`. |
| `host` | Anything, on the host's own network, with no port isolation. Called out as dangerous. | Refused: the app binds the host's ports itself. |

The manifest's mode is the author's. You can run any app but a `host` one in
another mode with `kelso config <app> network.mode=<mode>`, and go back to the
manifest's with `kelso config <app> network.mode=default`. It takes effect at the next start, and
receipts say when the mode is yours rather than the manifest's.

`kelso net <app>` shows what an app behind kproxy is doing: the domains it is
waiting on in `ask`, and its connections and bytes by domain since kproxy last
started. `kelso net <app> allow <domain>`, `deny` and `forget` decide a domain
and its subdomains, like a `web` host. Decisions are yours, kept with the app's
config across loads and updates, and a running app gets them at once. A deny
beats the manifest's own `web` host. `kelso ps` and `kelso status` say when an
app in `ask` is waiting on you.

To find out what an app needs, run it in `watch`, use it, and read
`kelso net <app>`, which adds a `[connections]` line for each domain it reached
that the manifest doesn't list. A refused name in `restrict` fails at its DNS lookup, so it
never shows up there.

In `restrict`, `ask` and `watch`, the app's units sit on an internal network
with no route out, so a connection to a raw IP address fails. One more
container, `kproxy`, is on both that network and an ordinary one. It answers
the units' DNS, lets their HTTP and HTTPS through to the domains the mode
allows, and relays each route and port, TCP or UDP, in to its unit. Kelso gives each
such app its own subnet, kept across loads like a port.

What running behind kproxy costs the app:

- **Every client appears to come from kproxy.** The app sees kproxy's address
  instead of each visitor's. An app that decides things by client IP, such as
  local-only access, per-IP rate limits, or "trusted network" logins, will
  treat every visitor alike. Jellyfin, for one, would treat internet viewers as
  local. Such apps should stay `open`.
- **Only HTTP and HTTPS go out,** on ports 80 and 443, by name.
- **A unit can't be named `kproxy`,** and its `compose` table can't set `dns`
  or `networks`, which kelso sets. This holds in every mode but `host`, since
  any such app can be put behind kproxy.

Behind kproxy, an app needs docker 27 or newer: older versions ignore the option
that keeps the app's network from having an address on the host, so the app
could reach the host's own services. `kelso start` refuses on an older docker,
and `kelso doctor` notes it.

kproxy's source ships inside kelso, and docker builds it the first time an app
starts behind it, which takes about a minute; later starts reuse the image.
See [kproxy's README](../kproxy/README.md) for how the proxy works.

## `[config]` and `[adv_config]`

Values the operator supplies. `[adv_config]` is the same thing, marked as
noise a normal operator should not have to read. The two share one namespace,
so a name may appear in only one of them.

| Key | Type | Default | Meaning |
| --- | --- | --- | --- |
| `desc` | string | `""` | What this is, in the operator's words rather than the app's. |
| `default` | string | none | With no default, the app will not start until the value is set. |
| `secret` | bool | `false` | Stored encrypted, never returned by the API or shown in the UI. |

On a secret, `default` is not a value but a recipe: kelso generates the
secret at load and the operator never sees or sets it.

| Default | Generates |
| --- | --- |
| `"auto"` | 32 letters and digits, the same as `"{alnum:32}"` |
| `"{alnum:N}"` | N letters and digits (16 if `:N` is left off) |
| `"{hex:N}"` | N lowercase hex digits (16 if `:N` is left off) |
| `"{password:N}"` | N letters, digits and punctuation, no whitespace (16 if `:N` is left off) |

Text outside the braces is kept as written, so `"kelso-{hex:8}"` gives
`kelso-3f9a01c2`. A secret default with no `{…}` in it is refused at load:
it would be the same secret on every install.

The one exception is `default = ""`: a secret the app can run without. Kelso
generates nothing, the app starts with it empty, and the operator sets it
when they have it, as with a token that only another service can issue.

```toml
[config]
admin_email = { desc = "Login for the web interface" }
timezone    = { desc = "IANA timezone", default = "UTC" }

[adv_config]
mongo_pass  = { secret = true, default = "auto" }
```

Set them with `kelso config <app> timezone=America/Denver`, or from the
app's page in the web UI.

Kelso stores only what the operator sets and the secrets it generates. Every
other value is the manifest's default, read afresh each time, so a new default
in a reloaded bundle takes effect. `kelso config <app>` and the web UI say
where each value comes from: the manifest's default, set by you, generated by
kelso, or kept while published (see `subdomain` below). A value named with
`kelso config <app> NAME=VALUE` is stored as yours even when it equals the
default, so it stays when the manifest's changes; the web UI stores only the
values you change.
`kelso config <app> --unset timezone`, or the unset box in the web UI, puts a
value back to the manifest's default. A generated secret and a value with no
default cannot be unset: give a new value instead. A value stored before kelso
worked this way, when loading copied every default, counts as set by you even
where it equals the default; unset it to follow the manifest again.

A change to a loaded app takes effect the next time it starts. That goes for
config values, volume binds, the subdomain and route assignments alike. While
the app is running, `kelso ps` shows its config as `restart`, and `kelso config`
and the web UI say so; `kelso restart <app>` applies it.

### App options

Every app also has these, whether its manifest mentions them or not. They
share the config namespace and always have a default.

| Name | Default | Accepts |
| --- | --- | --- |
| `subdomain` | the app id's last part | A DNS label: letters, digits, `_` and `-`. Routes are published under it. |
| `run_group` | the manifest's `[app] run_group` | One of the six [run groups](#run-groups). |

A manifest may declare `subdomain` in `[config]` or `[adv_config]` to change
its default and description, or to leave the default out and make the operator
set it. The value is still checked the same way, and it cannot be a secret.
`run_group` is set on `[app]` instead.

While any of an app's routes is assigned a gateway provider, kelso keeps the
subdomain it was published under, so a new default in the manifest does not
move published addresses. Once no route is assigned one, the subdomain follows
the manifest again. Setting `subdomain` yourself overrides both. Unsetting a
subdomain kept while published takes the manifest's at the next start, and the
routes move with it if it changed.

```toml
[adv_config]
subdomain = { default = "recipes" }
```

### Run groups

`[app] run_group` says when an app starts among the others. The operator can
move one app with `kelso config <app> run_group=<group>`; until they do, a
reload takes whatever the manifest says now.

| Group | For | |
| --- | --- | --- |
| `always` | kelso-ui | Starts with kelsod and stops with it; docker brings it back by itself (`unless-stopped`). `kelso up` and `kelso down` leave it alone. |
| `service` | Support services that apps or networking depend on | |
| `network` | Gateways, proxies, tunnels | |
| `early_app` | Apps that must be up before the others | |
| `app` | Everything else. The default | |
| `late_app` | Apps that start after everything else | |

`kelso up` starts them in this order, waiting for each group to be ready before
the next; `kelso down` stops them in reverse. Commands that take several apps
use the same order.

`always`, `service` and `network` are *services*; `early_app`, `app` and
`late_app` are *apps*. That one split is what every command means by the two
words:

- `kelso up services` starts only the services, and `kelso down apps` stops
  only the apps. With no word, each does everything.
- `kelso ps` leaves services out unless asked (`kelso ps -a`).
- `kelso list services` and `kelso list apps` print each.

`always` is the one exception: it is a service that `kelso up` and `kelso down`
leave alone.

kelsod runs `kelso up` when it starts; `[kelsod] up_at_boot` says how much:
`apps` (everything, unless set), `services`, or `none`. An app stopped with
`kelso stop` is left stopped by all of these until it is started with `kelso
start`.

## `[run.<unit>.routes.<name>]`

A named HTTP or HTTPS service a gateway provider can publish. The route named
`main` is published at the app's bare subdomain; every other name gets
`<name>-<subdomain>`.

| Key | Type | Default | Meaning |
| --- | --- | --- | --- |
| `port` | string | **required** | `"8080"` (kelso picks the host port) or `"8443:8443"` (pinned). Always TCP. |
| `scheme` | `http` \| `https` | `http` | How a reverse proxy should *dial the container*, not what a browser sees. |
| `admin` | bool | `false` | Not handed to the default gateway provider on first load; the operator can still publish it. |
| `desc` | string | `""` | Shown beside the URL. |

```toml
[run.main.routes]
main    = { port = "8443", scheme = "https" }
console = { port = "9443", scheme = "https", admin = true, desc = "Admin console" }
```

Pin a host port only when something outside kelso already points at it — a TV
that expects `:8096`, or an app that advertises its own port. Otherwise let
kelso allocate, and collisions stop being your problem.

Which gateway providers publish a route is the operator's call, not the
manifest's. A route can go through several at once — say, Pangolin for the
internet and Nginx Proxy Manager for the LAN:

```sh
kelso config immich route.main=pangolin,npm
```

The first one listed is the primary: its domain is the one `${routes.<name>}`
and `${klso.domain}` resolve to. Take it out and the next one becomes primary.
`kelso config <app> route.main=none` publishes the route nowhere; `none` cannot be combined with
other providers.

## `[run.<unit>.ports.<name>]`

A named TCP or UDP port that isn't HTTP: discovery, STUN, a game server. It is
reachable on the host's address and is never published by a gateway provider.
Nothing in kelso stands in front of it, so the app's access card lists each
host port as caution.
Route and port names share one namespace in an app.

| Key | Type | Default | Meaning |
| --- | --- | --- | --- |
| `port` | string | **required** | `"3478"` (kelso picks the host port) or `"3478:3478"` (pinned), TCP unless it ends in `/udp`. |
| `type` | string | none | What speaks on the port. Only `"prometheus"`, on a TCP port. |
| `desc` | string | `""` | Shown beside the port. |

```toml
[run.main.ports]
stun    = { port = "3478:3478/udp" }
metrics = { port = "9090", type = "prometheus" }
```

An app has one `prometheus` port at most, and it is published on the host's
loopback address alone: only kelsod reads it. While the app runs, kelsod reads
`/metrics` from it every five minutes and records each counter and gauge as
`app/<app_id>/<name>{<labels>}`: a gauge as read, a counter as its rate per
second. It records at most 500 series from one read, and does not follow a
redirect.

## `[commands.<name>]`

Operations the app declares for itself, runnable from the CLI or as a button
in the web UI. This is how a bundle ships its own maintenance: a backup, a
reindex, a password reset.

The Run button and `kelso cmd` run a command's string in its unit's `shell`,
with the operator's arguments added to the end. `kelso shell` prints a unit's
commands before opening its shell, and the web UI's shell lists them to copy.

| Key | Type | Default | Meaning |
| --- | --- | --- | --- |
| `cmd` | string | **required** | Run by the unit's `shell`, with any operator arguments added to the end as they were typed. |
| `run_unit` | identifier | `"main"` | Which container to run it in. Must exist in `[run]`. |
| `desc` | string | `""` | Shown in `kelso cmd <app>` and in the UI. |

If a command runs longer than 5 minutes, kelso stops monitoring it and logging
its output: it notes that it detached at the end of the run log and records the
run as `detached`. The command keeps running in its container until it
finishes. Until then -- for those first 5 minutes -- a running command holds its
app's lock, so stopping or reloading the app waits for it.

```toml
[commands.backup]
cmd      = "mealie-cli backup create"
desc     = "Write a backup into the data volume"

[commands.psql]
cmd      = "psql -U postgres"
run_unit = "database"
desc     = "Open a database shell"
```

## `[sign_in]`

How a gateway app can sign a visitor in to this app as one of its accounts,
and which paths it leaves open. Optional, and kelso itself does nothing with
it: a gateway such as kelso-gw reads it when one of the app's routes is on a
`kelso_gw` gateway provider. An app without it, or without a `level`, can
still sit behind a gateway's passcodes; a visitor then reaches the app's own
login. Whether a gateway asks visitors anything is the
operator's choice in the gateway, never the bundle's.

| Key | Type | Default | Meaning |
| --- | --- | --- | --- |
| `level` | string | none | `header`: the app trusts a header naming the account. `session`: a command starts an app session. Without it, the section holds `open_paths` and nothing else. |
| `user_header` | string | **required** at `header` | The request header the app reads the account's name from. |
| `headers` | table | `{}` | `header` level. Headers sent on every signed-in request. Values may reference config, secrets included: `"${proxy_secret}"`. |
| `entry_path` | string | none | `header` level. Where a browser is sent right after its host cookie is linked, for an app that reads its sign-in on one page only. `${return_path}` is the path the visitor asked for. |
| `command` | string | **required** at `session` | The `[commands]` entry that starts and ends app sessions. |
| `accounts` | list | `[]` | The app's account names, when they are fixed. A gateway then offers only these. |
| `open_paths` | list | `[]` | Paths a gateway passes to the app without asking anyone to sign in, such as `"/api/"`. At either level, or with none. |

```toml
[adv_config]
proxy_secret = { secret = true, default = "auto" }

[run.main.env]
REVERSE_PROXY_AUTH_SECRET = "${proxy_secret}"

[sign_in]
level       = "header"
user_header = "X-Forwarded-User"
headers     = { X-Mealie-Reverse-Proxy-Secret = "${proxy_secret}" }
entry_path  = "/login?redirect=${return_path}"
```

At the `header` level the app must not believe `user_header` from just
anyone. The app's own host port stays reachable on the network, so the app has
to require something only the gateway sends: a secret header, as above, or a
check on the sender's address.

`kelso sign-in test <app> <account>` prints the headers a gateway would send
for that account, with secret values hidden, and refuses if a config they
reference is unset. It sends no request.

At the `session` level a gateway asks kelso to run `command` each time it
links a browser to the app, and again when the visitor signs out. The command
runs in its `run_unit`, which must be running, and gets one JSON request on
stdin: `do` is `start` or `end`, with `app`, `session_id`, and for `start`
`account`, `origin` (`https://<host>`) and `accepts`. It prints one JSON
result on stdout and exits 0, within 15 seconds; a failure exits non-zero, and
the last line of its stderr says why. That line reaches the gateway's log, so
keep tokens and passwords out of it. [The sign-in protocol](sign-in.md) defines the
request and the result. A `start` prints what the browser needs,
such as `{"local_storage": {"key": "value"}, "session": true}`, and starts a
new app session or replaces the one with that `session_id`; an `end` ends it
and prints `{}`. kelso never logs what the command prints, and `kelso sign-in
test` does not run it.

```toml
[commands.sign-in]
cmd = "python3 /app/sign_in.py"

[sign_in]
level   = "session"
command = "sign-in"
```

`open_paths` is for what cannot follow a browser to a sign-in page: an API
that a phone or TV app reaches with tokens of its own, or `/.well-known/`
files another server fetches. Each is a path prefix on whole segments:
`"/api"` and `"/api/"` both cover `/api` and `/api/recipes`, never `/apiary`.
Matching is exact and case-sensitive, with no patterns. An entry is plain
characters only: no `//`, `.` or `..` segments, `%`, `;`, `?`, `#`, `*`, `\`
or spaces. `"/"` is refused; an operator who wants the whole app open turns
its sign-in off in the gateway. The paths go on the app's access card, at
caution level, since anyone who can reach the gateway can reach them.

A gateway passes a request on an open path from a visitor it has not signed
in with no account headers and no cookies: the app must authenticate it
itself, such as by a token in `Authorization`. A browser already signed in
through the gateway stays signed in there. `/.well-known/` alone is not
enough for CalDAV or CardDAV: `/.well-known/caldav` redirects to the DAV
root, which must be open too. See [the sign-in protocol](sign-in.md#paths-kelso-gw-leaves-open)
for how kelso-gw reads a request's path. For an app whose sign-in is off in the
gateway, every path is open anyway, so `open_paths` changes nothing.

An app the gateway cannot sign anyone in to can still have open paths: a
`[sign_in]` with `open_paths` alone. Immich's phone app finds its server by
`/.well-known/immich` and then talks to `/api/`, and cannot answer a passcode
page:

```toml
[sign_in]
open_paths = ["/api/", "/.well-known/immich"]
```

Without a `level`, any other `[sign_in]` key is refused, and so is a section
with neither.

## `[cron.<name>]`

Runs one of the app's `[commands]` on a schedule. kelsod checks every five
minutes and runs what is due, one job at a time, so a schedule is best effort
to within a few minutes and a long job delays the ones after it. A job whose
unit is not running is skipped and stays due until it is. If kelsod was down
through several scheduled times, the job runs once, not once per miss; a job
that has never run counts from when its app was loaded. Each run is recorded
on the Activity and Cron pages, with its output and whether it exited 0.
`kelso cron` lists what is next and `kelso cron tick` runs what is due now.
`kelso cron disable APP JOB` keeps a job from running on its schedule until
`kelso cron enable APP JOB`, after which it waits for its next time rather than
catching up. To run it now, run its command: `kelso cmd APP COMMAND`. Kelso's
own scheduled jobs are disabled and enabled by name alone (`kelso cron disable
image-check`) and run now with `kelso system cmd image-check`. kelso-ui's Cron
page does the same.

Jobs should generally be short (~1 minute). Like any command, a job that runs
longer than 5 minutes is detached from. A long-running job belongs in a
background process in the app itself, which cron can kick off.

| Key | Type | Default | Meaning |
| --- | --- | --- | --- |
| `schedule` | string | **required** | Five-field cron: minute, hour, day of month, month, day of week, in the host's local time. Each field is `*` or a comma list of `n`, `a-b`, `*/s`, `a-b/s`. Day of week is 0-7, both 0 and 7 Sunday. |
| `command` | identifier | **required** | A `[commands]` entry. |
| `args` | string | `""` | Added to the command, as an operator's arguments would be. |

```toml
[cron.nightly-backup]
schedule = "0 3 * * *"
command  = "backup"
args     = "--keep 7"
```

## Substitution in `env`

`${…}` in `[run.<unit>.env]` is resolved against one flat keyspace, at load
time, and a reference to something that does not exist is an error rather than
an empty string:

- `${<config key>}` — anything from `[config]` or `[adv_config]`, and the app
  options.
- `${routes.<name>}` — the full public URL of a declared route, through its
  primary (first-listed) provider. A route published nowhere gives its address
  on the host instead, as the start receipt prints it.
- `${klso.…}` — the app's own resolved values:

  | Key | Resolves to |
  | --- | --- |
  | `${klso.domain}` | `<subdomain>.<domain>` of the `main` route's primary provider, e.g. `recipes.example.com`; `<subdomain>.kelso.localhost` while unassigned |
  | `${klso.kelso_id}` | This kelso's id: 16 hex digits, the same for every app and across reloads. Made once and kept in kelsodb, so it comes back with `kelso restore` from that host's backups |
  | `${klso.volumes}` | This unit's volumes as `name:/path/in/container`, comma-separated |
  | `${klso.routes}` | This unit's routes as `name:container_port`, comma-separated |
  | `${klso.ports}` | This unit's ports as `name:container_port`, comma-separated |
  | `${klso.cmd}` | This unit's `cmd`, joined with spaces |

These are substitutions, not environment variables: a container sees one only
when its `[run.<unit>.env]` maps it to a name, e.g.
`KLSO_DOMAIN = "${klso.domain}"`. The only variables every unit gets without
asking are `KLSO_ID`, `KLSO_VERSION`, and `KLSO_RUN_UNIT`.

```toml
[run.main.env]
# Jellyfin advertises this address to clients on the network.
JELLYFIN_PublishedServerUrl = "${routes.main}"
DB_PASSWORD                 = "${mongo_pass}"
```

## Healthchecks

A unit's `healthcheck` is a command docker runs inside the container; exiting
0 means healthy. The bundle says only what to run. Kelso writes it into
compose with the timing: every 5 seconds for the first 2 minutes after a start,
so `kelso up` hears quickly, and every 60 seconds after that. Kelso never runs
the check itself; it reads what docker last recorded.

```toml
[run.db]
image       = "docker.io/mongo:8.0.11"
healthcheck = ["mongosh", "--quiet", "--eval", "db.adminCommand('ping')"]

[run.main]
image       = "nginx:alpine"
healthcheck = "wget -q -O /dev/null http://127.0.0.1:8080/ || exit 1"
```

Leave it out when the image already has a healthcheck (`docker image inspect
--format '{{json .Config.Healthcheck}}' <image>` shows it): that one applies
as the image's author wrote it.

## Free-form docker options

`[run.<unit>.compose]` is copied verbatim into that unit's compose service, for
the things kelso does not model:

```toml
[run.main.compose]
shm_size = "64m"

[run.main.compose.ulimits.nofile]
soft = 10032
hard = 10032
```

Two rules apply.

**Keys kelso generates are refused** — `image`, `volumes`, `ports`, `labels`,
`environment`, `command`, `hostname`, `restart`, `network_mode`,
`healthcheck`, `mem_limit`, `cpus`, and `dns` and `networks` too, which
kproxy needs. Those have
manifest fields; setting them twice would mean one of them silently losing.

**Keys kelso does not recognise are announced.** There is an allowlist of
options that shape how a container runs without reaching outside it —
`depends_on`, `shm_size`, `user`, `ulimits`, `read_only` and
friends — and anything outside it is a DANGER item on the app's access card,
shown on load, in `kelso status <app> --all`, and in the web UI:

```
[DANGER]   Host access  main: privileged = true (docker option kelso doesn't check)
```

`kelso load` then asks before going on, unless the card is the same as the
loaded copy's; `--human-yes` answers for the operator.

Nothing is refused: the machine belongs to the operator, and `privileged =
true` is a legitimate thing for a bundle to need. But kelso cannot know what an
arbitrary compose key does, so it says so and shows the operator exactly what
was asked for. A misspelled key is listed too, and compose then refuses to
start the app with its own error. See
[demo-danger](../demo-apps/net.klso.demo-danger.klso.md).

## A bundle in one file

Anything above can live in a `<app_id>.klso.md` markdown file instead of a
folder, with the manifest and any scripts in fenced code blocks tagged with
their path:

````markdown
# My App

Whatever prose you like, including why the manifest looks the way it does.

```toml klso_path="manifest.toml"
[app]
version = "1.0.0"
network_mode = "open"
```

```sh klso_path="start.sh:+x"
#!/bin/sh
exec my-app --config /config
```
````

The `:+x` suffix marks the extracted file executable, which a script you
intend to run as a container command needs.

One file, committable anywhere, readable as documentation by someone who has
never run kelso. See [demo-markdown](../demo-apps/net.klso.demo-markdown.klso.md).

## Checking your work

```bash
kelso check <path>       # everything wrong with a bundle, without loading it
kelso status <app> --all # what the manifest declares, resolved
kelso load <app>         # parse errors, one list, with the key that caused each
```

`kelso check` reads a bundle folder or `.klso.md` file and lists its
problems together: a manifest kelso would refuse, an `app` volume whose files
are missing, a start script that is missing or not executable. It exits 1 when
there are any. Its warnings are guesses and exit 0: an image with no version,
a server that seems to listen on loopback, a route on a port nothing in the
bundle mentions. `--json` prints both lists as `{subject, message}` records.

`kelso status APP` on an unloaded app reads the manifest it *would* load
from, so it is the fastest way to see whether an edit did what you meant.
