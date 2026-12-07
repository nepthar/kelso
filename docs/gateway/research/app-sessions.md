# How self-hosted apps keep a visitor signed in

Research for [ticket 01](../tickets/01-how-self-hosted-apps-keep-a-visitor-signed-in.md).
Read on 2026-12-06 from each app's official docs and the default branch of its
source. Facts carry a source number; the list is at the end.

Three labels are used throughout:

- **Confirmed**: read in the app's own docs or source.
- **Inferred**: follows from confirmed source, but nobody ran it. Test before
  relying on it.
- **Unconfirmed**: no primary source found.

Source was read on each project's default branch, not on a pinned release. A
released version can differ. Check the version kelso would ship.

## Primer: how a browser stays signed in

**HTTP has no memory.** Every request stands alone. "Signed in" means the
browser attaches some proof to every request, and the app checks it each time.
There are two common places the browser keeps that proof.

**1. A cookie.** The app answers the login with a `Set-Cookie` header. The
browser stores the value and attaches it to every later request to that
hostname, by itself. No JavaScript is needed. A cookie can be marked
`HttpOnly`, which means page JavaScript cannot read it; only the browser's
network layer sends it.

**2. Browser storage.** The login answer is JSON with a token in it. The
page's JavaScript saves the token in `localStorage` (a small per-site key and
value store) and adds it to each request itself, usually as an
`Authorization` header. The browser does nothing automatically. If the
JavaScript does not find the token in storage, it shows the login page, no
matter what the server would have accepted.

**What a proxy sees and can change.** The gateway sits in the middle of every
request and response. It can:

- Read, add, remove or replace any request header before the app sees it.
  This includes `Cookie`, `Authorization` and `Remote-User`.
- Read, add or remove any response header before the browser sees it. This
  includes `Set-Cookie`, so the gateway can plant a cookie in the browser.
- Make its own requests to the app, for example call the app's login API.
- Answer a request itself, for example with a PIN page.

**What a proxy cannot do.**

- It cannot write to `localStorage`. Only JavaScript running in a page on the
  app's hostname can. The gateway's one way in is to serve a small page of its
  own on that hostname whose script writes the storage keys and then redirects
  to the app. That works, but it depends on the app's private key names, which
  can change with any release.
- It cannot stop the app's JavaScript from deciding on its own that nobody is
  signed in.
- It cannot help a native or TV app. Those are not browsers. They cannot show
  a PIN page, and most cannot send an extra header.

**The four ways a gateway can sign a visitor in**, easiest first:

| Way | What the gateway does | Needs from the app |
|---|---|---|
| A. Trusted header | Adds `Remote-User: family` to each request. | A setting that makes the app believe the header. |
| B. Injected credential | Adds a fixed `Authorization` or token header to each request. | An API that accepts a per-request credential, and a page that does not also insist on its own login. |
| C. Cookie relay | Calls the app's login API itself, then passes the app's `Set-Cookie` on to the browser. | Cookie-based sessions, and a stored password for the account. |
| D. Storage seeding | Gets a token from the app, then serves a script page that writes it to `localStorage`. | A way to get a token for the account. Fragile. |

Way A needs no stored password. Ways C and D need the gateway to hold a
password or to have some other way of getting a token for the account.

**The one rule for way A.** The app believes whoever sends the header. So the
gateway must strip any `Remote-User` header the visitor sent, and the app must
be reachable only through the gateway. Every app's docs repeat this warning
[P1][N1][M1].

## Per-app table

| App | Where sign-in lives | Trusted header | OIDC | Accounts | Session from outside | Native / TV clients |
|---|---|---|---|---|---|---|
| **Mealie** | Cookie `mealie.access_token`, readable by JavaScript. Server also accepts a bearer header. | Yes: `REVERSE_PROXY_AUTH_ENABLED`. Release version unconfirmed. | Yes | Many | Login API sets the cookie; long-lived API tokens | No official app. API tokens for scripts. |
| **Jellyfin** | `localStorage`. Token sent in an `Authorization: MediaBrowser` header. | No | No, in core | Many | Password login API; Quick Connect (inferred) | Many. They talk to the API directly and would not pass a PIN page. |
| **Immich** | `HttpOnly` cookie `immich_access_token`. | No | Yes | Many | Password login API; per-user API keys | Mobile app. Custom headers in the app are unconfirmed. |
| **Pi-hole** (v6) | `HttpOnly` cookie `sid`, plus a CSRF token. Also accepts an `X-FTL-SID` header. | No | No | One password, no usernames | `POST /api/auth` returns a session id | None official. |
| **AdGuard Home** | `HttpOnly` cookie `agh_session`. Also accepts HTTP Basic auth. | No | No | A list of users, all equal admins | `POST /control/login`; or Basic auth on each request | None official. |
| **Paperless-ngx** | Django session cookie. | Yes: `PAPERLESS_ENABLE_HTTP_REMOTE_USER` | Yes | Many | Header; `PAPERLESS_AUTO_LOGIN_USERNAME`; API tokens | Third-party apps use API tokens. |
| **Navidrome** | `localStorage` key `token`. | Yes: `ND_EXTAUTH_TRUSTEDSOURCES` | No | Many | Header, with auto-created users | Subsonic apps. They keep working if `/rest/*` skips the gateway. |
| **Grafana** | Cookie `grafana_session`. | Yes: `[auth.proxy]` | Yes | Many | Header | Not relevant. |
| **Home Assistant** | `localStorage` key `hassTokens`; also a WebSocket. | No | Not in the docs read | Many | Long-lived tokens; trusted networks | Companion apps use their own OAuth-style flow. |
| **Nextcloud** | Cookies in the browser; app passwords for clients. | Not in core (unconfirmed for add-ons) | Yes, by an add-on app (unconfirmed, docs page not found) | Many | App passwords | Desktop and mobile clients use a browser login flow. |
| **Sonarr / Radarr** | Cookie after a login form. | No header. `External` mode switches login off. | Sonarr's dev branch lists `Oidc` | One | Not needed in `External` mode; API key | Third-party apps use the API key. |
| **Vaultwarden** | Tokens plus an encryption key derived from the master password. | No | Yes | Many | Not possible. See below. | Bitwarden clients. |

## Per-app notes

### Mealie

- Login is `POST /api/auth/token`. It returns a JSON token and also sets the
  cookie `mealie.access_token`. The cookie is deliberately not `HttpOnly`,
  because the page's JavaScript reads it to build its `Authorization` header
  [M2]. Confirmed.
- The server looks for a bearer `Authorization` header first and falls back to
  the cookie [M3]. Confirmed.
- Sessions last `TOKEN_TIME` hours, default 48 [M1]. Confirmed.
- **Trusted header.** The config docs list `REVERSE_PROXY_AUTH_ENABLED`,
  `REVERSE_PROXY_AUTH_HEADER` (default `X-Forwarded-User`),
  `REVERSE_PROXY_AUTH_SIGNUP_ENABLED`, and a shared secret the proxy must send
  in `X-Mealie-Reverse-Proxy-Secret` [M1]. The source has a matching
  `GET /api/auth/reverse-proxy` endpoint that reads the header, signs that
  user in and sets the cookie [M2]. An unknown user is refused unless signup
  is on; an auto-created user is never an admin [M4]. Confirmed in docs and
  source.
- **Unconfirmed:** which release first shipped this. A search found only an
  old feature request, and no docs page of its own. It may be recent. Also
  unconfirmed: whether the web page calls that endpoint by itself, or the
  gateway must call it and relay the cookie.
- OIDC is built in (`OIDC_AUTH_ENABLED` and friends) [M1]. LDAP too.
- Users can create long-lived API tokens at `/user/profile/api-tokens` [M5].
- Ways that fit: A if the release has it; otherwise C (gateway logs in with a
  stored password and relays the cookie).

### Jellyfin

- The web client keeps its token in `localStorage` under
  `jellyfin_credentials` [J1] and sends it in an
  `Authorization: MediaBrowser Token="..."` header [J2]. No cookie is
  involved. Confirmed. (The key name comes from the project's own pull
  request and security advisory, not from reading today's source file.)
- No trusted-header setting and no OIDC in the server. SSO exists only as a
  third-party plugin. Unconfirmed from a primary source, but nothing in the
  docs or controllers read shows either.
- A token comes from `POST /Users/AuthenticateByName` with a username and
  password. No endpoint mints a token for another user without a password
  [J3]. Confirmed.
- **Quick Connect route (inferred).** A device asks for a code; a signed-in
  user approves it; the device then trades its secret for a token [J4]. The
  approve call takes an optional `userId`, and an administrator may name
  another user [J5][J6]. An API key counts as an administrator [J7]. So the
  gateway, holding an admin API key, could start a Quick Connect, approve it
  for `family`, and collect a token for `family` with no password stored.
  Nobody has run this. Quick Connect is on by default [J4].
- The server allows one token per device id [J2]. The gateway would need a
  device id per visitor.
- Either way the token must reach `localStorage`, so this is way D.
- Native and TV apps (Android TV, Roku, Swiftfin and others [J4]) call the API
  directly. A PIN page in front breaks them. They need the API paths to skip
  the gateway's sign-in and rely on Jellyfin's own login.

### Immich

- Login sets three cookies. `immich_access_token` holds the session and is
  `HttpOnly`. `immich_is_authenticated` is readable by JavaScript so the page
  knows its state. `immich_auth_type` records how the visitor signed in. All
  last 400 days [I1][I2]. Confirmed.
- The server also accepts the token in the headers `x-immich-user-token`,
  `x-immich-session-token` or a bearer `Authorization`, and API keys in
  `x-api-key` [I1][I3]. Confirmed.
- Session tokens are stored as SHA-256 hashes [I3]. Writing a session row by
  hand is therefore possible in principle but not a supported route.
- No trusted-header setting. OIDC is built in, with auto-register and
  auto-launch [I4]. Confirmed.
- Each user can create API keys with limited permissions [I5][I3].
- Way that fits: C (gateway logs in with a stored password and relays all
  three cookies). Way B with an API key is inferred to fail for the web page,
  since the page checks `immich_is_authenticated`.
- Mobile app: logs in against the server URL [I6]. A "custom proxy headers"
  setting in the app is reported by third parties only. Unconfirmed.
- Immich cannot be served under a sub-path [I7].

### Pi-hole (v6)

- One password and no usernames. Login is `POST /api/auth` with the password.
  The answer holds a session id (`sid`), a CSRF token and a lifetime [H1].
  Confirmed.
- The `sid` can be sent four ways: in the URL, in the body, in an `X-FTL-SID`
  header, or in a `sid` cookie. With the cookie, a CSRF token header is also
  required [H1]. The cookie is `HttpOnly`, `SameSite=Lax` [H2]. Confirmed.
- An application password can be used in place of the real one. Making a new
  one ends all sessions [H3].
- With no password set, no login is needed, but the server then answers only
  requests for its own known hostnames [H1][H4].
- The number of sessions is capped by config; a full table refuses new logins
  [H1][H4]. Sessions expire after idle time and each request extends them.
- **Conflicts between docs and source, both noted:** the docs name the CSRF
  header `X-FTL-CSRF` [H1]; the source as read today checks `X-CSRF-TOKEN`
  [H4]. The docs say a session is bound to the client's address [H1]; the
  source as read stores the address but does not compare it [H4]. Test both.
- Ways that fit: B, inferred. The gateway logs in once and adds `X-FTL-SID`
  to every request. The source checks the header before the cookie and asks
  for a CSRF token only when the id came from a cookie [H4]. Whether the HTML
  pages accept the header as the API does is untested.
- Behind the gateway, Pi-hole sees every visitor as the gateway's address.

### AdGuard Home

- Login is `POST /control/login` with `name` and `password`. It sets the
  `HttpOnly` cookie `agh_session` [A1]. Confirmed.
- It also accepts HTTP Basic auth on any request when no cookie is present
  [A1]. The OpenAPI file declares Basic auth as the API's scheme [A2].
  Confirmed.
- `users` in `AdGuardHome.yaml` is a list of name and bcrypt hash. An empty
  list switches login off [A3][A1]. There are no roles; every user is an
  admin.
- `trusted_proxies` affects only which address is logged. It is not a sign-in
  feature [A1]. No OIDC.
- Failed logins are counted against the connecting address [A1]. Behind the
  gateway that is the gateway. One wrong stored password could lock everyone
  out.
- Way that fits: B. The gateway adds `Authorization: Basic ...` to every
  request. This is the simplest confirmed case found.

### Paperless-ngx

- A Django app: an ordinary session cookie, default life two weeks,
  optional name prefix [P1]. Confirmed.
- `PAPERLESS_ENABLE_HTTP_REMOTE_USER=true` makes it trust a `Remote-User`
  header. The header name is configurable. A separate switch,
  `PAPERLESS_ENABLE_HTTP_REMOTE_USER_API`, does the same for the API [P1].
  Confirmed.
- `PAPERLESS_AUTO_LOGIN_USERNAME` signs every visitor in as one named user
  [P1]. That suits "one PIN, one account" with no header at all.
- `PAPERLESS_LOGOUT_REDIRECT_URL` sends a visitor back to the gateway after
  sign-out [P1].
- OIDC through `PAPERLESS_SOCIALACCOUNT_PROVIDERS` [P1].
- The API also takes Basic auth and per-user tokens [P2].
- Unconfirmed: whether an unknown name in the header creates a user.
- Way that fits: A.

### Navidrome

- The web page keeps its token in `localStorage` under `token` [N2].
- Setting `ND_EXTAUTH_TRUSTEDSOURCES` to the gateway's address range turns on
  header sign-in. The header defaults to `Remote-User`. An unknown user is
  created with a random password. The first user ever created is an admin
  [N1]. Confirmed.
- Even though the page uses `localStorage`, way A works here: the app itself
  hands the page a token when the header is present. This shows that
  `localStorage` apps are not all hard; it depends on the app's support.
- Subsonic apps: if the header is present the app ignores their own
  credentials; if absent it uses them. The docs suggest letting `/rest/*` skip
  the proxy's sign-in. Shared links under `/share/*` must skip it too [N1].
- Older option names (`ND_REVERSEPROXY...`) are unconfirmed.

### Grafana

- `[auth.proxy]` trusts a header (`X-WEBAUTH-USER` in the sample), creates
  unknown users by default, and can limit which addresses may send it [G1].
- Session cookie `grafana_session`, 7 days idle, 30 days at most [G2].
- OIDC as "Generic OAuth" [G2]. Way A.

### Home Assistant

- Tokens live in `localStorage` under `hassTokens` [HA1]. The page gets a
  short access token and a refresh token, and sends the access token on HTTP
  and inside a WebSocket message [HA2].
- Providers: local accounts, trusted networks (no password from listed
  addresses) and a command-line check. No header sign-in or OIDC appears on
  the providers page [HA3].
- A trusted network cannot also be a trusted proxy [HA3]. That rules out the
  obvious trick of trusting the gateway's address.
- Long-lived tokens last ten years [HA2].
- Way D only. A poor first example.

### Nextcloud

- Native clients open a browser login flow and receive a per-device app
  password [NC1]. Confirmed.
- OIDC and command-line creation of app passwords: the docs pages were not
  found today. Unconfirmed.
- Large and many-sided. A poor first example.

### Sonarr / Radarr

- One username and password. Login has been mandatory since v4 [S1].
- `<AuthenticationMethod>External</AuthenticationMethod>` in `config.xml`
  switches the app's own login off. It can only be set in the file. The wiki
  says it is meant for an outside sign-in in front [S1]. Confirmed.
- `AuthenticationRequired` can be `DisabledForLocalAddresses` [S1].
- Sonarr's development branch lists an `Oidc` method [S2]. Not in a release
  that was checked.
- Removing the `AuthenticationMethod` line resets a lost password [S3].
- Way that fits: none needed. The gateway is the only door.

### Vaultwarden

- SSO exists, but "a master password will still be required and not
  controlled by the SSO" [V1]. The vault is encrypted with a key made from
  that password in the client.
- No gateway can sign a visitor in. Pass-through to the app's own login is the
  only mapping that makes sense.

## What this means for the gateway's design

- **A header app needs one manifest fact:** the header name. Paperless-ngx,
  Navidrome, Grafana and (version permitting) Mealie all fit.
- **"Switch the app's login off" is a real mapping** for single-admin apps:
  Sonarr `External`, AdGuard Home with no users, Pi-hole with no password.
  The app must then be unreachable except through the gateway.
- **A stored credential the gateway injects** covers AdGuard Home (Basic) and
  probably Pi-hole (`X-FTL-SID`), without changing the app.
- **Cookie relay** covers Immich and Mealie but needs a stored password per
  mapped account.
- **Storage seeding** is the only route into Jellyfin and Home Assistant. It
  ties the bundle to the app's private storage layout.
- **Native and TV clients never pass a PIN page.** Each bundle needs a way to
  say which paths skip gateway sign-in and fall through to the app's own
  login (Jellyfin's API, Navidrome's `/rest/*`, Immich's `/api`).
- **Sign-out and lockout need thought.** Apps count failed logins against the
  gateway's address, and Pi-hole caps sessions.

## Ranking: candidate first apps

### Many accounts

1. **Paperless-ngx.** Header sign-in is documented, old and stable. It also
   has a one-line "always this user" setting and a logout redirect. Plain
   cookie session. Widely used.
2. **Mealie.** The operator's first thought, and it now has a header endpoint
   with a shared secret, plus a cookie-relay fallback. Held to second only
   because the release that carries header sign-in is unconfirmed. If the
   shipped version has it, Mealie is an equal first choice.
3. **Navidrome.** Header sign-in with `Remote-User` as the default name. Also
   the cleanest case of native clients living beside a gateway.
4. **Immich.** No header. Cookie relay with a stored password. A good second
   example because it proves the non-header path.
5. **Jellyfin.** The hardest: storage seeding, a private storage layout, and
   TV clients. Worth designing for, not worth starting with.

### Single admin account

1. **AdGuard Home.** The gateway adds one Basic auth header. Confirmed in
   source and in the OpenAPI file. No app change needed.
2. **Sonarr / Radarr.** `External` mode. Simplest of all, but it proves
   "login off", not "signed in as".
3. **Pi-hole.** Works on paper by injecting `X-FTL-SID`, but needs the gateway
   to keep a session alive, and the docs and source disagree on two details.

## Sources

Mealie
- [M1] Backend configuration: https://mealie.io/documentation/getting-started/installation/backend-config/
- [M2] `mealie/routes/auth/auth.py`: https://github.com/mealie-recipes/mealie/blob/mealie-next/mealie/routes/auth/auth.py
- [M3] `mealie/core/dependencies/dependencies.py`: https://github.com/mealie-recipes/mealie/blob/mealie-next/mealie/core/dependencies/dependencies.py
- [M4] `reverse_proxy_provider.py`: https://github.com/mealie-recipes/mealie/blob/mealie-next/mealie/core/security/providers/reverse_proxy_provider.py
- [M5] API usage: https://mealie.io/documentation/getting-started/api-usage/

Jellyfin
- [J1] jellyfin-web pull request 361 (storage key name): https://github.com/jellyfin/jellyfin-web/pull/361
- [J2] API authorization notes by a Jellyfin maintainer: https://gist.github.com/nielsvanvelzen/ea047d9028f676185832e51ffaf12a6f
- [J3] `UserController.cs`: https://github.com/jellyfin/jellyfin/blob/master/Jellyfin.Api/Controllers/UserController.cs
- [J4] Quick Connect docs: https://jellyfin.org/docs/general/server/quick-connect/
- [J5] `QuickConnectController.cs`: https://github.com/jellyfin/jellyfin/blob/master/Jellyfin.Api/Controllers/QuickConnectController.cs
- [J6] `RequestHelpers.cs`: https://github.com/jellyfin/jellyfin/blob/master/Jellyfin.Api/Helpers/RequestHelpers.cs
- [J7] `CustomAuthenticationHandler.cs`: https://github.com/jellyfin/jellyfin/blob/master/Jellyfin.Api/Auth/CustomAuthenticationHandler.cs

Immich
- [I1] `server/src/enum.ts`: https://github.com/immich-app/immich/blob/main/server/src/enum.ts
- [I2] `server/src/utils/response.ts`: https://github.com/immich-app/immich/blob/main/server/src/utils/response.ts
- [I3] `server/src/services/auth.service.ts`: https://github.com/immich-app/immich/blob/main/server/src/services/auth.service.ts
- [I4] OAuth docs: https://docs.immich.app/administration/oauth
- [I5] CLI docs (API keys): https://docs.immich.app/features/command-line-interface
- [I6] Mobile app docs: https://docs.immich.app/features/mobile-app
- [I7] Reverse proxy docs: https://docs.immich.app/administration/reverse-proxy

Pi-hole
- [H1] API authentication docs: https://docs.pi-hole.net/api/auth/
- [H2] `src/api/auth.h`: https://github.com/pi-hole/FTL/blob/master/src/api/auth.h
- [H3] API spec, auth: https://github.com/pi-hole/FTL/blob/master/src/api/docs/content/specs/auth.yaml
- [H4] `src/api/auth.c`: https://github.com/pi-hole/FTL/blob/master/src/api/auth.c

AdGuard Home
- [A1] `internal/home/authhttp.go` and `auth.go`: https://github.com/AdguardTeam/AdGuardHome/blob/master/internal/home/authhttp.go
- [A2] `openapi/openapi.yaml`: https://github.com/AdguardTeam/AdGuardHome/blob/master/openapi/openapi.yaml
- [A3] Configuration wiki (marked outdated by its authors): https://github.com/AdguardTeam/AdGuardHome/wiki/Configuration

Paperless-ngx
- [P1] `docs/configuration.md`: https://github.com/paperless-ngx/paperless-ngx/blob/main/docs/configuration.md
- [P2] `docs/api.md`: https://github.com/paperless-ngx/paperless-ngx/blob/main/docs/api.md

Navidrome
- [N1] Externalized authentication: https://www.navidrome.org/docs/usage/integration/authentication/
- [N2] `ui/src/authProvider.js`: https://github.com/navidrome/navidrome/blob/master/ui/src/authProvider.js

Grafana
- [G1] Auth proxy: https://grafana.com/docs/grafana/latest/setup-grafana/configure-access/configure-authentication/auth-proxy/
- [G2] Configure authentication: https://grafana.com/docs/grafana/latest/setup-grafana/configure-access/configure-authentication/

Home Assistant
- [HA1] `src/common/auth/token_storage.ts`: https://github.com/home-assistant/frontend/blob/dev/src/common/auth/token_storage.ts
- [HA2] Authentication API: https://contributors.home-assistant.io/core/internals/auth-api/
- [HA3] Authentication providers: https://www.home-assistant.io/docs/authentication/providers/

Nextcloud
- [NC1] Login flow: https://docs.nextcloud.com/server/latest/developer_manual/client_apis/LoginFlow/index.html

Sonarr
- [S1] Servarr wiki, Sonarr v4 FAQ: https://github.com/Servarr/Wiki/blob/master/sonarr/faq-v4.md
- [S2] `AuthenticationType.cs`: https://github.com/Sonarr/Sonarr/blob/develop/src/NzbDrone.Core/Authentication/AuthenticationType.cs
- [S3] Servarr wiki, Sonarr FAQ: https://github.com/Servarr/Wiki/blob/master/sonarr/faq.md

Vaultwarden
- [V1] SSO wiki page: https://github.com/dani-garcia/vaultwarden/wiki/Enabling-SSO-support-using-OpenId-Connect
