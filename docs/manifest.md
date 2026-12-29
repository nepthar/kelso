# The manifest

A bundle is a `manifest.toml` plus any files it ships. The manifest is all
kelso knows about an app; the compose file, run directory and volume links are
generated from it. For a manifest built from nothing, read the
[case study](case_study.md).

Loading copies a bundle folder under `app_bundle/`, and the copy follows links.
So `kelso load` refuses a bundle with a link that leads out of it, points at
nothing, or loops back into itself. Remove the link, or copy what it points to
into the bundle. A `--dev` app is not copied, so its folder may hold such links,
such as a `.venv`.

It is TOML. Unknown sections and keys are refused, so a typo fails at load.

---

## `[app]`

The only required section.

| Key | Type | Default | Meaning |
| --- | --- | --- | --- |
| `version` | string | **required** | The bundle's version, not the image's. |
| `app_id` | string | from the filename | Refused if it disagrees with the filename. |
| `display_name` | string | `""` | Shown in the UI and `kelso ps` instead of the id. |
| `description` | string | `""` | One line. Shown in the catalog. |
| `author` | string | `""` | E.g. `"Jordan Parker <jordan@parker.sh>"`. Shown in `kelso status APP --all` and the web UI. |
| `url` | string | `""` | Must start with `https://` or `http://`; the web UI links to it. |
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

One container each; a single-container app declares just `[run.main]`. Units
reach each other by unit name as hostname, on a private network kelso creates.

| Key | Type | Default | Meaning |
| --- | --- | --- | --- |
| `image` | string | **required** | Pin a tag. With `latest`, kelsod checks daily for a newer build, `kelso ps` shows `(newer image)`, and `kelso update` pulls it. |
| `cmd` | list of strings | image default | Overrides the image's command. Passed as written: a `$VAR` is the container's to expand, not kelso's or compose's. |
| `volumes` | `{ <volume> = "<path in container>" }` | `{}` | Every name must be declared in `[volumes]`. Nothing may go under `/kelso` (reserved). |
| `env` | `{ KEY = "value" }` | `{}` | `${…}` placeholders are substituted; see [Substitution in `env`](#substitution-in-env). |
| `routes` | table of `[run.<unit>.routes.<name>]` | `{}` | Advertise HTTP or HTTPS services for publication through a gateway. |
| `ports` | table of `[run.<unit>.ports.<name>]` | `{}` | Open TCP or UDP ports directly on the host without gateway publication. |
| `restart` | `"yes"` \| `"no"` | `"yes"` | `"yes"` restarts a crashed container up to five times since the app was last started, then it stays down and the app shows as failed. `"no"` leaves it stopped, for one-shot commands. Neither brings it back at boot (kelsod starts apps then, by `run_group`), except `"yes"` in run_group `always`, written as `unless-stopped` so docker starts it as soon as docker is up. |
| `startup_await` | boolean | `false` | Runs this unit by itself, to completion, each time the app starts, before any other unit. Its output goes to the console and the activity log. If it exits non-zero, nothing else starts. It never restarts, so it needs no `restart`. One unit at most, and not `main`. See [Compiling the app's own source](#compiling-the-apps-own-source). |
| `shell` | list of strings | `["/bin/sh", "-c"]` | How kelso runs anything in this unit: its commands and its shell. Must exist in the image, or they fail with docker's "not found". |
| `connections` | list of strings | `[]` | [Connections](#connectionsname) to give this unit even though its `env` references none of their properties. |
| `healthcheck` | string or list of strings | the image's own | Exits 0 when healthy. A list runs as is; a string runs in `shell`. See [Healthchecks](#healthchecks). |
| `mem_limit` | string | no limit | Docker syntax: `"256m"`, `"1g"`. Past it, the kernel kills the container and docker restarts it. `kelso doctor` says when a host cannot enforce one. |
| `cpus` | number | no limit | Most CPUs the unit may use; `0.5` is half of one. |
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

### Compiling the app's own source

An app compiles its own source with a one-shot unit that runs before the
others. Here `build` compiles the Go source the bundle ships in `src/` into a
`data` volume, which is backed up, and `main` runs the result:

```toml
[volumes]
src = { kind = "app" }
bin = { kind = "data" }
go_cache = { kind = "temp" }

[run.build]
image   = "golang:1.27.3-alpine"
cmd     = ["/src/build.sh"]
startup_await = true
volumes = { src = "/src", bin = "/out", go_cache = "/cache" }
env     = { GOCACHE = "/cache/build", GOMODCACHE = "/cache/mod" }

[run.main]
image   = "docker.io/library/alpine:3.25.1"
cmd     = ["/app/server"]
volumes = { bin = "/app" }
```

`build.sh` hashes the source, `uname -m` and `go version`, and exits at once
when the hash matches the one it wrote beside the program last time, so only a
start after a change compiles. With `startup_await`, `kelso start` runs `build`
first and shows the compiler's output as it goes. `main` starts only if `build`
exits 0; if it fails, the error is already on screen and in the activity log.
`build`'s finished container stays, and `kelso ps` counts it as done, not
missing. [kelso-gw](../apps/net.klso.kelso-gw.klso/manifest.toml) does
this, with `fe/build.sh`.

Since this happens on app startup, the app is transitioning between two
states. This means that kelso holds the lock the entire time your awaited
container runs: another kelso command that needs the lock gives up after 5
seconds until `build` finishes. That includes `kelso net` and the web UI's
network page, so in `ask` mode a domain the unit needs can't be approved while
it waits: list it in `[connections]` or allow it before the start.

## `[volumes]`

What the app needs to keep, and of what kind. The manifest names only the kind;
the operator decides where each kind lives by linking `volumes/<kind>` in the
kelso root (see the README). So `kind = "bulk"` lands on the big disk where
there is one, with no change to the bundle.

| Kind | For |
| --- | --- |
| `data` | State the app must not lose. Always backed up. |
| `bulk` | Large data: media libraries, archives. Usually a separate disk. Backed up only when turned on. |
| `logs` | Output that can be rotated away without loss. |
| `temp` | Caches and scratch. Safe to delete when the app is not running. |
| `app` | Files the bundle itself ships. Always mounted read-only. |
| `host` | A directory on the machine, chosen by the operator at load time. |

| Key | Type | Default | Meaning |
| --- | --- | --- | --- |
| `kind` | one of the above | **required** | |
| `desc` | string | `""` | Shown to the operator; worth writing for `host` volumes. |
| `readonly` | bool | `false` | `app` volumes are always read-only; `readonly = false` on one is an error. |
| `src` | string | volume name | `app` volumes only: which file or directory in the bundle to mount. |

```toml
[volumes]
db_data     = { kind = "data", desc = "the recipe database" }
media       = { kind = "host", desc = "where your photo library already lives" }
init_script = { kind = "app", src = "init-mongo.sh" }
```

A `host` volume is a request, not a path: the app will not start until the
operator binds it to one of their declared host volumes:

```
kelso config <app> volume.media=photos
```

## `[connections.<name>]`

Something outside the app that kelso provides: the app names a kind, kelso
works out how to reach it on this machine. Its properties are offered as
`${conn.<name>.<property>}`, which `[run.<unit>.env]` maps to the names the
app reads. A connection sets no environment variables itself.

A mounted kind is mounted only into units that reference it, or that list it in
`[run.<unit>] connections` when they need the mount but no property. A network
kind is app-wide: every unit can reach it, referenced or not.

| Key | Type | Default | Meaning |
| --- | --- | --- | --- |
| `kind` | string | **required** | One of the kinds below; decides what other keys it takes. |
| `desc` | string | `""` | Shown to the operator. |

An `http` connection can't share a name with a run unit: docker answers a
unit's name with its container, so the connection would never be reached.

**Mounted kinds** put something from the host at `/run/kelso/conn/<name>` and
hand the app control of it, so kelso calls each out as a danger on load and on
the app's page:

| Kind | Gives the app | Properties |
| --- | --- | --- |
| `kelso.admin` | kelsod's admin API: full control of kelso. | `socket`: the admin socket's path in the container. |
| `kelso.sign_in` | kelsod's sign-in API: starts app sign-ins for apps with `[sign_in.<route>]`. For a gateway app. | `socket`: the sign-in socket's path in the container. |
| `kelso.app` | kelsod's app API: every recorded metric (`GET /metrics?prefix=&hours=`) and any app's icon (`GET /apps/<app>/icon`). | `socket`: the app socket's path in the container. |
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
work there takes kelsod's TCP address as a config value instead (kelso-ui's
`api_address`). Behind kproxy nothing reaches the host, so such an app runs
`open`.

**Network kinds** are what [`network_mode = "restrict"`](#network-modes) lets
through, app-wide. Anything on the internet is `web`; anything on your own
network (the LAN, this machine, a VPN like Tailscale) is `http`, with an
address you set.

| Kind | Keys | Gives the app | Properties |
| --- | --- | --- | --- |
| `web` | `hosts`: a list of domains | Each domain and every subdomain of it, on the internet, over HTTP and HTTPS. | none |
| `http` | `address`: `host:port`, usually a `${config}` reference | That address on your own network, reached over HTTP by the connection's name. | `host`: that name. `url`: `http://<name>`. |

```toml
[connections]
weather = { kind = "web", hosts = ["api.weather.com"] }
fonts   = { kind = "web", hosts = ["fonts.googleapis.com", "fonts.gstatic.com"] }
```

`web`:

- A host is a domain name, not an IP address or a pattern: `*.weather.com` is
  refused (`weather.com` already covers it).
- Never reaches your own network: a listed domain that resolves to a private
  address is refused, so its owner can't later point it at your router or NAS.
- Allowed in `open` mode, where it changes nothing until the app runs behind
  kproxy; refused in `host` mode, which can't limit what the app reaches.

`http`: behind kproxy, the app connects to the connection's name and kproxy
forwards to `address`, usually from config so it is yours to set:

```toml
[config]
nas_address = { desc = "The NAS's address as host:port, like 192.168.1.20:5000" }

[connections]
nas = { kind = "http", address = "${nas_address}" }

[run.main]

[run.main.env]
NAS_URL = "${conn.nas.url}"
```

The app calls `http://nas`, and kproxy connects it to `nas_address`.

- The host is a name or an IPv4 address; the port is required.
- `address` is filled in on every start, so `kelso config` takes effect at the
  next start; a value that isn't `host:port` stops the app from starting,
  naming the fix.
- An address the bundle supplies (in `address` or as the config's `default`)
  lets the app pick what it reaches on your network, so in `restrict` and `ask`
  its access card lists it as a danger.
- It can't reference a `secret` config value: it is shown in receipts and
  written to kproxy's rules file.
- Only HTTP: kproxy finds the name in the `Host` header.
- In `open` mode nothing answers the name, so `${conn.nas.url}` is
  `http://<address>` and `${conn.nas.host}` the address. Use the properties
  rather than writing `http://nas`, and the app works in every mode.

## Network modes

`[app] network_mode` decides what an app's containers can reach. Every unit
gets the same.

| Mode | The app reaches | Routes |
| --- | --- | --- |
| `open` | Anything, as a plain docker compose app does. Its units share a private network. | Published as usual. |
| `restrict` | Only its `web` and `http` [connections](#connectionsname), plus its own units. | Published on kproxy, which relays them in. |
| `ask` | As `restrict`, and holds a connection to anything else until you allow or deny it. | As `restrict`. |
| `watch` | Any domain, over HTTP and HTTPS, counting each one. For finding out what an app needs. | As `restrict`. |
| `host` | Anything, on the host's own network, with no port isolation. Called out as dangerous. | Refused: the app binds the host's ports itself. |

The operator can run any app but a `host` one in another mode with
`kelso config <app> network.mode=<mode>`, and return to the manifest's with
`network.mode=default`. It takes effect at the next start; receipts say when
the mode is the operator's.

`kelso net <app>` shows, for an app behind kproxy, domains waiting on a
decision in `ask`, and connections and bytes by domain since kproxy started. `kelso net <app> allow <domain>`, `deny` and `forget` decide a domain
and its subdomains, like a `web` host. Decisions are kept with the app's config
across loads and updates, and a running app gets them at once. `kelso ps` and
`kelso status` say when an app in `ask` is waiting on you.

The access card shows your saved web rules in `restrict`, `ask` and `watch`.
Denying a name replaces the manifest's `web` rule for that name. A more
specific rule still wins. For example, if the app lists `api.example.com`,
denying `example.com` leaves that API available. In `open` mode the proxy
is off and saved rules have no effect.

To find what an app needs, run it in `watch`, use it, and read
`kelso net <app>`, which adds a `[connections]` line for each domain reached
that the manifest doesn't list. (In `restrict`, a refused name fails at its DNS
lookup, so it never shows up there.)

In `restrict`, `ask` and `watch`, the units sit on an internal network with no
route out, so a connection to a raw IP address fails. One more container,
`kproxy`, is on that network and an ordinary one: it answers the units' DNS,
lets their HTTP and HTTPS through to the domains the mode allows, and relays
each route and port (TCP or UDP) in to its unit. Each such app gets its own
subnet, kept across loads like a port.

What running behind kproxy costs the app:

- **Every client appears to come from kproxy.** An app that decides things by
  client IP (local-only access, per-IP rate limits, "trusted network" logins)
  will treat every visitor alike; Jellyfin would treat internet viewers as
  local. Such apps should stay `open`.
- **Only HTTP and HTTPS go out,** on ports 80 and 443, by name.
- **A unit can't be named `kproxy`,** and its `compose` table can't set `dns`
  or `networks`. This holds in every mode but `host`, since any such app can be
  put behind kproxy.
- **Docker 27 or newer is required:** older versions ignore the option that
  keeps the app's network from having an address on the host, so the app could
  reach the host's own services. `kelso start` refuses on an older docker, and
  `kelso doctor` notes it.

kproxy's source ships inside kelso; docker builds it the first time an app
starts behind it (about a minute), and later starts reuse the image. See
[kproxy's README](../kproxy/README.md).

## `[config]` and `[adv_config]`

Keep `[config]` short. Put the decisions someone needs to make to use the
app here. Put occasional overrides and generated values with sensible
defaults in `[adv_config]` so the main form stays easy to scan. A name
can appear in only one of the two.

Expose a setting when you can name a reason an operator would change it.
Leave the image's other defaults alone. A fixed value the bundle needs can
go straight in the unit's `env`. For a connection, an optional `desc` can
explain why the app needs to reach that destination.

| Key | Type | Default | Meaning |
| --- | --- | --- | --- |
| `desc` | string | `""` | What this is, in the operator's words rather than the app's. |
| `default` | string | none | With no default, the app will not start until the value is set. |
| `secret` | bool | `false` | Stored encrypted, never returned by the API or shown in the UI. |

On a secret, `default` is a recipe: kelso generates the secret at load and the
operator never sees or sets it.

| Default | Generates |
| --- | --- |
| `"auto"` | 32 letters and digits, the same as `"{alnum:32}"` |
| `"{alnum:N}"` | N letters and digits (16 if `:N` is left off) |
| `"{hex:N}"` | N lowercase hex digits (16 if `:N` is left off) |
| `"{password:N}"` | N letters, digits and punctuation, no whitespace (16 if `:N` is left off) |

Text outside the braces is kept: `"kelso-{hex:8}"` gives `kelso-3f9a01c2`. A
secret default with no `{…}` is refused at load, since it would be the same on
every install. Exception: `default = ""` is a secret the app can run without;
nothing is generated, the app starts with it empty, and the operator sets it
later (e.g. a token only another service can issue).

```toml
[config]
admin_email = { desc = "Login for the web interface" }
timezone    = { desc = "IANA timezone", default = "UTC" }

[adv_config]
mongo_pass  = { secret = true, default = "auto" }
```

Set them with `kelso config <app> timezone=America/Denver` or on the app's page
in the web UI.

Kelso stores only operator-set values and generated secrets; every other value
is the manifest's default, read afresh, so a reloaded bundle's new default
takes effect.

- `kelso config <app>` and the web UI say where each value comes from: the
  manifest's default, set by you, generated by kelso, or kept while published
  (see `subdomain` below).
- `kelso config <app> NAME=VALUE` stores the value as yours even when it equals
  the default, so it stays when the manifest's changes; the web UI stores only
  values you change.
- `kelso config <app> --unset timezone`, or the unset box in the web UI, puts a
  value back to the manifest's default. A generated secret or a value with no
  default cannot be unset: give a new value instead.
- A value stored by older kelso, which copied every default at load, counts as
  set by you even where it equals the default; unset it to follow the manifest.

A change to a loaded app (config values, volume binds, subdomain, route
assignments) takes effect the next time it starts. While it runs, `kelso ps`
shows its config as `restart`, `kelso config` and the web UI say so, and
`kelso restart <app>` applies it.

### App options

Every app has these, declared or not. They share the config namespace and
always have a default.

| Name | Default | Accepts |
| --- | --- | --- |
| `subdomain` | the app id's last part | A DNS label: letters, digits, `_` and `-`. Routes are published under it. |
| `run_group` | the manifest's `[app] run_group` | One of the six [run groups](#run-groups). |

A manifest may declare `subdomain` in `[config]` or `[adv_config]` to change its
default and description, or leave the default out so the operator must set it.
It is still validated and cannot be a secret. `run_group` is set on `[app]`
instead.

While any route is assigned a gateway provider, kelso keeps the subdomain it
was published under, so a new manifest default does not move published
addresses; once none is assigned, it follows the manifest again. Setting
`subdomain` yourself overrides both. Unsetting a kept subdomain takes the
manifest's at the next start, and the routes move with it if it changed.

```toml
[adv_config]
subdomain = { default = "recipes" }
```

### Run groups

`[app] run_group` says when an app starts among the others. The operator can
move one app with `kelso config <app> run_group=<group>`; until then, a reload
takes the manifest's current value.

| Group | For | |
| --- | --- | --- |
| `always` | kelso-ui | Starts and stops with kelsod; docker brings it back by itself (`unless-stopped`). `kelso up` and `kelso down` leave it alone. |
| `service` | Support services that apps or networking depend on | |
| `network` | Gateways, proxies, tunnels | |
| `early_app` | Apps that must be up before the others | |
| `app` | Everything else. The default | |
| `late_app` | Apps that start after everything else | |

`kelso up` starts them in this order, waiting for each group to be ready;
`kelso down` stops them in reverse. Commands that take several apps use the
same order.

`always`, `service` and `network` are *services*; `early_app`, `app` and
`late_app` are *apps*. Every command means this by the two words:

- `kelso up services` starts only the services, `kelso down apps` stops only
  the apps. With no word, each does everything.
- `kelso ps` leaves services out unless asked (`kelso ps -a`).
- `kelso list services` and `kelso list apps` print each.

`always` is the exception: a service that `kelso up` and `kelso down` leave
alone.

kelsod runs `kelso up` when it starts; `[kelsod] up_at_boot` says how much:
`apps` (everything; the default), `services`, or `none`. An app stopped with
`kelso stop` stays stopped through all of these until `kelso start`.

## `[run.<unit>.routes.<name>]`

Declare a **route** to advertise an HTTP or HTTPS service to Kelso and
your network. Kelso can give it a hostname through a gateway provider.
The route `main` uses the app's bare subdomain. Other routes use
`<name>-<subdomain>`.

To open a service on the host without advertising it through a gateway,
declare a [port](#rununitportsname) instead. This works for HTTP too.
Anyone who can reach the host port connects directly to the app.

| Key | Type | Default | Meaning |
| --- | --- | --- | --- |
| `port` | string | **required** | `"8080"` (kelso picks the host port) or `"8443:8443"` (pinned). Always TCP. |
| `scheme` | `http` \| `https` | `http` | How a reverse proxy should *dial the container*, not what a browser sees. |
| `admin` | bool | `false` | Set to `true` to skip the default gateway provider on first load and the initial Anyone, Local, Normal grant in kelso-gw. The operator can still publish the route explicitly. |
| `desc` | string | `""` | Shown beside the URL. |

```toml
[run.main.routes]
main    = { port = "8443", scheme = "https" }
console = { port = "9443", scheme = "https", admin = true, desc = "Admin console" }
```

Every non-admin route on kelso-gw's sign-in domain starts with one grant:
Anyone, Local, Normal. Normal leaves sign-in to the app. If the
app has no sign-in, anyone on the LAN could use it. Set `admin = true`
for sensitive controls. The gateway records this default once per hostname
and owning app. Changing `admin` later leaves existing assignments and
grants in place.

Pin a host port only when something outside kelso already expects it (a TV that
expects `:8096`, an app that advertises its own port); otherwise let kelso
allocate and avoid collisions.

The operator, not the manifest, picks which gateway providers publish a route.
A route can go through several at once, e.g. Pangolin for the internet and
Nginx Proxy Manager for the LAN:

```sh
kelso config immich route.main=pangolin,npm
```

The first listed is the primary: `${routes.<name>}` and `${klso.domain}`
resolve to its domain. Remove it and the next becomes primary.
`route.main=none` publishes the route nowhere; `none` cannot be combined with
other providers.

## `[run.<unit>.ports.<name>]`

Declare a **port** for direct TCP or UDP access by host address and port
number. A port gets no gateway hostname. Gateway grants, sign-in and pause
controls do not protect it. Use the app's own authentication or network
restrictions if access should be limited.
Route and port names share one namespace in an app.

| Key | Type | Default | Meaning |
| --- | --- | --- | --- |
| `port` | string | **required** | `"3478"` (kelso picks the host port) or `"3478:3478"` (pinned), TCP unless it ends in `/udp`. |
| `type` | string | none | What speaks on the port. Only `"prometheus"`, on a TCP port. |
| `desc` | string | `""` | Shown beside the port. |

```toml
[run.main.ports]
web     = { port = "8080", desc = "Direct HTTP access" }
stun    = { port = "3478:3478/udp" }
metrics = { port = "9090", type = "prometheus" }
```

An app has at most one `prometheus` port, published on the host's loopback
address only: only kelsod reads it. While the app runs, kelsod reads `/metrics`
every five minutes and records each counter and gauge as
`app/<app_id>/<name>{<labels>}`: a gauge as read, a counter as its rate per
second. At most 500 series per read; redirects are not followed.

## `[commands.<name>]`

Operations the app declares for itself (a backup, a reindex, a password reset),
runnable from the CLI or as a button in the web UI.

The Run button and `kelso cmd` run the command's string in its unit's `shell`,
with the operator's arguments appended as typed. `kelso shell` prints a unit's
commands before opening its shell; the web UI's shell lists them under
Commands, and clicking one pastes it into the shell.

| Key | Type | Default | Meaning |
| --- | --- | --- | --- |
| `cmd` | string | **required** | Run by the unit's `shell`, with any operator arguments appended as typed. |
| `run_unit` | identifier | `"main"` | Which container to run it in. Must exist in `[run]`. |
| `desc` | string | `""` | Shown in `kelso cmd <app>` and in the UI. |

After 5 minutes kelso stops monitoring a command and logging its output: it
notes the detach at the end of the run log and records the run as `detached`.
The command keeps running in its container until it finishes. For those first 5
minutes a running command holds its app's lock, so stopping or reloading the
app waits for it.

```toml
[commands.backup]
cmd      = "mealie-cli backup create"
desc     = "Write a backup into the data volume"

[commands.psql]
cmd      = "psql -U postgres"
run_unit = "database"
desc     = "Open a database shell"
```

## `[sign_in.<route>]`

For an app everyone uses the same way, declare a route and stop there.
An operator can require a gateway sign-in even if the app has no accounts.

When an app needs more, keep the facts for one route together. `<route>`
is the name in `[run.<unit>.routes]`. A route can use either direction or both.

- **The gateway vouches for a visitor.** Use `kind = "header"` for an app
  that accepts an account name from a trusted gateway. Use `kind = "session"`
  when a command has to sign the browser in to the app.
- **The app vouches for a client.** A phone or TV can sign in directly to
  the app. Describe its discovery and login paths and, where supported,
  the app's token check here. These work without `kind`.

The operator decides who may reach the route. The bundle describes how
the app works on any host.

| Key | Type | Default | Meaning |
| --- | --- | --- | --- |
| `kind` | string | none | `header`: the app trusts a header naming the account. `session`: a command starts an app session. Without it, the section holds `open_paths`, `login_paths` and `check` and nothing else. |
| `user_header` | string | **required** for `header` | The request header the app reads the account's name from. |
| `headers` | table | `{}` | `header` only. Headers sent on every signed-in request. Values may reference config, secrets included: `"${proxy_secret}"`. |
| `entry_path` | string | none | `header` only. Where a browser is sent right after its host cookie is linked, for an app that reads its sign-in on one page only. `${return_path}` is the path the visitor asked for. |
| `commands` | table | none | `[sign_in.<route>.commands]` names `[commands]` entries used by sign-in: `session` (**required** for `session`) starts and ends app sessions; `accounts` (optional for `header` or `session`) prints one account name per line on stdout. |
| `open_paths` | list | `[]` | Paths a gateway passes to the app without asking anyone to sign in, such as `"/api/"`. With either kind, or none. |
| `login_paths` | list | `[]` | The app's own sign-in paths, such as `"/users/authenticatebyname"`. Open like `open_paths`, and a gateway counts each request to them as a sign-in attempt. With either kind, or none. |
| `check` | table | none | Where the app says whether a client's own token is real; see [below](#check). With either kind, or none. |

Without a `kind`, any other key is refused, and so is a section with none of
`kind`, `open_paths`, `login_paths` and `check`.

```toml
[adv_config]
proxy_secret = { secret = true, default = "auto" }

[run.main.env]
REVERSE_PROXY_AUTH_SECRET = "${proxy_secret}"

[sign_in.main]
kind        = "header"
user_header = "X-Forwarded-User"
headers     = { X-Mealie-Reverse-Proxy-Secret = "${proxy_secret}" }
entry_path  = "/login?redirect=${return_path}"
```

With `header`, the app must not trust `user_header` from just anyone.
Its own host port stays reachable on the network, so it must require something
only the gateway sends: a secret header, as above, or a check on the sender's
address.

`kelso sign-in test <app> <account>` prints the headers a gateway would send
for that account, secret values hidden, and refuses if a config they reference
is unset. It sends no request. An app that signs visitors in on several routes
needs `--route <name>`.

With `session`, a gateway asks kelso to run `commands.session` each time it links
a browser to the app, and again when the visitor signs out. The command runs in
its `run_unit`, which must be running.

- **Input:** one JSON request on stdin. `do` is `start` or `end`, with `app`,
  `route`, `app_session_id`, and for `start` also `app_account`, `origin` (`https://<host>`) and
  `accepts`.
- **Output:** one JSON result on stdout, exit 0, within 15 seconds. A `start`
  prints what the browser needs, such as
  `{"local_storage": {"key": "value"}, "session": true}`, and starts a new app
  session or replaces the one with that `app_session_id`; an `end` ends it and
  prints `{}`.
- **Failure:** exit non-zero; the last line of stderr says why. That line
  reaches the gateway's log, so keep tokens and passwords out of it.
- kelso never logs what the command prints, and `kelso sign-in test` does not
  run it. [The sign-in protocol](sign-in.md) defines the request and result.

With `commands.accounts` (on either `header` or `session`), a gateway can ask
kelso for the app's current accounts on demand. The command takes no stdin and
prints one account name per line on stdout, exit 0, within 15 seconds.

```toml
[commands.sign-in]
cmd = "python3 /app/sign_in.py"

[commands.accounts]
cmd = "python3 /app/sign_in.py --list"

[sign_in.main]
kind = "session"

[sign_in.main.commands]
session  = "sign-in"
accounts = "accounts"
```

`open_paths` is for what cannot follow a browser to a sign-in page: an API a
phone or TV app reaches with its own tokens, or `/.well-known/` files another
server fetches. `login_paths` is for where such an app signs in to the app
itself, with a password or a code.

These rules hold for both lists:

- Each is a path prefix on whole segments: `"/api"` and `"/api/"` both cover
  `/api` and `/api/recipes`, never `/apiary`.
- A `*` stands for one whole segment, whatever it holds:
  `"/items/*/images"` covers `/items/42/images` and `/items/42/images/primary`,
  never `/items/images` or `/items/a/b/images`. There may be several, as in
  `"/images/*/user/*/count"`, never as the first or last part and never
  inside a segment.
- Lower-case letters, digits, `-`, `.`, `_`, `~` and `/` only, with no `//`
  and no `.` or `..` segments. A gateway matches a request's path in lower
  case, so an upper-case letter here is an error: on an app that tells `/API`
  from `/api`, opening `/api` also opens `/API`. `"/"` is refused; to open the
  whole app, the operator turns its sign-in off in the gateway.
- The paths go on the access card at caution level: anyone who can reach the
  gateway can reach them.
- A request on an open path from a visitor the gateway has not signed in
  arrives with no account headers and no cookies: the app must authenticate it
  itself, e.g. by a token in `Authorization`. A browser already signed in
  through the gateway stays signed in there.
- `/.well-known/` alone is not enough for CalDAV or CardDAV:
  `/.well-known/caldav` redirects to the DAV root, which must be open too. See
  [the sign-in protocol](sign-in.md#paths-kelso-gw-leaves-open) for how
  kelso-gw reads a request's path.
- With the app's sign-in off in the gateway, every path is open anyway.
- A path in both lists is a login path.

A gateway cannot see whether a sign-in worked, so it counts every request to a
login path from a visitor it has not signed in against that visitor's address.
Over the limit the answer is `429` with no body, and the app never sees the
request. kelso-gw allows 20 a minute per address, which visitors behind one
address share. Requests from the internet also count toward the app's lockdown. See
[the sign-in protocol](sign-in.md#paths-kelso-gw-leaves-open).

The app never says where a visitor may come from. Which apps the internet
reaches, and whether their open and login paths are open to it, is the gateway
operator's choice.

An app the gateway cannot sign anyone in to can still have open and login paths
(`[sign_in.<route>]` with `open_paths` or `login_paths` alone). Immich's
phone app finds its server by `/.well-known/immich`, then talks to `/api/`, and
cannot answer a gateway's sign-in page:

```toml
[sign_in.main]
open_paths  = ["/api/", "/.well-known/immich"]
login_paths = ["/api/auth/login", "/api/shared-links/login"]
```

### `check`

A phone or TV app that signed in to the app itself, on a login path, carries
the app's own token from then on. `[sign_in.<route>.check]` says where that
token travels and where the app can be asked about it, so a gateway lets such
a client through on every path without its own sign-in.

| Key | Type | Default | Meaning |
| --- | --- | --- | --- |
| `path` | string | **required** | A path of this route that answers a `GET` with 2xx for a real token and `401` or `403` for any other, such as `"/Users/Me"`. Plain ASCII starting with one `/`, with no `//`, `#` or spaces. |
| `headers` | list | `[]` | Request headers a client's token arrives in. Letters, digits and `-`. Never `Cookie` or `Host`, nor a header this section has the gateway send. |
| `query` | list | `[]` | Query parameters a client's token arrives in. Letters, digits, `.`, `_` and `-`. |

At least one of `headers` and `query` is needed.

```toml
[sign_in.main.check]
path    = "/Users/Me"
headers = ["Authorization", "X-Emby-Authorization", "X-Emby-Token"]
query   = ["api_key"]
```

- A gateway sends `GET <path>` to the route with every one of these a request
  carries, and nothing else of the request. So list each
  place a client may put its token: one that sends a header without a token
  and the token elsewhere is still answered rightly. kelso-gw remembers a yes
  for five minutes and a no for thirty seconds, by a hash, in memory only.
- A request the app said yes to reaches the app with no cookies and no
  account headers, as on an open path. A no is answered `401`; any other answer from
  `path` is a `502`.
- The gateway only keeps strangers out. The app still checks its token on
  every request, so one revoked a minute ago is refused there.
- kelso-gw counts each token the app refuses, or cannot answer about, like a
  request to a login path, and stops asking for an address or app over its
  limit. A token the app accepts is never counted. It offers the check to
  visitors who get the route's open paths: the LAN, and the internet when the
  operator has opened those to it.
- It goes on the access card at caution level.

## `[cron.<name>]`

Runs one of the app's `[commands]` on a schedule.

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

- kelsod checks every five minutes and runs what is due, one job at a time: a
  schedule is best effort to within a few minutes, and a long job delays the
  ones after it.
- A job whose unit is not running is skipped and stays due until it is.
- After kelsod was down through several scheduled times, the job runs once. A
  job that has never run counts from when its app was loaded.
- Each run is recorded on the Activity and Cron pages, with its output and
  whether it exited 0.
- Keep jobs short (~1 minute). Like any command, one past 5 minutes is
  detached from. Long work belongs in a background process in the app, which
  cron can kick off.

`kelso cron` lists what is next; `kelso cron tick` runs what is due now.
`kelso cron disable APP JOB` stops a job running on schedule until
`kelso cron enable APP JOB`, after which it waits for its next time rather than
catching up. To run one now: `kelso cmd APP COMMAND`. Kelso's own jobs take a
name alone (`kelso cron disable image-check`) and run now with
`kelso system cmd image-check`. kelso-ui's Cron page does the same.

## Substitution in `env`

`${…}` in `[run.<unit>.env]` is resolved at load time against one flat
keyspace. A reference to something that does not exist is an error, not an
empty string.

- `${<config key>}`: anything from `[config]` or `[adv_config]`, and the app
  options.
- `${routes.<name>}`: the full public URL of a declared route, through its
  primary (first-listed) provider. A route published nowhere gives its address
  on the host, as the start receipt prints it.
- `${klso.…}`: the app's own resolved values:

  | Key | Resolves to |
  | --- | --- |
  | `${klso.domain}` | `<subdomain>.<domain>` of the `main` route's primary provider, e.g. `recipes.example.com`; `<subdomain>.kelso.localhost` while unassigned |
  | `${klso.kelso_id}` | This kelso's id: 16 hex digits, the same for every app and across reloads. Kept in kelsodb, so it comes back with `kelso restore` from that host's backups |
  | `${klso.version}` | The version of kelso itself, e.g. `0.6`. Not the app's: that is `KLSO_VERSION`, below |
  | `${klso.channel}` | The branch or tag kelso was installed from, e.g. `latest`, `main` or `v0.6`. Empty when kelso was not installed from a git repository |
  | `${klso.commit}` | The full id of the commit kelso was installed at. Empty likewise |
  | `${klso.source}` | The URL of the repository kelso was installed from, e.g. `https://github.com/nepthar/kelso`. Empty likewise |
  | `${klso.volumes}` | This unit's volumes as `name:/path/in/container`, comma-separated |
  | `${klso.routes}` | This unit's routes as `name:container_port`, comma-separated |
  | `${klso.ports}` | This unit's ports as `name:container_port`, comma-separated |
  | `${klso.cmd}` | This unit's `cmd`, joined with spaces |

These are substitutions, not environment variables: a container sees one only
when its `[run.<unit>.env]` maps it to a name, e.g.
`KLSO_DOMAIN = "${klso.domain}"`. Every unit gets only `KLSO_ID`,
`KLSO_VERSION` (the app's own version, from its manifest) and `KLSO_RUN_UNIT`
without asking.

A container keeps the values it was started with. After `kelso system update`,
a running app still has the old `${klso.version}`, `${klso.channel}`,
`${klso.commit}` and `${klso.source}` until its next start, and from then on the
new ones, whether or not the app itself was updated.

```toml
[run.main.env]
# Jellyfin advertises this address to clients on the network.
JELLYFIN_PublishedServerUrl = "${routes.main}"
DB_PASSWORD                 = "${mongo_pass}"
```

## Healthchecks

A unit's `healthcheck` is a command docker runs in the container; exit 0 means
healthy. Kelso adds the timing: every 5 seconds for the first 2 minutes after a
start (so `kelso up` hears quickly), then every 60 seconds. Kelso never runs the
check; it reads what docker last recorded.

```toml
[run.db]
image       = "docker.io/mongo:8.0.11"
healthcheck = ["mongosh", "--quiet", "--eval", "db.adminCommand('ping')"]

[run.main]
image       = "nginx:alpine"
healthcheck = "wget -q -O /dev/null http://127.0.0.1:8080/ || exit 1"
```

Leave it out when the image already has one (`docker image inspect --format
'{{json .Config.Healthcheck}}' <image>` shows it); that one applies as written.

## Free-form docker options

`[run.<unit>.compose]` is copied verbatim into that unit's compose service, for
what kelso does not model:

```toml
[run.main.compose]
shm_size = "64m"

[run.main.compose.ulimits.nofile]
soft = 10032
hard = 10032
```

**Keys kelso generates are refused:** `image`, `volumes`, `ports`, `labels`,
`environment`, `command`, `hostname`, `restart`, `network_mode`,
`healthcheck`, `mem_limit`, `cpus`, and `dns` and `networks` (kproxy needs
them). Use the manifest fields instead.

**Keys kelso does not recognise are announced.** An allowlist covers options
that shape how a container runs without reaching outside it (`depends_on`,
`shm_size`, `user`, `ulimits`, `read_only`, `cap_drop` and friends). Anything else is a
DANGER item on the app's access card, shown on load, in
`kelso status <app> --all`, and in the web UI:

```
[DANGER]   Host access  main: privileged = true (docker option kelso doesn't check)
```

`kelso load` then asks before going on, unless the card matches the loaded
copy's; `--human-yes` answers for the operator. Nothing is refused
(`privileged = true` can be legitimate), but kelso cannot know what an
arbitrary key does, so it shows the operator exactly what was asked for. A
misspelled key is listed too, and compose then refuses to start the app with
its own error. See [demo-danger](../demo-apps/net.klso.demo-danger.klso.md).

## A bundle in one file

A bundle can be one `<app_id>.klso.md` markdown file instead of a folder, with
the manifest and any scripts in fenced code blocks tagged with their path:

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

`:+x` marks the extracted file executable, as a script run as a container
command needs. See [demo-markdown](../demo-apps/net.klso.demo-markdown.klso.md).

## Checking your work

```bash
kelso check <path>       # everything wrong with a bundle, without loading it
kelso status <app> --all # what the manifest declares, resolved
kelso load <app>         # parse errors, one list, with the key that caused each
```

`kelso check` reads a bundle folder or `.klso.md` file and lists its problems
together: a manifest kelso would refuse, an `app` volume whose files are
missing, a link that loading would refuse, a start script missing or not
executable. It exits 1 when there are any. Warnings are guesses and exit 0: an
image with no version, a server that seems to listen on loopback, a route on a
port nothing in the bundle mentions. `--json` prints both lists as
`{subject, message}` records.

`kelso status APP` on an unloaded app reads the manifest it *would* load from:
the fastest way to see whether an edit did what you meant.
