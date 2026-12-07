---
type: grilling
status: closed
claimed_by: claude (with operator)
blocked_by:
  - 20-domain-accounts.md
---

# Who can use the admin page

## Question

After first run, how is the gateway's admin route protected, and how does
the operator get back in after losing the admin password? Is the admin a
domain account with an admin flag (so the admin route is an app whose access
is `gateway`, mapped to admin accounts, and recovery is domain-account
recovery), or a password of its own apart from visitors?

## Raised before grilling

- Settled while charting: first run writes a temporary admin password to the
  gateway's log, found with `kelso logs` or kelso-ui.
- The gateway holds kelsod's `kelso.admin` access
  ([How the gateway runs an app's account commands](10-how-the-gateway-runs-an-apps-account-commands.md)),
  so its admin page is worth guarding well.
- From [Domain accounts](20-domain-accounts.md): domain accounts are managed
  only by `kelso-gw` commands in the first version, with no disable and no
  self-service password change; a reset is `reset-password`'s setup link.

## Resolution

Settled with the operator, 2026-12-07. The question's premise (an admin
password, of its own or on a domain account) was dropped.

- **No admin password.** `kelso cmd kelso-gw admin-link` prints a one-time
  link to the admin page, valid 10 minutes, that starts an admin session in
  that browser. The admin is whoever can run kelso commands, who already
  controls kelso and so everything the gateway's `kelso.admin` access
  reaches. Nothing to lose, so recovery is the same command. This replaces
  the temporary admin password written to the log at first run (settled
  while charting). The post-load message and the admin page's "not signed
  in" screen name the command.
- **An admin session** ends after 12 hours without use and has a **Sign
  out** button. Kept in `gateway.db`, apart from visitor sessions. The link
  is single-use; the copy in the command's run log is dead once used or
  expired.
- **The admin page is always HTTPS**, also at `https://<host>:<port>` with no
  route provider. The gateway service makes a self-signed certificate once
  and keeps it in its `data` volume, so the browser's exception survives
  restarts; the route is `scheme = "https"`. The operator gets a certificate
  warning, which is accepted. Its cookie is always `Secure`. Publishing the
  admin route on the real domain stays the operator's choice through kelso.

## Revised (2026-12-07)

- **`kelso-gw` now uses `gateway.sock` (`kelso.gateway`) rather than
  `kelso.admin`** (see [ticket 10](10-how-the-gateway-runs-an-apps-account-commands.md)).
  `admin-link` remains unchanged — it is still clean, passwordless, and tied to
  whoever can run kelso commands.
- **Two listeners on `main`:** HTTP `:8000` (internal only, for ForwardAuth and
  `auth.<domain>`) and HTTPS `:8443` (self-signed cert, declared as
  `[run.main.routes] main = { port = "8443", scheme = "https", admin = true }`,
  so `${routes.main}` supplies the URL `admin-link` prints). When published
  through Traefik, that upstream uses `insecureSkipVerify`.
- Admin state-changing POSTs enforce the same `Origin` check as `auth`.

