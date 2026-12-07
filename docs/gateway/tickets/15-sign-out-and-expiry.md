---
type: grilling
status: closed
claimed_by: Jordan Parker
blocked_by:
  - 11-where-a-visitor-signs-in.md
---

# Sign-out and expiry

## Question

How long does a visitor stay signed in, and what ends it? Decide the
lifetime of a visitor session and of its host cookies (fixed, sliding, or
both, and the defaults); whether a passcode sign-in and a domain sign-in last
the same; what signing out on the sign-in host ends besides the visitor session:
the app sessions the gateway started, cookies the session level set in the
browser, and storage a handoff page wrote; and whether the operator can end
a visitor's sign-ins, or every sign-in with one passcode, from the admin page.

## Raised before grilling

- From [Where a visitor signs in](11-where-a-visitor-signs-in.md): one
  visitor session per browser per domain, kept by the gateway; each app host
  has its own host-only cookie linked to it, so ending the visitor session
  invalidates them all at once.
- From [How the gateway signs a visitor into an app](05-how-the-gateway-signs-a-visitor-into-an-app.md):
  if an app session ends before the gateway sign-in, the visitor sees the
  app's own login. Sign-out could clear a handoff page's storage with
  `Clear-Site-Data` (inferred, untested), but only on the app's own host.
- From [The gateway's proxy and shape](08-the-gateways-proxy-and-shape.md)
  research: Traefik's `addAuthCookiesToResponse` can refresh a cookie on an
  allowed request, which sliding expiry would use.
- From [A visitor signed in end to end](13-a-visitor-signed-in-end-to-end.md):
  while signed in, the sign-in host sends a visitor straight back to the
  app, so there is no page to sign out from. Header-level apps can start
  their own long-lived app session (Mealie: 48 hours) that the gateway
  cannot end; the gateway cuts it off at the hop and, as decided there,
  expires every app cookie when `/.kelso/callback` links the host again.
  Whether an app's own sign-out button does anything under header or
  credential sign-in is untested.

## Resolution

Settled with the operator, 2026-12-07.

**Mechanics first.** The visitor session is a record the gateway keeps; the
browser's cookies (one on the sign-in host, one on each app host) only point
at it. Deleting the record cuts off every one of them at once, so lifetime is
enforced by the gateway, and a cookie's own expiry only decides when the
browser throws it away. An app session (Mealie's 48-hour token) is the app's
own cookie: the gateway cannot end it, only stop requests at the hop and
clear it at the next `/.kelso/callback`.

- **Lifetime.** Sliding: a visitor session ends after 14 days without use.
  No hard limit. One `adv_config` setting, the same for passcode and domain
  sign-ins. The gateway records "last seen" when the hop asks about a
  request, written at most once a minute. Host cookies are long-lived and
  never refreshed, so Traefik's `addAuthCookiesToResponse` is not needed.
- **An app session shorter than that.** Credential level: none to expire.
  Header level: expected to re-sign by itself, since Mealie's page calls
  `/api/auth/reverse-proxy` on load (untested past an expired token).
  Session and handoff levels would land on the app's login. **Wait and
  see** after a few apps are built; no manifest key for it now. The bias is
  a simple manifest.
- **Where a visitor signs out.** On the sign-in host. `auth.<domain>/`,
  opened directly, shows the signed-in page; the host sends a visitor back
  to an app only when the link carries `return=`. A domain sign-in reads
  "Signed in to `<domain>` as `<username>`". Passcode sign-ins, being per
  app, read one line each: "Signed in to `<app>` at `<domain>` with a
  passcode". Then a **Sign out** button. No list of every app the visitor
  can reach. No `/.kelso/sign-out` on app hosts: the gateway claims as
  little of an app's URL space as it can.
- **What signing out ends.** The visitor session only, and with it every
  host cookie. App sessions and storage a handoff page wrote stay in the
  browser but are unreachable past the hop; the next link clears the app's
  cookies, and a handoff page overwrites its storage. No `Clear-Site-Data`
  round trip to each app. Signing out is all or nothing; there is no
  sign-out from one app.
- **The operator ends sign-ins.** Deleting a passcode ends every sign-in
  made with it; disabling a domain account or changing its password ends
  its sign-ins. The admin page lists visitor sessions (method, apps, last
  seen, address, and the browser's user agent, shortened sensibly) with
  **End** on each and **End all sign-ins** per passcode. Changing a
  passcode's digits ends nothing.
- **A changed mapping** unlinks that app from every visitor session that
  uses it. The visitor session stays; the next request to that host goes
  back through the sign-in host and `/.kelso/callback`, which clears the
  app's cookies. Otherwise a browser linked as `admin` would stay `admin`
  in Mealie for up to 48 hours after the mapping became pass-through.
- **An app's own sign-out button** is not a real sign-out under header or
  credential sign-in (expected: it re-signs, or does nothing). Accepted, and
  noted for the guide for fitting an app.

**Passed on.**

- To the fog: whether an app session shorter than the visitor session needs
  handling (wait and see); whether how an app fits the gateway moves out of
  the manifest, which describes an app's security posture, into a second
  file; links to a visitor's apps on the sign-in host.
- To the guide for fitting an app: an app's own sign-out button under
  header or credential sign-in.

## Revised (2026-12-07)

- **Rotating a passcode ends all active sessions made with it** (matching
  domain-account password resets), rather than leaving existing visitors signed
  in for 14 sliding days.
