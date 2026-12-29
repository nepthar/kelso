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

The interface reads kelso state over kelsod's admin socket and renders it
server-side: no polling, no client framework, no build step. `ui/` is the
application. `start.sh` runs `uv sync` into a `temp` volume at `/venv` (it
survives container recreate; uv rebuilds it if the image's Python changes),
writes a self-signed certificate if there isn't one, then serves https with
uvicorn.

| Path | What it is |
|---|---|
| `start.sh` | Container entrypoint: `uv sync`, certificate, then uvicorn |
| `server.py` | Assembles the app: front door, feature routers, static files |
| `frontdoor.py` | Rate limits, the origin check, the session gate, security headers |
| `presentation.py` | Shared Jinja setup and versioned static files |
| `web.py` | Page rendering, redirects and form fields |
| `pages/` | One router per feature: its pages, form posts and JSON |
| `status.py` | What the sidebar's foot says: apps running, apps needing attention, host usage |
| `templates/` | All markup. `frame.html` fills the shared `layout.html` with the console sidebar and notices, `solo.html` a page without them, `macros.html` the components |
| `static/kelso.css` | How pages are laid out; no colors of its own |
| `static/skin.css` | The look: type, borders and color, from the theme's tokens |
| `static/icons/` | Original artwork: what an app with no icon of its own is shown as |
| `static/themes/` | The color tokens, light and dark, and nothing else |
| `tomlview.py` | A manifest's TOML set out again for reading, as lines of tokens the Manifest card draws |
| `settings.py` | The theme, kept in the `settings` volume, and the racing stripes' colors |
| `static/ui.css` | Styles specific to the console |
| `static/js/` | One browser module per behaviour, loaded by the pages that need it |
| `static/vendor/` | Third-party browser code, pinned and served from here |
| `icons.py` | The icon paths the templates draw: the sidebar's line icons, and Material Design's for buttons |
| `api.py` | Client for kelsod (unix socket or TCP) |
| `auth.py` | The password, the signed session cookie |
| `tls.py` | The self-signed certificate, written once |
| `pyproject.toml` / `uv.lock` | Dependencies, frozen for `uv sync --frozen` |
| `../tests/` | pytest against a fake kelsod; not shipped in the container |

## Setup

It needs `kelsod` running on the host. Its manifest asks for a `kelso.admin`
connection, so kelso mounts the admin socket and tells the app where it is:

```
kelso config kelso-ui admin_pass=-
kelso start kelso-ui
```

On Docker Desktop on macOS a bind-mounted unix socket is visible in the
container but unusable. Set `port = N` under `[kelsod]` in `config.toml`,
restart kelsod, and point the app at it over TCP (Docker Desktop reaches the
host's loopback, so kelsod stays off the network). The manifest's `restrict`
network reaches only `pythonhosted.org`, so open it too:

```
kelso config kelso-ui api_address=host.docker.internal:N
kelso config kelso-ui network.mode=open
kelso reload kelso-ui
```

App icons come from kelsod (`GET /apps/<app>/icon`), which asks each app on
its own host port; this app reaches nothing but kelsod and its packages.

## Signing in

One password, no accounts: the `admin_pass` config value. Pass it to `kelso
start` the first time as above; to change it, set it and reload:

```
kelso config kelso-ui admin_pass=-
kelso reload kelso-ui
```

The app will not start without one. Signing in mints a cookie good for seven
days, signed with a key derived from the password. Nothing about a session is
stored server-side, so resetting the password is the only way to sign every
browser out. The password cannot be changed from inside the UI, on purpose.

## Rate limiting

Two fixed-window buckets. A window opens on the first request after an idle
gap; requests beyond the limit are refused for the rest of the window.

| Bucket | Allowed | Window | Applies to |
|---|---|---|---|
| general | 10 | 1 second | everything |
| auth | 10 | 1 hour | `POST /login`, on top of the general one |

A cold page load is four requests in the same millisecond. Ten sign-ins an
hour is 240 a day.

Exempt: `/static` and `/stripes.css` (a refused stylesheet would just look
broken) and app icons (`/icons/`, one per app at once).

The budget is for the whole app, not per client, since behind a reverse proxy
every request comes from the proxy's address. So anyone who can reach this app
can halt it, and anyone who can reach the sign-in form can spend the hour's
attempts: the accepted trade for a LAN interface. Issued sessions are
unaffected, and `kelso reload kelso-ui` clears both counts. A refusal does not
move the window, so service resumes when the flooding stops.

Over the limit, a browser gets a page saying so and the job dialog's `fetch`
gets the same sentence as JSON, both with `Retry-After`. The `Accept` header
decides which, not the method (the sign-in form is a POST too).

## Trust

Anything that can open the admin socket can run every verb the API exposes,
so this app is exactly as privileged as `kelsod`, and the one app that should be bound
to it. It serves TLS itself, so the
password is never in the clear, even between a reverse proxy and the
container.

Everything a page needs comes from this server, since kelso may run with no
internet. The Content-Security-Policy allows scripts and styles only from this
server, never inline. Nothing may frame a page, and a page frames nothing: a
link to an app opens a new tab.

The session cookie is `SameSite=Lax`, but kelso publishes every app on a
sibling subdomain, which counts as the same site. So every request that
changes something is checked against its `Origin` header (or `Referer`) and
refused with a 403 unless it names this server. A proxy that rewrites `Host`
must pass `X-Forwarded-Host`.

The certificate is self-signed and written into the `tls` data volume on first
start, so a browser warns once and the fingerprint holds across restarts.
Removing the volume regenerates it on the next start. The route declares
`scheme = "https"`, which tells a proxy to dial the container over TLS;
nginx-proxy-manager and kelso-gw accept a self-signed upstream as is; a
proxy that checks upstream certificates must be told to skip that check.
