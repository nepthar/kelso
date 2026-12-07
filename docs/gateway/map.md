# Gateway map

A wayfinder map: the index of decisions on the way to the gateway's first
slice. It gists each decision and links the ticket that holds the detail. Open
tickets are not listed here; they are the files in [tickets/](tickets/) whose
`status` is `open`.

## Destination

Nothing is left to decide before building this first slice: a kelso host with
`kelso-gw` loaded as a `GatewayProvider`, where the operator puts passcodes on
an app (Mealie at the `header` level, or any app via `pass_through`) and a
visitor who types one lands in the app as a mapped app account, or at the app's
own login. Failed sign-in attempts are limited. The same app is the LAN proxy
and optional DNS-01 TLS terminator. Bare kelso and bundles remain completely
decoupled and runnable without `kelso-gw`.

Domain accounts and the `session` / `handoff` command hooks (Jellyfin) are
designed to the same depth and built in Slice 2.

## Notes

**Working here.** This map is planning: a ticket resolves a decision, it does
not build. Read `AGENTS.md` and `CONTEXT.md` first. For a grilling ticket,
call the `grilling` and `domain-modeling` skills; for a research ticket,
`research`; for a prototype ticket, `prototype`. Resolve one ticket per
session (research tickets excepted).

**Tracker.** Local markdown. A ticket is a file in `tickets/`, named in the
order to take them. Its frontmatter holds `type` (research, prototype,
grilling, task), `status` (open, closed), `claimed_by` (empty means
unclaimed) and `blocked_by` (ticket file names). The frontier is every open,
unclaimed ticket whose blockers are all closed. To claim one, set `claimed_by`
before any work. To resolve one, add a `## Resolution` section, set `status:
closed`, and add its line to Decisions so far. Research findings go in
`research/`, linked from the ticket.

**Working terms.** Add each to `CONTEXT.md` only when a decision confirms it.

- **Operator**: the person running the kelso host. Already in the glossary.
- Visitor, sign-in method, passcode, domain account, app account, account mapping,
  access and unauthorized are now in `CONTEXT.md` under "Gateway".

"Connection" already means something else in kelso (something outside the app
that it needs to reach), so the manifest's account interface is `[sign_in]`.

**Settled while charting** (2026-12-06, with the operator). These need no
ticket; don't reopen them.

- The gateway is a bundled, optional kelso app that is a route provider, a
  full reverse proxy and the TLS terminator. It is built on Traefik or Caddy,
  not written from scratch.
- It replaces the "LAN proxy app" planned on 2026-11-28. With no sign-in
  method configured, the gateway is the LAN proxy.
- It is not merged with kproxy, for now. A `restrict`-mode app's routes are
  published on its kproxy, so the gateway sends to kproxy there.
- Working assumption for its shape: a stock proxy image plus a small gateway
  service that the proxy asks about each request. A Caddy plugin wins instead
  if research shows it is better, where better means less code, more readable
  code, or business logic that is simpler to express.
- The bundle declares how its app's accounts work; the gateway keeps no
  catalog of known apps. An app that trusts a `Remote-User` style header must
  be very easy to support. Apps with a single admin account must be well
  supported.
- An app can have several passcodes, each its own account mapping ("this
  passcode is `family`, that one is `parents`"). The first slice builds several.
- A visitor will later be able to sign in to the whole domain. A visitor who
  has not can still use a passcode on one app.
- Sign-in support comes in a short ladder of levels, from "the app trusts a
  `Remote-User` header" up to "fully custom: call these commands". A bundle
  picks one level and writes only manifest settings and commands; the gateway
  never changes per app. A bundle author with an LLM should be able to fit an
  unfamiliar app in an afternoon. Jellyfin is the hard test case.
- Some apps keep their own sign-in (Vaultwarden). That is a named choice,
  not a missing mapping.
- The gateway owns its state (a SQLite database since [The gateway's state
  files](tickets/18-the-gateways-state-files.md)) and has its own admin route.
  Kelso pushes routes and optional `[sign_in]` metadata to it through the
  `GatewayProvider` interface (extended from `RouteProvider`), which other
  providers ignore.
- The gateway uses a dedicated `gateway.sock` (`kelso.gateway` connection) to
  fetch `[sign_in]` secrets and (in Slice 2) run `[sign_in.commands]` — never
  `kelso.admin`.
- First run: replaced by `admin-link` in [Who can use the admin
  page](tickets/21-who-can-use-the-admin-page.md); there is no admin password.
- The first-slice example is an app self-hosters really use, not only a demo
  app.
- The operator is not a strong front-end developer. Tickets about how browser
  sessions work explain the mechanics before asking for a decision.

## Decisions so far

<!-- one line per closed ticket: [title](tickets/file.md): gist -->

- [Traefik or Caddy as the gateway's proxy](tickets/02-traefik-or-caddy-as-the-gateways-proxy.md):
  research recommends stock Traefik with a gateway service asked through
  forward auth; the choice itself is made in "The gateway's proxy and shape".
- [How Pangolin and similar gateways sign visitors in](tickets/03-how-pangolin-and-similar-gateways-sign-visitors-in.md):
  all use a stock proxy plus a service and trusted `Remote-*` headers; none
  maps a PIN to an app account; several fail without a domain or TLS.
- [How self-hosted apps keep a visitor signed in](tickets/01-how-self-hosted-apps-keep-a-visitor-signed-in.md):
  a trusted header works for Paperless-ngx, Mealie and Navidrome, and an
  injected basic-auth header for AdGuard Home; a proxy cannot write browser
  storage, which makes Jellyfin the hardest. Nothing was run against a live
  app.
- [What a sign-in means for an app](tickets/04-what-a-sign-in-means-for-an-app.md):
  in `kelso-gw`, each app's access is open, own or gateway (owned by `kelso-gw`,
  not `manifest.toml` or `kelso config`); a passcode (per app, named) or a
  domain account (Slice 2, one per app) maps to "sign in as" an app account or
  "pass through"; no mapping is unauthorized; a domain sign-in replaces
  passcode sign-ins.
- [How the gateway signs a visitor into an app](tickets/05-how-the-gateway-signs-a-visitor-into-an-app.md):
  three sign-in levels: `header` (Slice 1), and `session` and `handoff` from
  bundle commands (Slice 2); `no_login` and `credential` dropped; apps keep
  their normal LAN host ports (hiding ports from the LAN is a separate roadmap
  feature).
- [Which apps prove the first slice](tickets/06-which-apps-prove-the-first-slice.md):
  Mealie at the `header` level (bumped to 3.29+, secret header, signup off,
  plus a pass-through test passcode) with several passcodes per app. AdGuard
  Home and its no-login copy dropped with `credential` and `no_login`.
- [The manifest's account interface](tickets/07-the-manifests-account-interface.md):
  `[app]` unchanged (no `access` key); optional `[sign_in]` with 3 levels
  (`header`, `session`, `handoff`), fixed `headers`, optional `session_headers`
  for Traefik forwarding/stripping, `default = ""` allowed on secrets, and
  commands in `[sign_in.commands]` with exact JSON contracts.
- [The gateway's proxy and shape](tickets/08-the-gateways-proxy-and-shape.md):
  stock Traefik plus a Python gateway service (kelso-ui's layout) in two run
  units under normal `network_mode = "open"` (`start_group = 4`); `proxy`
  publishes 80/443 and reaches `main` over Compose's private bridge and apps at
  `<route_address>:<host_port>`; `main` serves ForwardAuth/sign-in on HTTP and
  `admin = true` on HTTPS; only gateway-access apps get ForwardAuth.
- [How the gateway plugs into kelso](tickets/09-how-the-gateway-plugs-into-kelso.md):
  `RouteProvider` renamed/extended to `GatewayProvider`; provider kind
  `gateway` writes `apps/<app-id>.toml` into a `temp` volume (re-synced on
  gateway start), keeping apps on normal `<route_address>:<host_port>` with no
  `access` config or provider-mixing refusals in kelso core; mDNS untouched
  except announcing `auth.local`.
- [How the gateway runs an app's account commands](tickets/10-how-the-gateway-runs-an-apps-account-commands.md):
  `kelso-gw` connects over a dedicated `gateway.sock` (`kelso.gateway`, not
  `kelso.admin`); kelsod serves `GET /sign-in/{app}/secrets` (Slice 1) and
  synchronous, unrecorded `POST /sign-in/{app}/cmd/{name}` (Slice 2, with
  `shlex.quote`/`argv` arg safety), refused unless the app declares `[sign_in]`
  and is routed through a gateway provider.
- [Where a visitor signs in](tickets/11-where-a-visitor-signs-in.md):
  `kelso-gw` owns `auth.<domain>` and `auth.local` directly (not a kelso
  route); one visitor session per browser per domain, `__Host-` cookies on
  HTTPS (plain on `.local`), `Origin` CSRF check on POSTs, strict `return`
  validation, `401` for non-browser/API calls (`302` for browser navigations),
  one-time code at `/.kelso/callback`.
- [The first slice's throttle](tickets/12-the-first-slices-throttle.md):
  in-memory buckets of failed attempts: per IP + app (default 5/min) with a
  global per-app fallback (default 20/min) so a bot locks itself out while
  distributed guessing still triggers a lockout alert; operator-typed passcodes
  with a live guess-time estimate; every attempt logged.
- [A visitor signed in end to end](tickets/13-a-visitor-signed-in-end-to-end.md):
  the prototype works with a ~1 ms hop and no header spoofing; `/.kelso/callback`
  expires every app cookie on `.local` HTTP and uses `Clear-Site-Data` on HTTPS
  (sequenced before setting the new host cookie) to clear non-root `Path`
  cookies and storage too.
- [Sign-out and expiry](tickets/15-sign-out-and-expiry.md): a visitor
  session slides, ending after 14 days unused; the visitor signs out on
  `auth.<domain>/`, which ends only the visitor session; the operator ends
  sessions from the admin page; rotating a passcode ends its active sessions; a
  changed mapping unlinks that app.
- [Jellyfin fitted to the account interface](tickets/14-jellyfin-fitted-to-the-account-interface.md):
  (Slice 2) Jellyfin fits `handoff` through Quick Connect approved by an API
  key (`default = ""` secret, no `unset-{hex:8}`); script mounted outside
  `/kelso`, `handoff.html` copied beside `apps/<app-id>.toml`, per-`(sid, app)`
  lock on `start_session`, `end_session` required at handoff.
- [The guide for fitting an app](tickets/16-the-guide-for-fitting-an-app.md):
  reference in `manifest.md`, walkthrough as `kelso agent-help sign-in` (3-level
  ladder: `header`, `session`, `handoff`; header apps must require a proxy
  secret or trusted-IP check while LAN ports remain open); `kelso sign-in test`
  prints shapes, never values, and runs `end_session`; examples are Mealie
  (Slice 1) and Jellyfin (Slice 2).
- [The gateway's name](tickets/17-the-gateways-name.md): `kelso-gw`, app id
  `net.klso.kelso-gw`.
- [A credential the app refuses](tickets/23-a-credential-the-app-refuses.md):
  **obsoleted** when `level = "credential"` was dropped during the 2026-12-07
  simplification pass.
- [The gateway's state files](tickets/18-the-gateways-state-files.md):
  SQLite (`gateway.db`, WAL + `busy_timeout`, `yoyo-migrations`) in `data`;
  Traefik config and kelso's `apps/` files in `temp` (re-synced on start);
  passcodes scrypt-hashed (rotating ends sessions), cookies SHA-256-hashed;
  sessions survive restarts; an unloaded app keeps its passcodes.
- [Domain accounts](tickets/20-domain-accounts.md): (Slice 2) one list per
  gateway (`<domain>` plus `local`); `kelso-gw` commands create, reset
  (24-hour setup link), delete and map accounts; username and password only.
- [A passcode over plain HTTP](tickets/19-a-passcode-over-plain-http.md):
  passcodes allowed on `local` with a one-line warning; domain sign-in on
  `local` only when the gateway has no real domain; `Secure` and `__Host-`
  cookies on the real domain, plain non-`Secure` on `local`.
- [Who can use the admin page](tickets/21-who-can-use-the-admin-page.md):
  no admin password; `kelso cmd kelso-gw admin-link` prints a 10-minute
  one-time link to an admin session (12 hours unused); the admin page is
  always HTTPS (`main` route, self-signed when not published).
- [The first-time setup flow](tickets/22-the-first-time-setup-flow.md): no
  domain needed; `domain` is regular config; DNS-01 wildcard cert via a small
  Python wrapper mapping `dns_provider` + `dns_api_token` to Traefik's provider
  env vars (Cloudflare tested); `auth.<domain>` / `auth.local` built in (no
  `route.auth` step); read-only setup checklist.
- [The slice's build order](tickets/25-the-slices-build-order.md): seven
  incremental Slice 1 steps — (1) manifest `[sign_in]` + `default = ""` secrets
  + `kelso sign-in test`, (2) `GatewayProvider` + `gateway` kind + mDNS
  `auth.local`, (3) `gateway.sock` + `GET /sign-in/{app}/secrets`, (4)
  `kelso-gw` plain LAN proxy, (5) HTTPS admin + `admin-link` + passcode UI, (6)
  passcode sign-in/ForwardAuth/throttling + Mealie bundle, (7) DNS-01 TLS
  wrapper + real-domain HTTPS + ticket 24 docs. Slice 2 adds `session`/`handoff`
  on Jellyfin and domain accounts.

## Not yet specified

Nothing. The last decisions are open tickets.

## Slice 2 (designed, built after Slice 1)

- **Domain accounts** ([ticket 20](tickets/20-domain-accounts.md)): `create-user`,
  `reset-password`, `delete-user`, `map-user`, `list-users`, setup links, and
  domain sign-in on `auth.<domain>`.
- **`session` and `handoff` sign-in levels** ([ticket 05](tickets/05-how-the-gateway-signs-a-visitor-into-an-app.md),
  [ticket 10](tickets/10-how-the-gateway-runs-an-apps-account-commands.md),
  [ticket 14](tickets/14-jellyfin-fitted-to-the-account-interface.md)):
  `POST /sign-in/{app}/cmd/{name}`, Jellyfin Quick Connect bundle, `handoff.html`,
  and `kelso sign-in test` exercising `start_session` + `end_session`.

## Out of scope

- **Hiding app ports from the LAN.** Kept as a separate, general kelso feature
  on [docs/roadmap.md](../roadmap.md). Until then, `header`-level bundles must
  require a shared proxy secret or trusted-IP check.
- **`no_login` and `credential` sign-in levels.** Dropped during simplification:
  apps with no login need no `[sign_in]` section to sit behind a passcode door,
  and HTTP Basic auth can be revisited only if a real bundle needs it.
- **dom-id (P2 identity).** Not built yet. This work will inform it. A sign-in
  method stays a pluggable thing so it can be added later.
- **How a non-technical person gets a domain.** A known problem for the
  project, not this map's.
- **Layered throttling.** Per-visitor buckets, endpoint limits, and the
  operator's view of them. The first slice has per-IP+app plus global fallback
  buckets on failed sign-ins only.
- **Operator-defined throttle buckets and a UI for request limits.** Where
  `own` apps (Vaultwarden) and load protection get a gateway throttle. See
  [The first slice's throttle](tickets/12-the-first-slices-throttle.md).
- **Rethink: open apps on the real domain.** The first slice only lists them
  on the admin page; that could be a footgun later. See [The first-time
  setup flow](tickets/22-the-first-time-setup-flow.md).
- **Merging the gateway with kproxy.**
- **The gateway takes over `.local` names from kelsod's mDNS.** Beyond the
  first slice, where kelsod's mDNS stays as-is plus announcing `auth.local`.
- **The gateway as an OpenID Connect provider.** Too large for a small
  cloud, and close to dom-id.
- **Moving an app's gateway fit out of the manifest** (to an
  `operations.toml` or similar). The first slice keeps `[sign_in]` in
  `manifest.toml`: get it working, then make it good; rewriting bundles and
  docs later is accepted.
- **Native and TV clients.** Only Jellyfin, at the planned handoff level,
  needs them. A prefix list of unauthenticated paths cannot say "everything
  but the web client" for Jellyfin, whose API sits at the root.
- **The optional account commands.** Provision, remove and reset password,
  and reporting a mapping whose account the app's list no longer has. The
  first slice maps to accounts that already exist.
- **The operator is told of a sign-in lockout**, or of a failed
  `end_session`. A kelso notification feature reading log lines the slice
  already writes, not the gateway's.
- **An app session shorter than the visitor session.** Only at the session
  and handoff levels, past the first slice; wait and see after a few apps.
- **More for domain accounts.** A visitor changing their own password,
  disabling an account, renaming one, second factors (TOTP, passkeys), and
  managing accounts on the admin page instead of by command. See
  [Domain accounts](tickets/20-domain-accounts.md).
- **Links to a visitor's apps on the sign-in host.** Kept off the first
  slice's signed-in page.
