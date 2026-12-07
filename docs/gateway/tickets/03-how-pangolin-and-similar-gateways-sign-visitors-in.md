---
type: research
status: closed
claimed_by: research-agent
blocked_by: []
---

# How Pangolin and similar gateways sign visitors in

## Question

How do existing self-hosted gateways handle the things this gateway will do,
and what should be copied or avoided?

Cover Pangolin first (its PIN code, password, and header authentication per
resource), then Authelia, Authentik's proxy provider, tinyauth, and Cloudflare
Access. For each:

- The sign-in methods on offer and what each protects (one app, or all).
- Whether it can sign the visitor into the app behind it, and how: trusted
  headers, injected basic auth, anything stronger.
- Where the visitor signs in (the app's own host, or one shared host) and how
  the session is carried between apps.
- How it behaves with no domain or no TLS.
- How the operator sets it up for the first time.
- Its rate limiting or lockout on sign-in attempts.

Findings: `../research/prior-art.md`

## Resolution

Findings: [../research/prior-art.md](../research/prior-art.md) (2026-12-06).

- Pangolin is the only one with a per-app PIN (six digits), but a PIN there
  carries no identity. No product maps a shared secret to an app account.
- All but Cloudflare sign the visitor into the app with `Remote-User` style
  trusted headers. Authentik and tinyauth can also inject basic auth.
- Pangolin signs in on a separate host and passes a 30-second token back in
  the URL; Authelia and tinyauth use one parent-domain cookie, which fails on
  `.local`.
- Authelia and Cloudflare refuse to work without a domain and TLS. Pangolin
  and tinyauth can issue a non-`Secure` cookie over HTTP.
- Copy: Pangolin's throttle (15 per 15 minutes per address and app), its
  setup token in the log, and its stock-proxy-plus-service shape.
- Avoid: username-keyed lockout, parent-domain-only sessions, hand-written
  config before first start.
