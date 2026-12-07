---
type: grilling
status: closed
claimed_by: claude-session
blocked_by:
  - 02-traefik-or-caddy-as-the-gateways-proxy.md
---

# The gateway's proxy and shape

## Question

Traefik or Caddy, and stock image plus gateway service or a custom build? The
working assumption is a stock image with a gateway service beside it. What
language is the gateway service written in, and how many run units does the
bundle have?

## Resolution

Decided with the operator, 2026-12-07.

- **Traefik v3.8, stock image**, pinned by digest, with ForwardAuth to our
  own service. No plugin and no custom proxy build.
- **The gateway service is Python**, laid out like kelso-ui: FastAPI and
  Jinja on the stock `uv` image, source in an `app` volume, so no image is
  built or published. If the ForwardAuth hop proves slow in "A visitor
  signed in end to end", revisit then.
- **Two run units.** `[run.main]` is the gateway service; `[run.proxy]` is
  stock Traefik and owns host ports 80 and 443. They share one volume.
- **The gateway service is the only writer of Traefik's config.** Its own
  readable state is the source; Traefik's watched folder is derived output,
  rebuilt from that state on start and safe to delete. Kelso talks to the
  gateway as a route provider (`register_route` / `unregister_route`), never
  to Traefik's files.
- **Only routes of apps whose access is not `open` get the ForwardAuth
  hop.** `open` apps, and every app on a gateway with no sign-in method (the
  plain LAN proxy), go straight to the app, so the LAN proxy keeps working
  while `main` is down. The throttle is Traefik's own middleware and needs no
  hop.
- **One `main` process serves three things**: the ForwardAuth endpoint, on
  the app's internal network only and never published as a route; the
  sign-in page; and the admin page, as one route with `admin = true`. Where
  the sign-in page sits on a visitor's URL is left to "Where a visitor signs
  in".

