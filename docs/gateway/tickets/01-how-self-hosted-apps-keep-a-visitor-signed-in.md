---
type: research
status: closed
claimed_by: research-agent
blocked_by: []
---

# How self-hosted apps keep a visitor signed in

## Question

For popular self-hosted apps, what can a reverse proxy in front of the app do
to sign a visitor in as a chosen app account, and which apps make good first
examples?

Cover at least Mealie, Jellyfin, Immich, Pi-hole, AdGuard Home, and the five or
so other most-used self-hosted web apps. For each:

- Where the signed-in state lives: a cookie, or a token the page's JavaScript
  keeps in browser storage and sends itself.
- Whether the app accepts a trusted header such as `Remote-User`, and how that
  is turned on.
- Whether it supports OIDC or another outside sign-in.
- Whether it has many accounts or a single admin account.
- How a session for a given account could be created from outside the app: an
  API, a command, a database row.
- Whether native and TV clients would still work with a gateway in front.

Start with a short plain-language primer on how browser sessions work
(cookies, browser storage, headers, what a proxy can and cannot change). The
operator is not a front-end developer and will decide from this.

End with a ranking of candidate first apps: one with many accounts, one with a
single admin account.

Findings: `../research/app-sessions.md`

## Resolution

Findings: [app-sessions.md](../research/app-sessions.md).

- A proxy can change headers and cookies. It cannot write browser storage.
- Trusted header (easiest): Paperless-ngx, Navidrome, Grafana, and Mealie
  (`REVERSE_PROXY_AUTH_ENABLED`; which release has it is unconfirmed).
- Cookie apps with no header (Immich): the gateway logs in and relays the cookie.
- Browser-storage apps with no header (Jellyfin, Home Assistant) are the hard
  case, and TV and native clients never pass a PIN page.
- Single admin: AdGuard Home takes Basic auth on every request; Sonarr has an
  `External` mode with login off; Pi-hole takes an `X-FTL-SID` header (untested).
- First apps, many accounts: Paperless-ngx, then Mealie. Single admin:
  AdGuard Home, then Sonarr.
