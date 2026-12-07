---
type: grilling
status: closed
claimed_by: claude (with operator)
blocked_by:
  - 01-how-self-hosted-apps-keep-a-visitor-signed-in.md
---

# Which apps prove the first slice

## Question

Which real, popular apps does the first slice sign visitors into? Pick one
with many accounts and one with a single admin account, from the research
ranking. Mealie is the operator's first guess; Pi-hole and AdGuard Home are
the single-admin guesses.

## Raised before grilling

- From [How the gateway signs a visitor into an app](05-how-the-gateway-signs-a-visitor-into-an-app.md):
  the first slice builds only the no login, header and credential sign-in
  levels, so both apps must sit on one of them. Paperless-ngx or Mealie
  (header), and AdGuard Home (credential) or Sonarr (no login), fit; Pi-hole
  and Immich need the session level, which is planned.

## Resolution

Settled with the operator, 2026-12-06.

**Mealie, header level.** Bump the bundle from v3.22.0 to the latest 3.x;
header sign-in first shipped in v3.29.0 (`REVERSE_PROXY_AUTH_ENABLED`,
username header `X-Forwarded-User` by default). The gateway also sends
`X-Mealie-Reverse-Proxy-Secret`, whose value is a kelso `auto` secret.
`REVERSE_PROXY_AUTH_SIGNUP_ENABLED` stays off: the operator creates Mealie's
accounts in Mealie, and a mapping to an account that doesn't exist is
refused by Mealie rather than creating a user.

**A test PIN on Mealie, pass through.** A second named PIN that lands on
Mealie's own login.

**AdGuard Home, credential level.** A new bundle (`adguard-pause` is a helper,
not AdGuard Home) with one admin user. The gateway adds Basic auth to every
request. AdGuard Home's wizard makes one user; its config allows a list of
equal admins.

**A copy of AdGuard Home, no login level.** A second, copied bundle whose
user list is empty, loaded under its own app id. Each bundle keeps exactly
one level; a level chosen by an operator setting was rejected.

**Several PINs per app** are in the first slice, replacing "may build just
one" from charting.

**Passed on.**

- To [The manifest's account interface](07-the-manifests-account-interface.md):
  the header level carries a name header plus an optional fixed secret header;
  the credential level needs AdGuard Home's password both as plain text for
  the gateway and as a bcrypt hash in the app's config.
- To [How the gateway plugs into kelso](09-how-the-gateway-plugs-into-kelso.md):
  the gateway must receive an app's `auto` secret (Mealie's proxy secret).
  The operator is sure it can be built.
- To [A visitor signed in end to end](13-a-visitor-signed-in-end-to-end.md):
  the apps above.

## Revised (2026-12-07)

- **Slice 1 is proved on Mealie alone** (`header` level, bumped to 3.29+,
  `X-Mealie-Reverse-Proxy-Secret`, signup off, several passcodes including a
  `pass_through` passcode). Because Mealie requires its proxy secret header,
  it remains safe when reachable directly at `<route_address>:<host_port>` on
  bare kelso or the LAN (hitting `ip:port` shows Mealie's normal login page).
- **AdGuard Home and its no-login copy are dropped from Slice 1** along with
  the `credential` and `no_login` levels. Jellyfin (`handoff`) is Slice 2.
