---
type: grilling
status: closed
claimed_by: claude-session
blocked_by:
  - 01-how-self-hosted-apps-keep-a-visitor-signed-in.md
  - 03-how-pangolin-and-similar-gateways-sign-visitors-in.md
---

# How the gateway signs a visitor into an app

## Question

Which mechanisms does the gateway support for turning "this visitor is mapped
to app account X" into the app treating them as X?

Walk through each candidate with the operator, mechanics first: a trusted
header on every request, a cookie the gateway sets, a header the gateway adds,
a token placed in browser storage, and plain pass-through. Decide which are in
the first slice, which are planned, and which are refused. The original idea
of "start session returns a header name and a token" is one candidate here,
not a given.

## Raised before grilling

- The operator's candidate (2026-12-06): the gateway signs in to the app
  itself, keeps the app's session, and attaches it to the visitor's gateway
  session on each request. Known limit to check: it works where the app's
  server decides who is signed in (cookie apps such as Immich), but a page
  that looks in browser storage before asking the server (Jellyfin) still
  shows its login screen.
- Forward auth cannot see the app's response, so the gateway service would
  make that sign-in request itself (from the proxy research).
- The operator (2026-12-06): the answer must come out as a short ladder of
  **levels**, from "the app supports the common `Remote-User` header" up to
  "fully custom: call these commands for each sign-in operation". Every app
  sits on exactly one level, and an odd app such as Jellyfin must have a
  level it fits, not a refusal. Naming the levels well is the main output of
  this ticket. A starting sketch to argue with, easiest first:
  1. The app handles sign-in; the gateway only throttles (Vaultwarden).
  2. The gateway checks the visitor, then the app shows its own login, or has
     its login turned off (Sonarr).
  3. The app trusts a header naming the account (Paperless-ngx, Mealie).
  4. The gateway adds one fixed credential to every request (AdGuard Home).
  5. A command starts a session; the gateway holds it and attaches it to
     each request (Immich).
  6. A command starts a session and the bundle supplies a page that hands it
     to the browser (Jellyfin).

## Resolution

Settled with the operator, 2026-12-06. The words below are now in
`CONTEXT.md` under "Gateway".

**Sign-in levels.** Only a **sign in as** mapping needs one; access **own**
and the **pass through** outcome are not levels. Each app has exactly one
level. Every level produces the same thing: headers the gateway adds to each
request to the app, cookies it sets in the browser once, or a handoff page.
The gateway has one way to attach them; levels differ only in how they are
produced.

Built in, from a few manifest lines, no command:

1. **no login**: the app's own login is switched off; it has one app account
   (Sonarr `External`, AdGuard Home with no users).
2. **header**: the app trusts a header naming the app account (Paperless-ngx,
   Mealie, Navidrome, Grafana).
3. **credential**: the gateway adds a fixed credential for the app account to
   every request (AdGuard Home's Basic auth).

From bundle commands, which may run any code, even writing a session into the
app's database:

4. **session**: a command starts an **app session**; the gateway sets its
   cookies in the browser and/or adds its headers to each request (Immich).
   Setting cookies in the browser, rather than holding them in the gateway,
   was chosen for "no surprises" and because Immich's page reads one of them.
5. **handoff**: a command starts an app session, and the bundle's **handoff
   page**, served on a reserved path of the app's host, writes it into
   browser storage and redirects into the app (Jellyfin). Browser-storage
   layouts are private to each app, so no general form exists; any trick
   that imitates the app lives in the bundle's page, where it can be read.

Commands only was rejected: the easy apps would need socket access, an
access card cannot explain a command, every sign-in would run an exec, and a
few manifest lines beat a script for the common case.

**App sessions.** One per visitor, never shared between visitors mapped to
the same app account. The command runs on the visitor's first request to the
app after they sign in to the gateway, not at sign-in. If it fails, the
visitor gets a gateway page saying they could not be signed in to this app,
the error goes to the gateway's log, and nothing retries. If the app session
ends before the gateway sign-in does, the visitor sees the app's own login.

**Only through the gateway.** An app whose access is not **open** must not
be reachable by its `.local` name, its host port or any other way around the
gateway. Kelso refuses that state rather than warning.

**Unauthenticated paths.** A bundle may list paths of its app that skip
gateway sign-in and reach the app's own login, still through the gateway and
its throttle (Jellyfin's API, Navidrome's `/rest/*`, Immich's `/api`). A
plain list per app; planned, not first slice.

**First slice, planned, refused.**

- First slice: no login, header and credential. The first slice runs no
  commands.
- Planned: session (proved on Immich), handoff (proved on Jellyfin) and
  unauthenticated paths.
- Refused: no level. The gateway as an OpenID Connect provider is out of
  scope: too large for a small cloud, and close to dom-id.

**Passed on.**

- To [The manifest's account interface](07-the-manifests-account-interface.md):
  how each level is written; what a session command prints; where a
  credential's secret lives; the handoff page's file; the unauthenticated
  path list.
- To [How the gateway runs an app's account commands](10-how-the-gateway-runs-an-apps-account-commands.md):
  the operator accepts that the gateway gets kelsod socket access, at least
  to run commands. The first slice does not need it.
- To [How the gateway plugs into kelso](09-how-the-gateway-plugs-into-kelso.md):
  refuse an app whose access is not open while it is reachable other than
  through the gateway.
- To [Which apps prove the first slice](06-which-apps-prove-the-first-slice.md):
  pick apps at the no login, header or credential levels.
- To [Jellyfin fitted to the account interface](14-jellyfin-fitted-to-the-account-interface.md):
  Jellyfin's level is handoff.
- To the fog: native and TV clients now point at unauthenticated paths;
  sign-out can clear a handoff page's storage with `Clear-Site-Data`
  (inferred, untested).

## Revised (2026-12-07)

- **Three sign-in levels only:** `header` (**Slice 1**), plus `session` and
  `handoff` (**Slice 2**). `no_login` and `credential` are dropped: an app with
  no login of its own needs no `[sign_in]` block to sit behind a passcode door,
  and HTTP Basic auth can wait until a real bundle needs it.
- **No "only through the gateway" refusal in kelso core.** `kelso-gw` is a
  route provider (`GatewayProvider`), and apps keep their normal
  `<route_address>:<host_port>` LAN binding. Hiding an app's host ports from
  the LAN is a separate, general kelso roadmap item. Until then, `header`-level
  bundles must require a shared proxy secret (like Mealie's
  `X-Mealie-Reverse-Proxy-Secret`) or a trusted-IP check so LAN clients cannot
  spoof headers directly at `ip:port`.
