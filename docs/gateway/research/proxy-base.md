# Proxy base: Traefik or Caddy

Research for [ticket 02](../tickets/02-traefik-or-caddy-as-the-gateways-proxy.md),
done 2026-12-06 against primary sources. Versions checked: Traefik v3.8.0 and
Caddy 2.11.9, the `latest` tags on Docker Hub that day. Source code was read
on Traefik's `v3.6` branch and Caddy's `master`; where a fact comes from
source and not from the v3.8 docs, it says so.

Each fact carries a source tag like [T1]; the list is at the end. A fact
marked **unconfirmed** was not found stated in a primary source.

## Recommendation

**Traefik, stock image, with a small gateway service beside it that Traefik
asks through ForwardAuth.** The working assumption on the map holds.

Why Traefik:

- Everything the first slice needs is in the official image: a token-bucket
  rate limiter, DNS-01 for about 250 DNS hosts, a watched directory of route
  files, and forward auth that can set cookies on the visitor's response.
- Caddy's official image has no rate limiter and no DNS provider at all [C7].
  Both need a custom build with `xcaddy`, and each operator's DNS host is a
  different build. That is a build pipeline of ours, or a fat image of ours
  with many providers compiled in, to keep current with Caddy releases.
- Routes as one file each, picked up with no command, is Traefik's file
  provider as documented [T4]. Caddy needs a `caddy reload` after each change
  [C5][C9].

Why a separate service and not a plugin:

- The gateway needs its own HTTP service in any shape: the sign-in page, the
  admin route, state files, and commands sent to kelsod. The forward auth
  check is one more endpoint on that service. A plugin does not remove the
  service's code; it moves one function of it into the proxy's process.
- A Traefik plugin is the weakest option: interpreted Go, dependencies
  vendored, logging by writing to stdout, loaded only at startup [T6][T7].
- A Caddy plugin is ordinary compiled Go and pleasant to write [C8], but it
  makes the custom build permanent and ties our code to Caddy's internal Go
  interfaces.
- The contract with forward auth is small and readable: a GET with
  `X-Forwarded-*` headers in, a status plus headers out.

**Strongest counter-argument.** With Caddy, if we accept a custom build
anyway, the whole gateway could be one Go binary in one container: proxy,
sign-in, admin and rate limiting in one process, with no per-request hop and
no header contract to keep in step. Caddy's route language is also more
expressive than Traefik's middlewares (placeholders in header values, regex
replace, response matchers [C4]), so odd per-app rules are simpler to write.
This loses to Traefik only because of the DNS provider and rate limiter
builds. If kelso later ships its own gateway image anyway, the balance moves
toward Caddy.

## Side by side

| Point | Traefik v3.8 | Caddy 2.11 |
|---|---|---|
| Forward auth: what the service receives | A GET by default (the original method with `preserveRequestMethod`), all request headers unless `authRequestHeaders` filters them, plus `X-Forwarded-Method`, `-Proto`, `-Host`, `-Uri`, `-For`. Body only with `forwardBody`, which breaks streaming. [T1][T2] | Always a GET to a fixed `uri`, the original request headers, plus `X-Forwarded-Method` and `X-Forwarded-Uri` and the usual `X-Forwarded-*` that `reverse_proxy` sets. Body is never sent. [C1][C2] |
| Forward auth: allowed (2xx) | Headers named in `authResponseHeaders` (or matching `authResponseHeadersRegex`) are copied onto the request to the app, replacing the visitor's values. Cookies named in `addAuthCookiesToResponse` are added to the visitor's response. [T1][T2] | Headers named in `copy_headers` are copied onto the request to the app, with renaming (`Before>After`). The visitor's own value is always deleted first, even if the service sends none. [C1][C2] Setting a cookie on the visitor's response in this case has no option; it would need the expanded `reverse_proxy` form. **Unconfirmed** that it works. |
| Forward auth: refused (non-2xx) | The service's status, all its headers (so `Set-Cookie` and `Location` too) and its body go to the visitor. `authSigninURL` can redirect on 401. [T1][T2 for the header copy] | The service's response is copied back to the visitor; the docs name redirecting to a login page as the usual use. [C1][C2] |
| Header rewriting per route | `headers` middleware: `customRequestHeaders` and `customResponseHeaders` add, overwrite, or remove (empty value). Static values only in the docs. Attached per router. [T3] | `header` and `request_header`: set, add, delete with wildcards, default, regex replace, deferred, conditional on the response, with placeholders. [C4] |
| Rate limiting | Built in. Token bucket: `average` per `period`, `burst`. [T5] | Not in the official build [C7]. `mholt/caddy-ratelimit` needs `xcaddy`; it is a sliding window, not a token bucket, and "not an official repository" of the Caddy organization. [C6] |
| One global bucket per route | No constant-key option is documented. `sourceCriterion.requestHost` gives one bucket per host name, which is one per route when a route is one host. Buckets are per middleware instance (source: key is prefixed with the middleware name [T5b]). A route with two names (`.local` and a domain) would get two buckets; **unconfirmed** workaround: key on a header that a `headers` middleware sets first. | A static `key` gives one bucket for the whole zone, which is exactly a global bucket. [C6] |
| Bucket keys later | Client IP (with depth and IPv6 subnet), any request header, or host. One criterion per middleware. [T5] | Any placeholder: client IP, header, cookie, path and more, with IP prefix grouping. [C6] |
| DNS-01 wildcard, stock image | Uses lego; about 250 DNS hosts, all compiled in, plus `exec` and `httpreq` escape hatches. One provider per resolver. Wildcards need DNS-01. [T8][T9] | None. `dns` "must be plugged in from one of the caddy-dns repositories" (108 repositories). Each needs a custom build. [C3][C7][C10] |
| Plain HTTP for `.local` beside HTTPS | Two entrypoints, `:80` and `:443`; a router on the `:80` entrypoint with no TLS is plain HTTP. Do not use the entrypoint-wide redirect, which would catch `.local` too. [T10] Per-router redirect through the `redirectScheme` middleware: known to exist, not re-read here. | Prefix the site address with `http://` and it is plain HTTP; real domains get certificates and a redirect. Without the prefix, a `.local` name gets HTTPS from Caddy's own local CA, which browsers will not trust. [C3b] |
| Reconfigured while running, one file per route | File provider with `directory` and `watch` (default on): drop a file in, it is loaded. Mount the directory, not single files, or changes are missed. [T4] | `import routes/*` reads one file per route, and an empty glob is fine [C5b]. Nothing watches in production (`--watch` is "only in local development"): something must run `caddy reload` or call the admin API. A bad config is rolled back with no downtime. [C5][C9][C11] |
| Writing a plugin | Go run by the Yaegi interpreter, or WASM (middleware only). No rebuild of Traefik. Dependencies must be vendored, logging is by writing to stdout, plugins are declared in static config and load only at startup. Local plugins live in `./plugins-local/src/...` under `experimental.localPlugins`. Yaegi v2 is new and opt-in in v3.8. [T6][T7] | Compiled Go: implement `caddyhttp.MiddlewareHandler`, register it, optionally parse a Caddyfile directive. Built with `xcaddy`, compiled into the binary; the official `:builder` image does it in a two-stage Dockerfile. [C8][C12] No statement on Go API stability was found: **unconfirmed** how often an upgrade breaks a plugin. |
| Upstream tracking cost | Stock image: bump a tag. | Any plugin (ours, rate limit, DNS): rebuild and republish an image for every Caddy release, for every architecture. |
| Per-request cost | Forward auth makes a new HTTP request to the service for every incoming request, with no caching (source [T2]). That is one extra round trip on the host's own Docker network, per page and per asset. A Yaegi plugin avoids the hop but is interpreted. No primary benchmark found: sizes are **unconfirmed**. | Same hop for `forward_auth`. A compiled-in plugin is a plain function call, the cheapest of all four. **Unconfirmed** in numbers. |
| Image size (compressed) | amd64 64.2 MB, arm64 58.2 MB. [T11] | amd64 24.8 MB, arm64 23.5 MB. Builder image about 81 to 84 MB. [C13] |
| arm64 and Raspberry Pi | arm64 and arm/v6 images; no arm/v7 image listed for v3.8. [T11] | arm64, arm/v7 and arm/v6 images. [C13] |
| Memory | No primary figure found. **Unconfirmed**; both are single Go processes and neither is likely to matter on a homelab machine. | Same. |

## Notes on the points

**Forward auth is enough for the first slice.** Sign-in works on the refused
path in both products: the service answers with a redirect to its sign-in
page, or the page itself, and sets its session cookie in that response.
`Remote-User` style apps work on the allowed path: the service returns the
header, the proxy puts it on the request and drops whatever the visitor sent.
Traefik's `addAuthCookiesToResponse` adds one thing Caddy's preset lacks:
refreshing a cookie on an allowed request, which sliding expiry would use.

**What forward auth cannot do in either product.** The service never sees
the app's response, and cannot change the request path or body. Signing a
visitor in to an app account by replaying the app's login needs more than a
header: the service would have to obtain the app's session cookie itself and
hand it over, as a `Cookie` request header (both can copy it) or as a
`Set-Cookie` to the visitor (Traefik has the option; Caddy unconfirmed).

**Traefik's token bucket matches the ticket's wording; Caddy's does not.**
Caddy's module counts events in a sliding window [C6]. For a throttle the
difference is small, but burst handling is not the same thing.

**Traefik's global bucket is the one awkward spot.** Its rate limiter groups
by a property of the request and has no "everyone" key in the docs [T5].
Keying on host is the documented way to get one bucket per name. Check this
in the prototype before relying on it.

**Caddy's reload step is small but is code of ours.** Kelso pushes routes to
the gateway; with Traefik the gateway writes a file and is done. With Caddy
it writes a file, then calls reload, then handles a refused config.

## Sources

Traefik (docs are the v3.8 branch unless noted):

- [T1] ForwardAuth middleware reference: https://doc.traefik.io/traefik/reference/routing-configuration/http/middlewares/forwardauth/
- [T2] ForwardAuth source, `v3.6` branch: https://github.com/traefik/traefik/blob/v3.6/pkg/middlewares/auth/forward.go
- [T3] Headers middleware reference: https://doc.traefik.io/traefik/reference/routing-configuration/http/middlewares/headers/
- [T4] File provider reference: https://doc.traefik.io/traefik/reference/install-configuration/providers/others/file/
- [T5] RateLimit middleware reference: https://doc.traefik.io/traefik/reference/routing-configuration/http/middlewares/ratelimit/
- [T5b] RateLimit source, `v3.6` branch: https://github.com/traefik/traefik/blob/v3.6/pkg/middlewares/ratelimiter/rate_limiter.go
- [T6] Extend Traefik (plugins, Yaegi v2, WASM): https://doc.traefik.io/traefik/extend/extend-traefik/
- [T7] Plugin demo readme (interface, local mode, limits): https://github.com/traefik/plugindemo
- [T8] ACME certificate resolvers: https://doc.traefik.io/traefik/reference/install-configuration/tls/certificate-resolvers/acme/
- [T9] lego DNS providers list (counted by hand, about 250): https://go-acme.github.io/lego/dns/
- [T10] EntryPoints reference: https://doc.traefik.io/traefik/reference/install-configuration/entrypoints/
- [T11] Docker Hub `traefik` tags, v3.8.0, read 2026-12-06: https://hub.docker.com/_/traefik/tags

Caddy (docs are the live site, Caddy 2.11):

- [C1] `forward_auth` directive: https://caddyserver.com/docs/caddyfile/directives/forward_auth
- [C2] `forward_auth` source, `master`: https://github.com/caddyserver/caddy/blob/master/modules/caddyhttp/reverseproxy/forwardauth/caddyfile.go
- [C3] `tls` directive, `dns` subdirective: https://caddyserver.com/docs/caddyfile/directives/tls
- [C3b] Automatic HTTPS: https://caddyserver.com/docs/automatic-https
- [C4] `header` directive: https://caddyserver.com/docs/caddyfile/directives/header
- [C5] Command line (`reload`, `--watch`, `validate`): https://caddyserver.com/docs/command-line
- [C5b] `import` directive: https://caddyserver.com/docs/caddyfile/directives/import
- [C6] `mholt/caddy-ratelimit` readme: https://github.com/mholt/caddy-ratelimit
- [C7] Standard module imports, `master` (no rate limiter, no DNS provider): https://github.com/caddyserver/caddy/blob/master/modules/standard/imports.go
- [C8] Extending Caddy: https://caddyserver.com/docs/extending-caddy
- [C9] Official image docs (reload, mount a directory, `:builder`): https://github.com/docker-library/docs/blob/master/caddy/content.md
- [C10] `caddy-dns` organization: https://github.com/caddy-dns
- [C11] Admin API: https://caddyserver.com/docs/api
- [C12] Same as [C9], the section on adding modules.
- [C13] Docker Hub `caddy` tags, 2.11.9, read 2026-12-06: https://hub.docker.com/_/caddy/tags

## Not checked

- Memory use of either proxy under load.
- Measured latency of a forward auth hop.
- Whether Traefik's `requestHeaderName` criterion can key on a header set by
  an earlier middleware in the same chain.
- Whether Caddy's expanded forward auth form can add a `Set-Cookie` to the
  visitor's response on an allowed request.
- Caddy's Go API stability across minor releases.
- Traefik's `redirectScheme` middleware page was not re-read.
