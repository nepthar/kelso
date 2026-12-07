---
type: grilling
status: closed
claimed_by: claude (with operator)
blocked_by: []
---

# A passcode over plain HTTP

## Question

`.local` names have no certificate, so `auth.local` and every `.local` app
host are plain HTTP. Does the gateway allow sign-in there, warn, or refuse?
Explain the mechanics first: a browser drops a `Secure` cookie from an
`http://` host, so the visitor session cookie and the host cookies set at
`/.kelso/callback` must lose `Secure` on `local`; anyone on the LAN can read
a passcode or cookie in flight. Check those browser facts inside this
ticket rather than as separate research.

## Raised before grilling

- From [How the gateway plugs into kelso](09-how-the-gateway-plugs-into-kelso.md):
  one provider entry per domain, `local` served over http.
- From [Where a visitor signs in](11-where-a-visitor-signs-in.md): one
  sign-in host per domain, host-only cookies linked by a one-time code.

## Resolution

Settled with the operator, 2026-12-07.

**Mechanics, checked.** `.local` names get no certificate, so the sign-in
host and app hosts on `local` are plain `http://`, and passcodes and cookies
cross the network readable. Chrome and Firefox (since 52) refuse to set a
`Secure` cookie from an `http://` page; only `localhost` is exempt, not
`.local`. Reading another device's traffic on home Wi-Fi takes deliberate
redirection (ARP spoofing, with free tools); on a guest or shared network it
is easier. Browsers already mark every `http://` page "Not secure". HTTPS on
the LAN means using the real domain there, which is the first-time setup
flow's question.

- **Passcodes are allowed on `local`.** The `auth.local` sign-in page says
  one plain line: "This connection isn't encrypted. Someone on this network
  could see what you type." An operator who wants nothing in the clear
  assigns gateway-access routes only to the real domain; no new switch.
- **Domain sign-in on `local` only when the gateway has no real domain.**
  With one, `auth.local` offers the passcode section only, plus "Sign in with
  your account at `auth.<domain>`", because a domain account is valid on both
  and a password sniffed on the LAN would work from the internet. Setup links
  are printed for the real domain when there is one. Without a real domain,
  domain sign-in stays on `local` with the same warning.
- **Cookies.** `HttpOnly` and `SameSite=Lax` everywhere; `Secure` on the
  real domain, off on `local`. Each domain keeps its own cookies and visitor
  sessions, so a cookie captured on `local` is worth only that browser's
  `local` sign-ins.

## Revised (2026-12-07)

- **Cookies on the real domain** use the `__Host-` prefix alongside `Secure`,
  `HttpOnly`, and `SameSite=Lax` (`__Host-kelso_gw`, `__Host-kelso_gw_host`),
  while `local` keeps plain cookie names without `Secure` (see
  [ticket 11](11-where-a-visitor-signs-in.md)). Domain accounts move to
  **Slice 2**, keeping this rule unchanged when they ship.
