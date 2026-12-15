# Traefik baseline

`traefik_baseline.json` records what the Traefik that kelso-gw pins
(`traefik:v3.8@sha256:00c97349…`, Traefik 3.8.0) did with 137 requests, plus
four timeout probes. It is the parity baseline for the proxy that replaces it.

## How it was made

`baseline/run.sh <ssh-host>` rewrites `traefik_baseline.json`. It needs `uv`
and `openssl` here, and Docker, `python3`, `openssl` and `curl` on a
disposable host. In `baseline/`, `gen.py` writes the dynamic config,
`servers.py` runs echo and main, `probe.py` sends the cases and `normalise.py`
names the addresses. This copy was made on a Linux x86_64 host on 2026-12-15:

- **Proxy:** the pinned image with the static flags from `gw/proxy.sh`,
  without ACME. `--entrypoints.websecure.http.tls=true` stands in for the
  certificate resolver, so every TLS connection gets the default
  certificate (a self-signed one, as `start.sh` makes). Ports: 18000 for
  80, 14430 for 443, 18443 for 8443. It ran as uid 1000, read-only, with
  every capability dropped.
- **Dynamic config:** written by the real `traefik_config()` for domain
  `example.com`, auth host `home.example.com` and admin key
  `test-admin-key`, with these apps:

  | Host | Access | Upstream |
  | --- | --- | --- |
  | `gated` | gateway sign-in, header names `Remote-User`, `Remote-Email` | echo |
  | `open` | no sign-in, internet on: no forward-auth | echo |
  | `lanonly` | no sign-in, internet off: forward-auth, no response headers | echo |
  | `paused` | paused | main |
  | `down` | no sign-in | refused port |
  | `tlsapp` | no sign-in | echo over https, self-signed |

- **echo** answers with the request line, raw headers in arrival order and
  raw body it received. `/ws` upgrades to a websocket and echoes bytes back.
  `/sse` and `/slow` send three chunks a second apart. `/trailers` sends
  response trailers. `/hang` waits 240 s, then closes without answering.
- **main** stands in for the gateway service. It records every
  `/forward-auth` call verbatim and answers as `/fa/<mode>/` in
  `X-Forwarded-Uri` says: `ok-nocookie`, `ok-emptycookie`, `ok-identity`
  (Cookie, both identity headers, an unlisted header and a Set-Cookie),
  `302` (two Set-Cookie), `401`, `429` (Retry-After, no body), `503`,
  `hang` (no answer for 240 s), `big` (200 with a 70000-byte body) and `big-denied` (401, the same
  body). `auth-unresolvable` stopped main's container for one request, so
  its name did not resolve. Any other request,
  and port 8001 (admin), is echoed.
- **Probe:** Python over raw TLS sockets from the host, through Docker's
  port mapping, and curl for HTTP/2. So `<client>` is the Docker network
  gateway in every case.

Each case holds the request (raw bytes, SNI, entry point), the response,
what echo, main, admin and the auth endpoint received (`echo`, `main`,
`admin`, `auth`), and the new access-log lines. Container addresses, the
proxy's hostname, dates and durations are replaced by `<…>` names, and the
`Content-Length` of an echoed body by `<n>`.

## Behaviour worth matching

| Behaviour | Cases |
| --- | --- |
| `X-Forwarded-For` and `X-Real-Ip` are replaced by the peer's address: one value, whatever the client sent, duplicates included | `spoof-*` |
| `X-Forwarded-Host`, `-Proto`, `-Port`, `-Server` are set by the proxy. Port comes from the Host header's port, else 443. Proto is `wss` to the app on a websocket upgrade and `https` to auth | `spoof-*`, `host-*`, `websocket-*` |
| A client's `X-Forwarded-Uri`, `-Method` and `-Prefix` are removed: the app gets none, auth gets the proxy's own `-Uri` and `-Method` | `spoof-*` |
| `X-Kelso-Gw-Public: 1` replaces any client value on 443. Admin's `X-Kelso-Gw-Admin` replaces any client value on 8443 | `spoof-*`, `spoof-admin` |
| A header spelled with `_` is dropped, whichever header it aliases | `spoof-underscores-*` |
| Headers named in `Connection` are dropped before any middleware, `Cookie` and identity headers included. The marker is set after, so it survives | `spoof-named-in-connection-*` |
| `Forwarded`, `CF-Connecting-IP` and other unknown headers pass to app and auth unchanged | `spoof-plain-*` |
| Identity headers a client sends are removed on a route with header names, then auth's values are set | `spoof-*-gated*` |
| A listed auth response header replaces the request's; when auth omits it, the request's is removed. Auth's 200 with no `Cookie` leaves the app no `Cookie` | `auth-ok-*` |
| Unlisted auth headers on a 200 (Set-Cookie included) reach neither app nor visitor | `auth-ok-identity` |
| A non-2xx auth answer goes to the visitor as sent: status, every header (both Set-Cookie), body; the app is not called | `auth-302`, `auth-401`, `auth-429`, `auth-503` |
| The auth call is a GET. It carries `X-Forwarded-Method`, `-Uri` (path and query after cleaning), `-Host`, `-Proto`, `-Port`, `-For`, the client's Cookie verbatim, Content-Type and Sec-WebSocket-*. No body, Content-Length, Connection, Upgrade, X-Real-Ip or X-Forwarded-Server | `auth-call-*`, `websocket-gated` |
| `/.kelso/` on a gated host goes to main without auth, matched after path cleaning (`//.kelso/x`, `/x/../.kelso/x`, `/%2ekelso/x`). Case-sensitive; `/.kelso` alone goes to the app | `kelso-prefix-*` |
| A paused host goes to main for every method and path | `paused-*` |
| Hosts match case-insensitively, with any port and a trailing dot; the app gets the Host header as sent. Unknown hosts and IP literals get `404 page not found` | `host-*` |
| Port 80 redirects hosts under the domain: 302 for GET, 307 for POST, `https://<host as sent>/<clean path>?<query>`, port dropped. `//evil.example.net/%2e%2e` becomes `/` | `redirect-*` |
| Host picks the route, not SNI: no SNI, an unknown SNI or another app's SNI still reach the Host's app | `tls-*`, `h2-sni-differs` |
| SSE and slow responses arrive chunk by chunk; websockets tunnel; chunked uploads stream through; response trailers reach HTTP/1.1 and HTTP/2 clients | `sse*`, `slow-stream`, `websocket-*`, `chunked-*`, `trailers-http11`, `h2-grpc-like` |
| HTTP/2 is offered by ALPN; the app gets HTTP/1.1 with `:authority` as Host | `tls-alpn`, `h2-*` |
| An https upstream's certificate is not checked: a self-signed one is accepted | `upstream-bad-cert` |
| An upstream that refuses the connection: `502` with body `Bad Gateway` | `upstream-refused` |
| Timeouts: 60 s read timeout (measured with stalled headers; a slow body was not tested), 180 s idle keep-alive, 30 s for auth | `timeouts` |
| One JSON access-log line per routed request with the kept fields, entry point named | every case |

## Surprises worth not copying

| Surprise | Cases |
| --- | --- |
| `;` in a query is rewritten to `&` for app and auth (`?x=1;y=2` → `?x=1&y=2`) | `path-*-/a;b?x=1;y=2` |
| Paths are rewritten silently: `//` merged, dot segments resolved, `%2e` and unreserved escapes decoded (`/A%41b` → `/AAb`). `%2f`, `%5c`, `%00`, `%25` pass through encoded. App and auth do see the same path | `path-*` |
| Plain HTTP to 443 or 8443 gets a plaintext `404 page not found` rather than a refusal | `websecure-plain-http`, `admin-entrypoint-plain-http` |
| Auth that cannot be reached (its name does not resolve) or is silent for 30 s: an empty 500 | `auth-unresolvable`, `timeouts.auth-hangs` |
| An auth body over 65536 bytes turns even a 200 into an empty 401 | `auth-big`, `auth-big-denied` |
| A denying auth answer passes every header to the visitor, listed identity headers and `Cookie` included | `auth-302` |
| Auth's empty `Cookie` reaches the app as an empty `Cookie:` header, not as no header | `auth-ok-emptycookie` |
| An app that does not answer gets no timeout: after 200 s the client gave up with nothing received | `timeouts.upstream-hangs` |
| A websocket is logged with status 0 | `websocket-gated`, `websocket-open` |
| Port 80 redirects are never logged (internal service), nor are requests the parser rejects: a bad escape, `#`, a space, no Host, two Hosts | `redirect-*`, `path-*-/a%zz`, `host-two` |
| A client's `X-Kelso-Gw-Admin` reaches apps on 443, and its `X-Kelso-Gw-Public` reaches the admin service on 8443 | `spoof-plain-open`, `spoof-admin` |
| An absolute-form target overrides Host: `GET https://open.example.com/…` with Host `gated` is routed to `open` | `path-gated-https://…` |
| Every upstream and auth request gets `Accept-Encoding: gzip`, whatever the client sent | every case |
| Header names are canonicalised and arrival order is lost. Upstreams get `Host`, then `User-Agent`, then `Content-Length` or `Transfer-Encoding`, then the rest sorted (duplicates keep their order), then the added `Accept-Encoding` | `spoof-mixed-case-*`, `auth-call-*` |
| A trailing-dot Host routes on 443 but gets 404 on port 80 | `host-open.example.com.`, `redirect-gated.example.com.` |
| Request trailers on a chunked upload are dropped | `chunked-upload-trailer` |

## Not recorded

Nested-domain routes (they need the certificate resolver), real ACME
certificates and which certificate an SNI under the domain gets (every
handshake here got the default one), a refused forward-auth connection with
its name resolving, IPv6 or LAN-versus-internet clients (every probe came from the
Docker gateway), h2c or a real gRPC upstream, websockets over HTTP/2,
request trailers over HTTP/2, the write timeout with a slow reader, header
and body size limits, file-provider reloads, and Docker Desktop.
`upstream-hangs` shows no access-log line within half a second of the client
giving up at 200 s; what happens when the app closes at 240 s was not seen.
