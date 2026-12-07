---
type: research
status: closed
claimed_by: research-agent
blocked_by: []
---

# Traefik or Caddy as the gateway's proxy

## Question

Which of Traefik and Caddy is the better base for the gateway, and in which
shape: a stock image with a small gateway service beside it that the proxy
asks about each request, or a custom build with the logic compiled in?

Compare, from current primary docs:

- Forward auth: what the auth service receives, what it can change on the
  request sent to the app and on the response sent to the visitor (headers,
  cookies, redirects).
- Rewriting request and response headers per route.
- Rate limiting: a global token bucket per route, and what keys a bucket can
  use later.
- DNS-01 wildcard certificates: which DNS hosts work in the official image
  with no custom build.
- Serving plain HTTP for `.local` names beside HTTPS for a real domain.
- Being reconfigured while running, from one file per route, with no restart.
- Writing a plugin: language, build, how much upstream tracking it costs.
- Per-request cost of forward auth against a compiled-in plugin.
- Image size, memory, arm64 (Raspberry Pi).

"Better" means less code of ours, more readable code, or business logic that
is simpler to express. The host is a single homelab machine, not a fleet.

Findings: `../research/proxy-base.md`

## Resolution

Traefik (v3.8), stock image, with a small gateway service asked through
ForwardAuth. The stock image already has a token-bucket rate limiter, DNS-01
for about 250 DNS hosts, a watched directory of route files, and forward auth
that can set headers on the request and cookies on the response. Caddy (2.11)
has no rate limiter and no DNS provider in its official image, so it needs a
custom build per DNS host, and a `caddy reload` after each route change. The
gateway needs its own service anyway (sign-in page, admin, state), so a
plugin saves little. Open points for the prototype: one global bucket per
route in Traefik (keyed on host), and forward auth cannot replay an app login.

Findings: [research/proxy-base.md](../research/proxy-base.md)
