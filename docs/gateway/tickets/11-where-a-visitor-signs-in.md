---
type: grilling
status: closed
claimed_by: claude (with operator)
blocked_by:
  - 04-what-a-sign-in-means-for-an-app.md
  - 03-how-pangolin-and-similar-gateways-sign-visitors-in.md
---

# Where a visitor signs in

## Question

Where does the sign-in page live and how does the gateway remember the
visitor? A PIN is per app and a domain sign-in covers every app, so decide:
the page on each app's own host, on one shared host, or both; what the
gateway's own session cookie is scoped to; and how this works for `.local`
names, which share no parent domain.

## Raised before grilling

- From [What a sign-in means for an app](04-what-a-sign-in-means-for-an-app.md):
  the operator wants a reserved host such as `auth.<domain>` where a visitor
  signs out, changes their password and the like; later dom-id manages the
  domain's users from there. A domain sign-in replaces every PIN sign-in, so
  signing out there is how a visitor gets back to a PIN.
- A visitor who isn't signed in gets one page offering the app's PIN or a
  domain sign-in.

## Resolution

Settled with the operator, 2026-12-07. **Sign-in host** and **visitor
session** are now in `CONTEXT.md` under "Gateway".

**Mechanics first.** A cookie goes back only to the host that set it, unless
it names a parent domain. `.local` names share no parent a browser will set a
cookie for, so "sign in once, every app" cannot be one shared cookie there.
Every cookie on an app's host also reaches the app and its own scripts.

- **One sign-in host per domain.** A route of the gateway app itself,
  subdomain `auth` by default and changeable like any route: `auth.local`,
  `auth.home.example.com`. Visitor-facing only; the admin page stays its own
  route. An app host with no valid gateway cookie redirects there
  (`/sign-in?app=<app>&return=<url>`). That one page offers the app's PINs or
  a domain sign-in, and is where a visitor signs out, changes their password
  and is told they are unauthorized (with a sign-out button). Secrets are
  typed only there, never on an app's origin, where its service worker could
  see them.
- **One visitor session per browser per domain.** Kept by the gateway, keyed
  by a cookie on the sign-in host. It holds one domain sign-in or a set of
  PIN sign-ins, one per app, which is the precedence already decided in
  [What a sign-in means for an app](04-what-a-sign-in-means-for-an-app.md).
- **A host-only cookie on each app host,** pointing at the same visitor
  session and bound to that host, so an app that reads it cannot replay it on
  another app. It is set through a one-time code: after sign-in (or at once,
  if the visitor session already has a mapping for the app) the sign-in host
  redirects to `<app host>/.kelso/callback?code=…`; the code is short-lived,
  single-use and good only for that host. `return` must be a route of a
  gateway-access app on that domain. The same mechanism on `.local` and real
  domains.
- **Ending the visitor session** on the sign-in host invalidates every app
  host cookie linked to it at once.
- **The gateway strips its own cookie** before the request reaches the app,
  by returning the `Cookie` header without it through ForwardAuth's
  `authResponseHeaders`, which replaces the visitor's value
  ([proxy research](../research/proxy-base.md)). Untested when the gateway
  cookie is the only one; the host binding makes this a nicety, not a need.
- **Each domain is separate.** An app on both `mealie.local` and
  `mealie.home.example.com` has two sign-in hosts; a browser using both
  names is two visitors and signs in twice. Sending `.local` sign-ins to the
  real domain's host was rejected: it mixes http and https and fails for
  devices that only resolve LAN names.
- **`/.kelso/` is reserved** on every gateway-access app host and always
  sent to the gateway service, never the app: `/.kelso/callback` here,
  `/.kelso/handoff` from the account interface. `open` and `own` apps have
  no reserved path.

**Passed on.**

- To [Sign-out and expiry](15-sign-out-and-expiry.md): how long a visitor
  session and its host cookies last, and what sign-out ends.
- To the fog: whether a PIN may be entered over plain HTTP on `auth.local`
  (a PIN over plain HTTP); where visitor sessions live across a gateway
  restart (the gateway's state files); the first-time setup flow now assigns
  the `auth` route.

## Revised (2026-12-07)

- **`kelso-gw` owns `auth.<domain>` and `auth.local` directly** — not as a
  kelso `[run.main.routes]` route (which would have produced
  `auth-kelso-gw.<domain>` under kelso's naming rule). Configurable via
  `[adv_config] auth_subdomain = { default = "auth" }`. `GatewayProvider`'s
  `route_owners()` reports `auth` as owned by `kelso-gw` so no other app can
  claim it.
- **Same-site subdomain & redirect hardening:**
  - Use the **`__Host-` cookie prefix** on HTTPS (`__Host-kelso_gw`,
    `__Host-kelso_gw_host`) to prevent cookie tossing from sibling subdomains;
    keep plain names without `Secure` on `.local` HTTP.
  - Check the **`Origin` header** matches `auth`'s / `admin`'s own origin on
    every state-changing `POST` (blocks same-site CSRF from a compromised app
    on another subdomain).
  - Strictly validate `return` URLs: scheme must match the route (`http` on
    `local`, `https` on the real domain) and exact `netloc` must match a
    registered gateway-access route.
- **Non-browser / API requests:** ForwardAuth redirects (`302`) to
  `auth.<domain>` only on browser navigations (`Accept` contains `text/html` or
  `Sec-Fetch-Mode: navigate`); XHR/fetch/API/non-browser calls receive `401
  Unauthorized`.
