---
type: grilling
status: closed
claimed_by: claude (with operator)
blocked_by:
  - 19-a-passcode-over-plain-http.md
  - 21-who-can-use-the-admin-page.md
---

# The first-time setup flow

## Question

What does the operator see from loading `kelso-gw` to a working route with a
passcode on it? Settle whether the gateway must be given a domain, what it
offers on a LAN with none, how its `auth` route (the sign-in host) is
assigned on each domain, and the steps between `admin-link` and the first
visitor signing in.

## Raised before grilling

- From [A passcode over plain HTTP](19-a-passcode-over-plain-http.md):
  `local` is plain HTTP; HTTPS on the LAN means using the real domain there
  (LAN DNS for it, a DNS-01 certificate). Whether setup offers that is open.
- From [Who can use the admin page](21-who-can-use-the-admin-page.md): no
  temporary admin password; the operator starts with `kelso cmd kelso-gw
  admin-link`, and the admin page is HTTPS with a self-signed certificate.

## Resolution

Settled with the operator, 2026-12-07.

- **No domain is needed.** With only `local` the gateway is the LAN proxy,
  and passcodes and domain sign-in work over plain HTTP with the warning from
  [A passcode over plain HTTP](19-a-passcode-over-plain-http.md). A domain
  is added when the operator is ready.
- **The domain is a regular `[config]` key of `kelso-gw`, `domain`**, empty
  for LAN only. The gateway needs it before any route arrives, and cannot
  read kelso's `config.toml`. A route file naming a domain that is neither
  `local` nor `domain` is logged as an error and not served. The value is
  written twice, once for kelso's provider entry and once here; accepted.
- **Certificates: DNS-01 only, one wildcard** (`*.<domain>`), by Traefik's
  own ACME. No open port is needed, and it works for a domain used only on
  the LAN. `adv_config` gets `acme_email`, `dns_provider` (a name from
  Traefik's list) and `dns_api_token` (`secret = true`). Cloudflare is the
  one tested; others are the operator's risk. Making the domain reachable
  from the internet stays outside the gateway.
- **HTTPS on the LAN is documented, not set up.** A short section in the
  gateway's docs: a public DNS record to the host's LAN address (some
  routers block it) or the LAN's own DNS. `local` stays the zero-setup path.
- **The setup checklist**, in the post-load message and atop the admin page
  until done. Read-only: it names commands and runs none. The gateway ticks
  each step from its route files and database.
  1. `kelso route add-provider lan --kind gateway` (domain `local`), and
     the same for `domain` if set. Ticked with step 2, since the gateway
     cannot see provider entries. Names any missing certificate key.
  2. `kelso config kelso-gw route.auth=lan,home`: the sign-in host.
  3. Optional: make the gateway the default provider and move routes of
     loaded apps ([How the gateway plugs into kelso](09-how-the-gateway-plugs-into-kelso.md)).
  4. `kelso config mealie access=gateway route.main=lan`, and restart it.
  5. On the admin page, add a passcode to that app.
- **An app on a domain with no sign-in host** is not refused by kelso. The
  gateway serves a plain page on the app's host ("This app's sign-in host
  isn't set up. The operator runs `kelso config kelso-gw route.auth=…`.")
  and logs an error. Assigning `auth` automatically was rejected: kelso does
  not route the gateway's app on its own.
- **Open apps on the real domain** are listed on the admin page under
  "Anyone on the internet can reach these", as information only. Marked to
  rethink: it could be a footgun later (see the map's Out of scope).

