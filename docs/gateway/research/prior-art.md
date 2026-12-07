# Prior art: how existing gateways sign visitors in

Research for [ticket 03](../tickets/03-how-pangolin-and-similar-gateways-sign-visitors-in.md),
done 2026-12-06 against each product's own docs and source. Every claim names
its source in brackets; the sources are listed at the end. "Unconfirmed" means
the primary sources read did not say, not that the answer is no.

## Summary table

| | Pangolin | Authelia | Authentik (proxy provider) | tinyauth | Cloudflare Access |
|---|---|---|---|---|---|
| **Sign-in methods** | Per resource (or shared "resource policy"): platform SSO accounts, external IdP, 6-digit PIN, password, email one-time code to a whitelist, share links, HTTP basic ("header auth"), mTLS [P1][P4] | Per-user accounts only (file or LDAP), one or two factor. No shared PIN or password [A3] | Per-user accounts through configurable "flows" | Per-user accounts (local bcrypt list, LDAP, OAuth), optional TOTP [T1][T2] | IdP login or emailed one-time PIN [C3] |
| **What a method protects** | One resource; a policy can share it across several [P1] | Whatever the access rules match: by domain, path, network, user, group [A3] | One app (proxy, single-app forward auth) or every app under a parent domain (domain-level, with no per-app rules) [K1][K3] | Whole parent domain; per-app allow/block lists on top [T1][T2] | One application (hostname, wildcard allowed) [C4] |
| **Signs visitor into the app** | `Remote-User/Email/Name/Role` headers, but only for SSO users. PIN and password give "No user identity - only access control" [P2] | `Remote-User/Groups/Name/Email` headers [A2] | `X-authentik-*` headers; can also send HTTP basic to the app, username and password read from user or group attributes [K1][K2] | `Remote-User/Email/Name/Groups/Sub` headers; per-app fixed basic-auth injection; per-app custom headers [T2][T3][T6] | Signed JWT in `Cf-Access-Jwt-Assertion`; the app must verify it [C2] |
| **Where the visitor signs in** | Dashboard host, at `/auth/resource/<guid>?redirect=...` [P6] | One portal host (`authelia_url`) [A1] | Authentik host; each app host also serves `/outpost.goauthentik.io` [K3] | One tinyauth host [T1] | Team domain, `<team>.cloudflareaccess.com` [C1] |
| **Session between apps** | One cookie per resource host. The auth page hands back a 30-second single-use token in the URL, which the proxy plugin swaps for a host cookie [P5][P7][P8] | One cookie on the shared parent domain [A1] | Per-app cookie, or one parent-domain cookie in domain-level mode [K3] | One cookie on the parent domain (`.example.com`) [T1] | Global cookie on team domain plus a per-app cookie on each app host, bridged by redirects [C1] |
| **No domain / no TLS** | Install requires a domain [P3]. Source has a non-`Secure` cookie path for resources with SSL off [P8]. Bare IP or `.local`: unconfirmed | Refuses. HTTPS "is not optional even for testing"; cookie domain needs a period and cannot be a public suffix or `localhost` [A1][A5] | Reachable on `http://<ip>:9000` for setup [K4]. Forward auth without a domain: unconfirmed | Needs subdomains under a shared parent for the cookie. `secureCookie` defaults to false, so plain HTTP works [T1][T2] | Not possible. Needs a domain on Cloudflare [C4] |
| **First-time setup** | Installer asks domains and Let's Encrypt email, prints a setup token (also in container logs); paste it at `/auth/initial-setup` to create the admin [P3] | Hand-written YAML before first start; no web setup [A5] | Compose with PostgreSQL, two generated secrets; open port 9000 and set the `akadmin` password. 2 CPU, 2 GB RAM minimum [K4] | CLI `user create --interactive` prints `user:bcrypt-hash` for an env var; add forward-auth labels [T1] | Dashboard: create app, attach policy, pick IdPs, connect a tunnel [C4] |
| **Sign-in throttling** | 15 attempts per 15 minutes, keyed on client IP plus resource, for PIN, password and basic auth alike. Failures also go to an audit log [P7][P6] | 3 failures in 2 minutes bans for 5 minutes. Bans the user by default; docs recommend banning the IP instead [A4] | A "reputation" score per IP and username that falls on failure. You must build a policy to act on it; nothing on by default was found [K5] | 3 failures locks that username for 300 seconds. Keyed on username only [T2][T4] | Unconfirmed; docs state no limit. Emailed PIN is single-use and expires in 10 minutes [C3] |

## Pangolin in more detail

Pangolin is the closest match: the only product here with a per-app PIN.

- **Shape.** Stock Traefik plus a Traefik plugin (Badger) that asks the
  Pangolin server about each request [P5]. This is the "stock proxy plus a
  small service" shape the map assumes.
- **PIN.** Exactly six digits (`/^\d{6}$/`), stored hashed with the same
  function as passwords, one per resource or per policy [P9][P7].
- **The sign-in round trip.** Badger gets "not allowed" with a redirect path.
  The visitor lands on the dashboard host's auth page. A correct PIN creates a
  resource session flagged as a request token that expires in 30 seconds and
  cannot be extended. The browser returns to the app with that token in the
  `p_session_request` query parameter; Badger exchanges it for a real session
  and sets a cookie scoped to the app's host [P5][P7][P8]. This works across
  unrelated domains, at the cost of a second host and a redirect.
- **Cookie.** `HttpOnly; SameSite=Lax; Path=/; Domain=<app host>`. With SSL on
  the name gets an `_s` suffix and `Secure`; with SSL off the same cookie is
  issued without `Secure` under the plain name, so the two never collide
  [P8]. Lifetime comes from `resource_session_length_hours` [P8].
- **Non-browser clients** get a plain unauthorized response instead of a
  redirect to a login page [P6].
- **Identity is the gap.** A PIN proves nothing about who the visitor is, so
  no header is sent [P2]. Pangolin has no account mapping; kelso's "this PIN
  is `family`" has no equivalent in any product surveyed.
- **Basic auth is inbound only.** "Header auth" checks credentials the client
  sends. Docs do not describe injecting credentials toward the app [P1].
- **Share links have been a weak spot.** Search results reported an
  authentication bypass in the share-link endpoint (CVE-2026-72001, fixed in
  1.22.0). Unconfirmed: seen only in search results, advisory not read.

## Notes on the others

- **Authelia** warns hardest about trusted headers: the proxy must strip
  client-sent copies, the app should trust only the proxy's address, and
  trusting a whole Docker network is called insecure because any container on
  it could pose as any user [A2].
- **Authentik** is the only one that maps a gateway identity to a different
  credential in the app: the app's username and password sit in attributes on
  the user or a group, so a group can share one app account [K2]. They are
  stored as plain attributes. It is also by far the heaviest to run [K4].
- **tinyauth** is the smallest and closest in spirit to kelso. Its basic-auth
  injection is one fixed credential per app, the same for every visitor [T6].
  Its lockout is by username, so anyone can lock a known user out by guessing
  three times [T4].
- **Cloudflare Access** is the only one with something stronger than a
  trusted header: a signed token the app checks against published keys, which
  rotate every six weeks. Docs say the cookie copy "is not guaranteed to be
  passed", so use the header [C2]. It also answers "A code has been emailed to
  you" whether or not the address is allowed, so the page leaks nothing [C3].

## Copy this

- **Throttle key of client address plus app, 15 per 15 minutes** (Pangolin).
  It cannot be used to lock a real person out, unlike username lockouts.
  Kelso's first slice has one global bucket; this is the next step up.
- **Stock proxy asking a small service on every request** (Pangolin, tinyauth,
  Authelia all do it). Confirms the map's working assumption.
- **A setup secret printed to the log** (Pangolin's setup token). Matches the
  temporary admin password already settled.
- **Distinct cookie names for HTTP and HTTPS** (Pangolin), so a `.local` host
  without a certificate can still hold a session without weakening the secure
  one. Tinyauth also allows plain HTTP by default.
- **`Remote-User`, `Remote-Email`, `Remote-Name`, `Remote-Groups`** as the
  header names. Pangolin, Authelia and tinyauth agree on them, so apps that
  support one support all.
- **Strip those headers from every incoming request** and document that the
  app must accept them only from the gateway (Authelia).
- **Credentials for the app kept per mapping, not per app** (Authentik's idea,
  improved): each PIN or domain account maps to its own app account.
- **Plain unauthorized for non-browser clients**, redirect only for browsers
  (Pangolin).
- **Sign-in replies that reveal nothing** about whether an account exists
  (Cloudflare).

## Avoid this

- **Requiring a domain or TLS to function.** Authelia and Cloudflare cannot
  run on a LAN name at all, and Pangolin's installer demands a domain. This is
  the gap kelso can fill.
- **A parent-domain cookie as the only way to carry a session** (Authelia,
  tinyauth, Authentik domain-level). It fails on bare hosts, on `.local`, and
  on public-suffix names like `duckdns.org`. Authentik's domain-level mode
  also loses per-app rules.
- **A PIN that yields no identity** (Pangolin). It makes the PIN useless for
  signing in to the app, which is the point of account mapping.
- **Lockout keyed on username alone** (tinyauth, Authelia's default).
- **Configuration that must be hand-written before first start** (Authelia),
  or a stack needing PostgreSQL and 2 GB of RAM (Authentik).
- **One injected credential shared by every visitor** to an app (tinyauth).
- **App passwords stored in the clear** where any admin page shows them
  (Authentik attributes).
- **Tokens in the URL that live long.** Pangolin's is 30 seconds, single
  purpose; if kelso needs one, keep it that short.

## Surprises

- No surveyed product maps a shared secret to an app account. Kelso's account
  mapping is new ground, not a copy.
- Pangolin signs visitors in on a different host from the app and still sets
  no shared-domain cookie. If the gateway serves its sign-in page on the
  app's own host (possible, since it is the proxy), the whole token hand-off
  disappears. Authentik does a version of this with `/outpost.goauthentik.io`
  on each app host [K3].
- Trusted headers are the norm; only Cloudflare offers anything verifiable.

## Sources

Pangolin
- [P1] https://docs.pangolin.net/manage/resources/public/authentication
- [P2] https://docs.pangolin.net/manage/access-control/forwarded-headers
- [P3] https://docs.pangolin.net/self-host/quick-install
- [P4] `server/routers/resource/setResourcePincode.ts` and siblings, https://github.com/fosrl/pangolin (main, read 2026-12-06)
- [P5] Badger README, https://github.com/fosrl/badger
- [P6] `server/routers/badger/verifySession.ts`, fosrl/pangolin
- [P7] `server/routers/resource/authWithPincode.ts` and the `authRouter` rate limits in `server/routers/external.ts`, fosrl/pangolin
- [P8] `server/routers/badger/exchangeSession.ts` and `server/auth/sessions/resource.ts`, fosrl/pangolin
- [P9] `server/routers/resource/setResourcePincode.ts`, fosrl/pangolin

Authelia
- [A1] https://www.authelia.com/configuration/session/introduction/
- [A2] https://www.authelia.com/integration/trusted-header-sso/introduction/
- [A3] https://www.authelia.com/configuration/security/access-control/
- [A4] https://www.authelia.com/configuration/security/regulation/
- [A5] https://www.authelia.com/integration/prologue/get-started/

Authentik
- [K1] https://docs.goauthentik.io/add-secure-apps/providers/proxy/
- [K2] https://docs.goauthentik.io/add-secure-apps/providers/proxy/header_authentication/
- [K3] https://docs.goauthentik.io/add-secure-apps/providers/proxy/forward_auth/
- [K4] https://docs.goauthentik.io/install-config/install/docker-compose/
- [K5] https://docs.goauthentik.io/customize/policies/types/reputation/

tinyauth
- [T1] https://tinyauth.app/docs/getting-started
- [T2] https://tinyauth.app/docs/reference/configuration
- [T3] https://tinyauth.app/docs/reference/headers
- [T4] `internal/service/auth_service.go`, https://github.com/tinyauthapp/tinyauth (main)
- [T6] `internal/controller/proxy_controller.go`, tinyauthapp/tinyauth

Cloudflare Access
- [C1] https://developers.cloudflare.com/cloudflare-one/access-controls/applications/http-apps/authorization-cookie/
- [C2] https://developers.cloudflare.com/cloudflare-one/access-controls/applications/http-apps/authorization-cookie/validating-json/
- [C3] https://developers.cloudflare.com/cloudflare-one/integrations/identity-providers/one-time-pin/
- [C4] https://developers.cloudflare.com/cloudflare-one/access-controls/applications/http-apps/self-hosted-public-app/

## Not checked

- Whether Pangolin, Authentik or tinyauth work when reached by bare IP or a
  `.local` name. Docs are silent; needs a live test.
- Authentik's default flow behaviour on repeated failures.
- Any Cloudflare limit on wrong one-time PINs.
- Caddy-based options (caddy-security, a forward-auth plugin). Outside this
  ticket's list, but relevant to the Traefik-or-Caddy choice.
