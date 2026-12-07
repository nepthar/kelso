---
type: prototype
status: closed
claimed_by: claude (with operator)
blocked_by:
  - 06-which-apps-prove-the-first-slice.md
  - 07-the-manifests-account-interface.md
  - 08-the-gateways-proxy-and-shape.md
---

# A visitor signed in end to end

## Question

Does it work? A throwaway: the chosen proxy, a stub gateway service, and the
chosen app, where typing a hardcoded passcode lands the visitor in the app as a
chosen app account. It exists to show whether the chosen mechanism and
manifest interface hold up against a real app, and what they get wrong.

## Raised before grilling

- From [Which apps prove the first slice](06-which-apps-prove-the-first-slice.md):
  Mealie (header, with a pass-through test passcode beside the sign-in
  passcode) is the app to run first; AdGuard Home (credential) and a copied AdGuard Home (no
  login) cover the other two levels.
- From [The manifest's account interface](07-the-manifests-account-interface.md):
  Mealie is `level = "header"` with `user_header` and a `headers` secret;
  AdGuard Home is `level = "credential"` with `[sign_in.accounts.admin]`,
  and its start script sets the admin password from the config secret.
- From [The gateway's proxy and shape](08-the-gateways-proxy-and-shape.md):
  stock Traefik v3.8 and a Python (FastAPI)
  service in two run units. Note how slow the ForwardAuth hop feels; a slow
  hop reopens the service's language.
- From [How the gateway runs an app's account commands](10-how-the-gateway-runs-an-apps-account-commands.md):
  the gateway gets Mealie's header secret and AdGuard Home's password from
  `GET /sign-in/{app}/secrets` over a `kelso.admin` connection, and keeps
  them in memory only. On the workstation it reaches kelsod through
  `api_address`, as kelso-ui does.

## Resolution

Run with the operator, 2026-12-07, on the workstation's Docker Desktop. The
prototype is [prototypes/13-end-to-end/](../prototypes/13-end-to-end/): stock
`traefik:v3.8`, a one-file FastAPI stub gateway, Mealie v3.32.0 at the header
level, AdGuard Home at the credential level and a copied AdGuard Home at no
login. Hosts are `*.localhost:8080`, so the browser needs no DNS changes.
`docker compose up -d` there runs it again.

**It works.** All three first-slice levels, in a real browser: passcode on
the sign-in host, one-time code, host-only cookie at `/.kelso/callback`, then
the app as the mapped account. Mealie's page calls `/api/auth/reverse-proxy`
by itself, so the visitor never sees Mealie's login. AdGuard Home's dashboard
loads on injected Basic auth.

**What held up.**

- **No spoofing.** Traefik deletes the visitor's value of every header named
  in `authResponseHeaders`, even when the gateway sends none. A pass-through
  passcode lets no `X-Forwarded-User`, secret header or `Authorization` reach
  the app.
- **Cookie stripping works,** including the untested case: with only the
  gateway's cookie, the app gets no `Cookie` header.
- **Code and host binding.** A replayed one-time code is refused, and so is
  one app's host cookie on another app's host.
- **The hop is about 1 ms** (handler p50 0.04 ms; whole requests through
  the hop and around it took the same time to within 1 ms). The service stays
  Python.
- **The throttle** as decided: after 3 wrong attempts, the right passcode is
  refused unchecked.
- **The manifest lines** from "The manifest's account interface" were
  enough to drive all three levels. Mealie's secret env var is
  `REVERSE_PROXY_AUTH_SECRET`, and the header is
  `X-Mealie-Reverse-Proxy-Secret`. AdGuard Home accepted a minimal config
  that a start step wrote with a bcrypt hash of the password secret.

**What it got wrong.**

- **Mealie's "header level" is a session started from a header.** Mealie
  reads the header only at `/api/auth/reverse-proxy`, then trusts its own
  48-hour `mealie.access_token` cookie. So a browser that signed in as
  `admin` was still `admin` after signing out and back in with the
  **pass-through** passcode. A second passcode mapped to another account
  would leak the same way. **Decided:** when `/.kelso/callback` links a
  browser to an app host, the gateway expires every cookie the browser sent
  to that host except its own, so each link starts a clean app session.
  Tested: the pass-through passcode then lands on Mealie's login. It works
  over plain HTTP, unlike `Clear-Site-Data`, and needs no manifest key. It
  resets the app's other cookies too (Mealie's `i18n_redirected`), which was
  accepted. It does not clear browser storage. A bundle naming its own
  session cookies was rejected: a missed name is a silent privilege leak.
- **No page to sign out from.** While signed in, the sign-in host sends the
  visitor straight back to the app.

**Smaller things seen.**

- At the credential level, a pass-through visitor can't use the app's own
  HTTP Basic login, because `Authorization` is replaced. AdGuard Home's own
  form login works, so it is fine for the slice.
- On Docker Desktop, the logged visitor address is Docker's bridge address
  (`172.21.0.1`), not the visitor's. The host-networked Traefik decided in
  "How the gateway plugs into kelso" should log the real one; not checked.
- A fresh Mealie shows its default admin email and password on its login
  page, which pass-through visitors see. The Mealie bundle's first run
  should set them.

**Passed on.**

- To [Sign-out and expiry](15-sign-out-and-expiry.md): the sign-in host
  needs a page that shows a signed-in visitor their sign-ins and a sign-out
  button without bouncing; header-level apps can start their own long-lived
  app session (Mealie, 48 hours), which the gateway cannot end, only cut off
  and clear at the next link; an app's own sign-out button may do nothing
  under header or credential sign-in (not tested).
- To [Jellyfin fitted to the account interface](14-jellyfin-fitted-to-the-account-interface.md):
  the cookie clearing at `/.kelso/callback` leaves browser storage alone, so
  a handoff page must overwrite whatever an earlier mapping left there.

## Revised (2026-12-07)

- **Cookie and storage clearing on HTTPS:** iterating `request.cookies` at
  `/.kelso/callback` misses app cookies scoped to non-root paths (`/api`,
  `/admin`). Keep per-cookie deletion for `.local` HTTP, and on HTTPS add
  `Clear-Site-Data` (sequenced cleanly so it does not wipe the newly set
  `__Host-kelso_gw_host` cookie in the same response).
- **AdGuard Home and its no-login copy** are dropped from Slice 1 (see
  [ticket 06](06-which-apps-prove-the-first-slice.md)).
