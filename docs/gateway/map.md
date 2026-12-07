# Gateway map

A wayfinder map: the index of decisions on the way to the gateway's first
slice. It gists each decision and links the ticket that holds the detail. Open
tickets are not listed here; they are the files in [tickets/](tickets/) whose
`status` is `open`.

## Destination

Nothing is left to decide before building this first slice: a kelso host with
the gateway app loaded, where the operator puts a passcode on an app and a
visitor who types it lands in the app as a mapped app account, or at the app's own
login. Gateway-managed domain accounts are designed to the same depth, even if
built second. Failed sign-in attempts are limited. The same app is the LAN
proxy.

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
  files](tickets/18-the-gateways-state-files.md)) and has its own admin route. Kelso pushes routes to it, as with any provider.
- The gateway probably needs kelsod socket access, to run commands on apps.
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
  each app's access is open, own or gateway; a passcode (per app, named) or a
  domain account (one per app) maps to "sign in as" an app account or "pass
  through"; no mapping is unauthorized; a domain sign-in replaces
  passcode sign-ins.
- [How the gateway signs a visitor into an app](tickets/05-how-the-gateway-signs-a-visitor-into-an-app.md):
  one sign-in level per app: no login, header and credential from manifest
  lines (the first slice), session and handoff from bundle commands
  (planned); one app session per visitor; an app that isn't open is
  reachable only through the gateway; unauthenticated paths planned.
- [Which apps prove the first slice](tickets/06-which-apps-prove-the-first-slice.md):
  Mealie at the header level (bumped to 3.29+, secret header, signup off,
  plus a pass-through test passcode), AdGuard Home at the credential level, and a
  copied AdGuard Home at no login; several passcodes per app are in the
  slice.
- [The manifest's account interface](tickets/07-the-manifests-account-interface.md):
  `[app] access` beside `network_mode`, and a `[sign_in]` table whose
  `level` decides its keys; fixed `headers` at any level; account names from
  a fixed list, a `list_accounts` command or typed; commands in
  `[sign_in.commands]`, never logged, with exact JSON contracts.
- [The gateway's proxy and shape](tickets/08-the-gateways-proxy-and-shape.md):
  stock Traefik plus a Python gateway service (kelso-ui's layout) in two run
  units; the service alone writes Traefik's config from its own state and is
  a route provider to kelso; only non-`open` routes get the ForwardAuth hop.
- [How the gateway plugs into kelso](tickets/09-how-the-gateway-plugs-into-kelso.md):
  provider kind `gateway` writes one file per app into the gateway's volume,
  with secret refs whose values come from kelsod; gateway routes bind on
  loopback behind a host-networked Traefik; one provider entry per domain
  (`local` over http); never the default by itself; mDNS untouched.
- [How the gateway runs an app's account commands](tickets/10-how-the-gateway-runs-an-apps-account-commands.md):
  the gateway pulls over `kelso.admin` (`api_address` on Docker Desktop);
  kelsod gains `GET /sign-in/{app}/secrets` and a synchronous, unrecorded
  `POST /sign-in/{app}/cmd/{name}`, both refused unless the app's access is
  `gateway`; secrets in memory only; push rejected.
- [Where a visitor signs in](tickets/11-where-a-visitor-signs-in.md):
  one sign-in host per domain (the gateway's `auth` route) where all secrets
  are typed; one visitor session per browser per domain, linked to a
  host-only cookie on each app host through a one-time code at
  `/.kelso/callback`; `/.kelso/` reserved on gateway-access hosts.
- [The first slice's throttle](tickets/12-the-first-slices-throttle.md):
  against guessing, not load: in-memory buckets of failed attempts, per app
  for passcodes and per sign-in host for domain sign-ins, 3 a minute by
  default (`adv_config`); operator-typed passcodes with a live guess-time
  estimate; every attempt logged; PIN renamed passcode.
- [A visitor signed in end to end](tickets/13-a-visitor-signed-in-end-to-end.md):
  the prototype works at all three first-slice levels (Mealie, AdGuard Home
  and its no-login copy) with a ~1 ms hop and no header spoofing; Mealie's
  header sign-in starts its own long-lived session, so `/.kelso/callback`
  now expires every app cookie on the host when it links a browser.
- [Sign-out and expiry](tickets/15-sign-out-and-expiry.md): a visitor
  session slides, ending after 14 days unused; the visitor signs out on
  `auth.<domain>/`, which ends only the visitor session; the operator ends
  sessions from the admin page; a changed mapping unlinks that app.
- [Jellyfin fitted to the account interface](tickets/14-jellyfin-fitted-to-the-account-interface.md):
  Jellyfin fits the handoff level through Quick Connect approved by an API
  key, with no stored password; `storage` becomes a free-form `handoff`
  object for the page; `end_session` gets `start_session`'s bytes and is
  required at handoff, since browser storage outlives the cookie reset; an
  app-minted key is an optional config that fails at sign-in.
- [The guide for fitting an app](tickets/16-the-guide-for-fitting-an-app.md):
  reference in `manifest.md`, walkthrough as `kelso agent-help sign-in`
  (curl the dev app, take the first level that fits, `own` is a valid end,
  the operator proves it in a browser); `kelso sign-in test` prints shapes,
  never values, and always runs `end_session`; examples are the real
  bundles; the Unifi case study gains a sign-in step.
- [The gateway's name](tickets/17-the-gateways-name.md): `kelso-gw`, app id
  `net.klso.kelso-gw`.
- [A credential the app refuses](tickets/23-a-credential-the-app-refuses.md):
  no retry or lockout handling; the visitor sees a page and the gateway
  logs an error naming the app's config, and the operator fixes it.
- [The gateway's state files](tickets/18-the-gateways-state-files.md):
  an ordinary SQLite database in a `data` volume, migrated with
  yoyo-migrations; passcodes scrypt-hashed, cookies SHA-256-hashed, app
  sessions kept as printed; sessions survive a restart; an unloaded app
  keeps its passcodes.
- [Domain accounts](tickets/20-domain-accounts.md): one list per gateway,
  which serves one domain plus `local`; `kelso-gw` commands create, reset
  (printing a 24-hour setup link), delete and map accounts; username and
  password only; no self-service change, disable or rename.
- [A passcode over plain HTTP](tickets/19-a-passcode-over-plain-http.md):
  passcodes allowed on `local` with a one-line warning; domain sign-in on
  `local` only when the gateway has no real domain; `Secure` cookies off on
  `local` only.
- [Who can use the admin page](tickets/21-who-can-use-the-admin-page.md):
  no admin password; `kelso cmd kelso-gw admin-link` prints a 10-minute
  one-time link to an admin session (12 hours unused); the admin page is
  always HTTPS, self-signed when not published.
- [The first-time setup flow](tickets/22-the-first-time-setup-flow.md): no
  domain needed; `domain` is regular config; DNS-01 wildcard certificates by
  Traefik; a read-only five-step setup checklist; a missing sign-in host
  gets a plain page, not a refusal.

## Not yet specified

Nothing. The last decisions are open tickets.

## Out of scope

- **dom-id (P2 identity).** Not built yet. This work will inform it. A sign-in
  method stays a pluggable thing so it can be added later.
- **How a non-technical person gets a domain.** A known problem for the
  project, not this map's.
- **Layered throttling.** Login attempts per address and endpoint, per-visitor
  buckets, and the operator's view of them. The first slice limits failed
  sign-ins only; the rest will come later.
- **Operator-defined throttle buckets and a UI for request limits.** Where
  `own` apps (Vaultwarden) and load protection get a gateway throttle. See
  [The first slice's throttle](tickets/12-the-first-slices-throttle.md).
- **Rethink: open apps on the real domain.** The first slice only lists them
  on the admin page; that could be a footgun later. See [The first-time
  setup flow](tickets/22-the-first-time-setup-flow.md).
- **Merging the gateway with kproxy.**
- **The gateway takes over `.local` names from kelsod's mDNS.** Likely by
  announcing its own routes from the host-networked proxy, so kelsod's
  responder can go. Beyond the first slice, where mDNS is left alone; see
  [How the gateway plugs into kelso](tickets/09-how-the-gateway-plugs-into-kelso.md).
- **A socket of its own for the gateway.** Serving the `/sign-in` endpoints
  on a `gateway.sock` instead of the admin socket, as part of socket-based
  auth for kelsod. The first slice uses `kelso.admin`; see [How the gateway
  runs an app's account commands](tickets/10-how-the-gateway-runs-an-apps-account-commands.md).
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
