# Kelso UI

The kelso web interface: an ordinary admin console of server-rendered pages.
A sidebar lists the sections, each page has a header bar with its title and
its verbs, and the content is cards. How it looks is in
[`visual-direction.md`](visual-direction.md).

| Kelso | In the interface |
|---|---|
| Loaded apps | **Apps**: every app with its status; an app's own page has its configuration, network, ports, commands, volumes and run units |
| An unloaded app | In **Repos**, with its data kept |
| Repos, Routes, Volumes, Backups, Cron | A section each, under **Manage**; Cron's Kelso tab is kelsod's own schedule. Any scheduled job can be disabled or enabled there; an app's job runs now from its command on the app's page |
| `kelso cleanup` | **Cleanup**, under **Host** |
| The host's CPU, memory and disks | **Overview**, under **Host**, and three bars at the sidebar's foot |
| What kelso did | **Activity** |
| What an app printed | **Logs**, and the Logs button on an app's page |
| The host shell | **Shell**; a container's shell is the Shell button on its app's page |
| A job | A dialog over the page that started it |
| kelsod reachable | The square beside the kelso version in the sidebar |
| Which machine this is | The host's name, and the racing stripes in the sidebar's corner, colored from the kelso id |
| Apps needing attention | A yellow count on the Apps row |

The interface reads kelso state over the admin socket that
`kelsod` publishes and renders it server-side — no polling, no client
framework, no build step. The `ui/` directory is the application. `start.sh`
runs `uv sync` into a `temp` volume at `/venv`, writes a self-signed
certificate if there isn't one, then serves https with uvicorn. The venv
survives container recreate; uv rebuilds it if the image Python no longer
matches.

| Path | What it is |
|---|---|
| `start.sh` | Container entrypoint: `uv sync`, certificate, then uvicorn |
| `server.py` | Assembles the app: front door, feature routers, static files |
| `frontdoor.py` | Rate limits, the origin check, the session gate, security headers |
| `web.py` | Rendering: the Jinja environment, `Page`, redirects, form fields |
| `pages/` | One router per feature: its pages, form posts and JSON |
| `status.py` | What the sidebar's foot says: apps running, apps needing attention, host usage |
| `templates/` | All markup. `frame.html` is the sidebar and header every page shares, `solo.html` a page without them, `macros.html` the components |
| `static/kelso.css` | How pages are laid out; no colors of its own |
| `static/skin.css` | The look: type, borders and color, from the theme's tokens |
| `static/icons/` | Original artwork: what an app with no icon of its own is shown as |
| `static/themes/` | The color tokens, light and dark, and nothing else |
| `tomlview.py` | A manifest's TOML set out again for reading, as lines of tokens the Manifest card draws |
| `settings.py` | The theme, kept in the `settings` volume, and the racing stripes' colors |
| `static/js/` | One script per behaviour, loaded by the pages that need it |
| `static/vendor/` | Third-party browser code, pinned and served from here |
| `icons.py` | The icon paths the templates draw: the sidebar's line icons, and Material Design's for buttons |
| `api.py` | Client for kelsod (unix socket or TCP) |
| `auth.py` | The password, the signed session cookie |
| `tls.py` | The self-signed certificate, written once |
| `pyproject.toml` / `uv.lock` | Dependencies, frozen for `uv sync --frozen` |
| `../tests/` | pytest against a fake kelsod; not shipped in the container |

## Setup

It needs `kelsod` running on the host. Its manifest asks for a `kelso.admin`
connection, so kelso mounts the admin socket in and tells the app where it is;
there is nothing to bind:

```
kelso config kelso-ui admin_pass=-
kelso start kelso-ui
```

On a host whose bind mounts cannot carry a unix socket — Docker Desktop on
macOS, where the socket is visible in the container and unusable — set
`port = N` under `[kelsod]` in `config.toml`, restart kelsod, and point the
app at it over TCP instead. Docker Desktop
reaches the host's loopback, so kelsod stays off the network. The app's
manifest says `restrict`, which reaches only `pythonhosted.org` for its
packages, so open its network too:

```
kelso config kelso-ui api_address=host.docker.internal:N
kelso config kelso-ui network.mode=open
kelso reload kelso-ui
```

App icons come from kelsod (`GET /apps/<app>/icon`), which asks each app on
its own host port; this app reaches nothing but kelsod and its packages.

## Signing in

One password, no accounts. It is the `admin_pass` config value, so it is set
and reset the way every other kelso secret is. The first time, pass it to
`kelso start` as above. To change it later, set it and reload, which restarts
the app with the new value:

```
kelso config kelso-ui admin_pass=-
kelso reload kelso-ui
```

The app will not start until it has one. Signing in mints a cookie signed
with a key derived from the password and good for seven days, which means
resetting the password signs every browser out — and is the only way to,
since nothing about a session is stored server-side. There is nowhere to
change the password from inside the UI, on purpose: the shell you administer
kelso from is the one place that can.

## Rate limiting

Two fixed-window buckets. A window opens on the first request after an idle
gap; what fits in it, fits, and the rest of that window is refused.

| Bucket | Allowed | Window | Applies to |
|---|---|---|---|
| general | 10 | 1 second | everything |
| auth | 10 | 1 hour | `POST /login`, on top of the general one |

Ten a second absorbs a burst — a cold page load is four requests in the same
millisecond — while capping the sustained rate. Ten an hour is 240 sign-in
attempts a day, which is not a dictionary attack. A sign-in spends from both,
so a flood exhausts itself against the per-second budget before it can eat far
into the hour's guesses.

`/static` and `/stripes.css` are outside both: a refused stylesheet renders a
page that looks broken rather than one that says it is limited. So are app
icons (`/icons/`), which a page asks for one per app at once.

One budget for the whole app, not one per client: behind a reverse proxy every
request arrives from the proxy's address, so per-client counting would be
counting one client. That means anyone who can reach this app can bring it to
a halt, and anyone who can reach the sign-in form can spend the hour's
attempts — the accepted trade for a LAN interface. Sessions already issued are
unaffected, and `kelso reload kelso-ui` clears both counts. A refusal does
not move the window, so service resumes when the flooding stops rather than
staying shut.

Over the limit, a browser gets a page saying so and the job dialog's `fetch`
gets the same sentence as JSON, both with an honest `Retry-After`. Which one
you get is decided by the `Accept` header, not the method — the sign-in form
is a POST too.

## Trust

Anything that can open the admin socket can run every verb the API exposes, so
this app is exactly as privileged as `kelsod` is. It is the one app that
should be bound to it, which is why it serves TLS itself rather than trusting
whatever is in front of it — the password is never on the wire in the clear,
even between a reverse proxy and this container.

Everything a page needs comes from this server, since kelso may run on a
network with no internet at all. The Content-Security-Policy says as much:
scripts and styles only from this server, never inline. A script that got into
a page some other way would not run. Nothing may frame a page, and a page
frames nothing: a link to an app opens it in a tab of its own.

The session cookie is `SameSite=Lax`, which stops other *sites* from sending
it, but kelso publishes every app on a subdomain beside this one and sibling
subdomains count as the same site. So every request that changes something is
also checked against its `Origin` header (or `Referer`), and refused with a 403
unless it names this server. A proxy that rewrites `Host` is fine as long as it
passes `X-Forwarded-Host`.

The certificate is self-signed and written into the `tls` data volume on first
start, so a browser warns once and the fingerprint holds across restarts. The
route declares `scheme = "https"`, which is what tells a proxy to dial the
container over TLS; nginx-proxy-manager accepts a self-signed upstream as it
is, and a Traefik-backed provider needs its `serversTransport` set to skip
verification. Removing the volume regenerates the pair on the next start.
