---
type: grilling
status: closed
claimed_by: claude-session
blocked_by:
  - 08-the-gateways-proxy-and-shape.md
---

# How the gateway plugs into kelso

## Question

How does kelso hand routes to the gateway, and what does the gateway take
over on the host?

- The route provider kind: what `register_route` and its removal do (the
  2026-11-28 plan was one route file per route in the app's volume).
- Ports 80 and 443 on the host, and what happens to the mDNS default, which
  points `.local` names at host ports with no proxy.
- Routes of a `restrict`-mode app, which are published on its kproxy.
- Whether the gateway is the default provider once loaded.
- `${klso.domain}` is single-valued and apps assume `https://`; what a route
  with both a `.local` name and a real domain gives the app.

## Raised before grilling

- From [How the gateway signs a visitor into an app](05-how-the-gateway-signs-a-visitor-into-an-app.md):
  an app whose access is not open must be reachable only through the
  gateway: not by its `.local` name, its host port or any other way. Kelso
  refuses that state rather than warning. Unauthenticated paths still go
  through the gateway.
- From [Which apps prove the first slice](06-which-apps-prove-the-first-slice.md):
  the gateway must receive an app's `auto` secret, such as Mealie's proxy
  secret. The operator is sure it can be built; how is open.
- From [The manifest's account interface](07-the-manifests-account-interface.md):
  the gateway receives every secret `[sign_in]` references (`headers`
  values, credential passwords), not only `auto` ones. Access is `[app]
  access`, overridden with `kelso config <app> access=`.
- From [The gateway's proxy and shape](08-the-gateways-proxy-and-shape.md):
  the gateway is a route provider; kelso pushes to the gateway
  service, which alone writes Traefik's route files. Traefik is the
  `proxy` run unit and owns host ports 80 and 443. Only non-`open` apps'
  routes go through ForwardAuth; the rest are a plain LAN proxy.

## Resolution

Decided with the operator, 2026-12-07.

- **A new provider kind, `gateway`, that writes files.** Kelso writes one
  readable file per app, `apps/<app-id>.toml`, into a volume of the gateway
  app. It holds the app's access, its `[sign_in]` table, its routes (route
  name, subdomain, provider domain, host port, scheme) and the refs of the
  secrets `[sign_in]` uses, never their values. Kelso rewrites it on start
  (`register_route`), on `kelso config <app> access=` and when a route's
  assignment changes, and deletes it on unregister and purge. `route_owners`
  is the union of the files. Kelso is the only writer of that folder; `main`
  watches it and stays the only writer of Traefik's config. This is a new way
  for kelso to talk to an app, accepted because it needs no port, no secret,
  and works while the gateway is stopped.
- **Secrets come from kelsod, held in memory only.** Kelso never writes an
  app's secrets to disk today, and the gateway does not change that. The
  channel is left to "How the gateway runs an app's account commands", which
  now covers secrets too. Kelsod gives the gateway only the secrets an app's
  `[sign_in]` references. The gateway's access card says it reads other
  apps' sign-in secrets.
- **A route on a gateway provider is reachable only through the gateway.**
  Its host port binds on `127.0.0.1` instead of `route_address`; a
  `restrict` app's kproxy binds there too, and otherwise kproxy needs nothing
  new. The `proxy` unit runs with `network_mode = "host"`, owns host ports 80
  and 443, and reaches each app at `127.0.0.1:<host port>`. This holds for
  `open` apps as well, so there is one rule. Docker networks were weighed: a
  shared one lets apps reach each other, and one per app means changing
  Traefik's compose or connecting networks at runtime.
- **One provider entry per domain.** `.local` and a real domain are two
  entries of kind `gateway` pointing at the same gateway (`domain = "local"`
  and `domain = "home.example.com"`), and a route lists both
  (`route.main=home,lan`). The primary entry decides `${klso.domain}` and
  `${routes.<name>}`. The route's scheme comes from the provider: `http` for
  `local`, `https` otherwise, replacing today's hard-coded `https`. An app
  that builds absolute URLs gets them right only on its primary name. No
  `${klso.url}`.
- **The gateway is never the default on its own.** Loading it changes nothing
  in `config.toml`. Its post-load message, and its admin page until done,
  name the commands to add the provider entries, set
  `default_route_provider`, and reassign routes of apps already loaded.
- **mDNS is untouched in the slice.** kelsod keeps announcing; a route on the
  gateway's `local` entry simply has no port in its URL. The gateway taking
  over `.local` names is out of scope.
- **Kelso refuses**, each time naming the fixing command:
  - starting an app whose access is not `open` while a route of it is on a
    non-gateway provider (`kelso config <app> route.<name>=<gateway tag>`);
  - starting an app whose access is not `open` with no gateway provider
    configured (the command to add one);
  - assigning a route to a gateway provider whose app is not loaded
    (`kelso load <gateway>`).
  A gateway that is loaded but stopped is not refused: the app's file is
  written and served once it starts.

## Revised (2026-12-07)

- **`RouteProvider` renamed/extended to `GatewayProvider`.** Providers gain
  optional sign-in hooks (`register_route` may receive the app's `[sign_in]`
  metadata and bundle path); Cloudflare, NPM, Pangolin and `noop` simply ignore
  them. Bare kelso stays fully decoupled.
- **No `access` in kelso core, no loopback bind override, no provider-mixing
  refusals.** `kelso-gw` is just another route provider: apps keep their normal
  `<route_address>:<host_port>` binding (reachable by Traefik at
  `<route_address>:<host_port>`, or `host.docker.internal:<port>` when
  `route_address` is loopback on Docker Desktop), and an app can be assigned to
  `kelso-gw` alongside other providers. Locking an app's ports off the LAN is a
  separate future kelso feature (see `docs/roadmap.md`).
- **`apps/` lives in a `temp` volume, not `data`.** Kelso writes
  `apps/<app-id>.toml` (plus `apps/<app-id>.handoff.html` in Slice 2) into a
  `temp` volume of `kelso-gw` on route registration / start and deletes it on
  unregister / purge, so `kelso restore kelso-gw` never overwrites live routes
  with stale backup data. Kelso re-syncs `apps/` for running gateway-routed
  apps when `kelso-gw` starts. Config changes still apply on next start
  (kelso's existing invariant), not mid-run.
- **Only refusal kept:** assigning a route to a `gateway` provider whose
  `kelso-gw` app is not loaded (`kelso load kelso-gw`).
- **mDNS:** kelsod keeps announcing as today, plus announces **`auth.local`**
  while `kelso-gw` is running with a `local` provider entry (single-label
  `.local`, since mDNS does not support wildcard subdomains).
