# Kelso Frontend (`kelso-fe`) — Working Design Document

`kelso-fe` is the next-generation HTTPS frontend and gateway data plane for Kelso, built in Go to eventually replace Traefik inside `kelso-gw` (and pair cleanly with `kelso-gw`'s Python control plane).

It combines four jobs into one small Go binary on your Kelso host (**C**):
1. **ACME DNS-01 certificate renewal** (`certmagic` + `libdns/cloudflare`)
2. **TLS 1.3 termination** (direct LAN `:443` and/or tunneled through an optional public `bouncer` relay **B**)
3. **HTTP/1.1, HTTP/2, and WebSocket reverse proxy** (`httputil.ReverseProxy`) with authentic `X-Real-IP` and `/forward-auth`
4. **Pre-TLS IP policy filtering** (`allow` / `drop` / `auth`) + atomic hot-reload over a Unix domain socket

---

## 1. Architecture: Go Data Plane + Python Controller + Optional Public Relay

```text
  Internet (A) ──► B (bouncer relay, VPS) ══QUIC══► ┌─────────────────────────────┐
                    • Stateless, blind to TLS       │   kelso-fe (Go data plane)  │
                    • SNI passthrough + PROXY v2    │  • Pre-TLS IP drop / auth   │
                    • Zero DB / zero secrets        │  • ACME DNS-01 + TLS 1.3    │
                                                    │  • ReverseProxy (H2 / WS)   │
  LAN (A) ───────────────────────────────:443─────► │  • X-Real-IP + stats        │
                                                    └──────┬───────────────┬──────┘
                                             proxied HTTP  │               │ Unix socket (control)
                                                           ▼               │ + /forward-auth (hot path)
                                                     ┌──────────┐          ▼
                                                     │   Apps   │   ┌───────────────────────────┐
                                                     └──────────┘   │  controller (Python)      │
                                                                    │  • Source of truth (DB)   │
                                                                    │  • Admin UI & Attack UI   │
                                                                    │  • Sign-in & /forward-auth│
                                                                    └───────────────────────────┘
```

### Why this split
- **Go (`kelso-fe`) owns 100% of the hot path and data plane:** QUIC tunnel, pre-TLS drops, TLS termination, HTTP/2, WebSockets, and large media/file streams (Jellyfin, Immich, Nextcloud). No Python sits in the way of unauthenticated traffic or streaming bodies.
- **Python (`controller`, evolved from `kelso-gw/gw/`) owns the control plane and UI:** SQLite `gateway.db`, Kelso route API, Accounts, Passcodes, Sign-in pages, IP list management, and the one HTTP hot-path endpoint (`/forward-auth`, called only when a route has auth enabled *or* an IP/rule triggers `auth`).
- **Why Go over Rust:** Both `httputil.ReverseProxy` (stdlib HTTP/1.1 + H2 + WebSocket + streaming) and `certmagic` + `libdns` (Caddy's production ACME DNS-01 engine with 50+ DNS providers) eliminate thousands of lines of protocol edge cases, keep Kelso to two languages (Python + Go, matching `kproxy`), and cross-compile statically to `linux/amd64` + `linux/arm64` in seconds.
- **Why combine the bouncer client into `kelso-fe`:** Eliminates the separate `proxy_protocol` port on C, eliminates the localhost TCP hop (2 goroutines + 64 KB buffer per connection), and shares the live in-memory `certmagic` certificate directly between TLS termination and the outbound QUIC tunnel—no `acme.json` scraping or reload races. Each incoming QUIC stream wraps directly as a `net.Conn` whose `RemoteAddr()` returns A's real IP from PROXY v2, feeding straight into `tls.NewListener` → `http.Server`.

---

## 2. End-to-End TLS Through a Public Relay (`bouncer`)

When your Kelso host (**C**) is behind NAT or CGNAT with no open router ports, `kelso-fe` dials **outbound** over QUIC (`KeepAlivePeriod: 10s`, `MaxIdleTimeout: 30s`) to a stateless public relay (**B**, standalone `bouncer` binary on a cheap VPS):

- **A ↔ C is end-to-end TLS:** A dials `x.domain.com:443` (which resolves to B), B peeks the plaintext SNI from `ClientHello`, opens a QUIC stream to C, writes a strict 28-byte (IPv4) or 52-byte (IPv6) PROXY protocol v2 header containing A's real `ip:port`, and pipes A's untouched `ClientHello` and ciphertext verbatim. B never holds C's TLS private key and never decrypts A↔C traffic.
- **Stateless domain claims without `clientAuth` EKU:** On the B↔C QUIC handshake, B sets `ClientAuth: tls.RequireAnyClientCert` + `SessionTicketsDisabled: true`. Go's TLS 1.3 stack cryptographically verifies `CertificateVerify` (proving C holds the private key), and B's `VerifyPeerCertificate` validates the chain against system roots using **`ExtKeyUsageServerAuth`** (surviving CAs dropping `clientAuth` EKU). B auto-closes tunnels when the earliest cert in the verified chain expires.
- **IPv6 end-to-end:** Dual-stack for both A↔B (TCP + 52B PROXY v2) and B↔C (agent resolves and binds matching `udp4`/`udp6`).
- **Zero-coordination HA:** Because B is stateless, you can run multiple relays in DNS and have C connect to each.

### Relay security & trust boundaries
- **DNS CAA lock (essential!):** Because `x.domain.com` points to B, a compromised B could otherwise pass an HTTP-01 or TLS-ALPN-01 ACME challenge and mint its own cert for `x.domain.com`. Lock DNS CAA to `dns-01` and your ACME account:
  ```text
  x.domain.com. CAA 0 issue "letsencrypt.org; validationmethods=dns-01; accounturi=https://acme-v02.api.letsencrypt.org/acme/acct/YOUR_ID"
  ```
- **SPKI pinning of B:** B persists `./relay.key` (`0600`, `O_EXCL`) so its `sha256:` SPKI pin stays stable across restarts. C verifies `-relay-pin` so a MITM between C and B cannot spoof A's IP in PROXY v2 headers.
- **Anti-freeloader & DNS checks on B:**
  - `-allow-suffix .yourdomain.com` restricts which domains may register on B.
  - `-verify-dns` (default on) checks that DNS records for claimed SANs (including wildcard probe `_bouncer-check.<base>`) actually point to B's public IP(s), refusing and logging mismatches.
  - Port 80→443 redirector on B only redirects allowed/registered hosts with strict RFC 1123 host + `/` URI validation.
- **Residual blast radius if B is root-compromised:** B cannot read or tamper with A↔C traffic or pivot into C's LAN. B *can* drop traffic, observe metadata (A's IP, SNI, sizes/timing), and lie about A's IP in PROXY v2—so never treat client IP alone as sole auth for privileged actions.

---

## 3. IP Policy Model: "Hard Drop" vs "Force Auth"

Public IP intelligence is inherently approximate ("a best guess based on public data, YMMV"), and false positives happen (Apple Private Relay, Cloudflare WARP, mobile VPNs, traveling abroad). Splitting actions into three tiers solves that cleanly:

1. **`allow`** (highest precedence) — Always passes pre-TLS and bypasses `drop`/`auth` lists (your home/VPN/travel IPs).
2. **`drop`** — **Hard drop pre-TLS**: closes the TCP socket or cancels the QUIC stream immediately upon reading the IP (before TLS handshake, before exposing your cert, before hitting Python or apps). Best for scanners, Spamhaus DROP, FireHOL abusers, and countries you never expect traffic from.
3. **`auth`** — **Force gateway sign-in**: even on routes whose auth switch is normally *off*, requests from these IPs must pass `/forward-auth`. Best for datacenters, cloud ASNs, VPNs, or "outside home country"—scrapers hit a wall while a human traveling abroad can still sign in with their Kelso account/passcode.
4. **Default:** `allow` (subject to the route's own `auth` setting).

### List format & data sources
- Plain `.netset` / `.zone` format: one IPv4 or IPv6 CIDR (or bare IP) per line, `#` and `;` inline comments stripped, blank lines ignored.
- Each file is all one list (no mixed allow/deny markers inside files); the action comes from which endpoint or flag loads it.
- Works verbatim with **FireHOL** (`.netset`), **IPdeny / ipverse** country `.zone` files, **X4BNet** datacenter/VPN lists, and **Spamhaus DROP** (`;` comments)—all public, no-sign-up feeds fitting Kelso's zero-account philosophy.
- Precedence is always **`allow` > `drop` > `auth` > default (`allow`)**.
- Stored as three independent lock-free binary prefix tries (`atomic.Pointer[prefixSet]`), so updating a 3-IP `allowlist` takes microseconds without rebuilding a 100k-CIDR `droplist`.
- Live policy is re-evaluated on `ServeHTTP` as well as pre-TLS `Accept`, so hot-reloaded `allow`/`drop`/`auth` changes take effect immediately even on already-open HTTP/2 connections.
- *(Future)* Optional CrowdSec integration and/or `.mmdb` country/ASN ingestion in the Python controller.

---

## 4. Unix-Socket Hot-Reload Control API

`controller` (Python) is the single source of truth. Whenever state changes, it pushes a complete snapshot for that domain over `/run/kelso-fe/control.sock` (`0600`). `kelso-fe` parses and compiles the entire snapshot off the hot path:
- **Valid:** atomically swaps the live pointer (zero locks on hot path, zero dropped connections/WebSockets).
- **Invalid:** returns `400 Bad Request` (`{"error": "..."}`) and keeps the previous live configuration untouched.

Endpoints are split by **what changes together and compiles together**:

| Endpoint | Status | Payload | Compiled & swapped atomically |
|---|---|---|---|
| `PUT /v1/conf_routes` | **Implemented** | JSON `{"forward_auth": "...", "routes": [...]}` or `[...]` | Full `routingState` (all `ReverseProxy` instances, `auth`, `strip_headers`, `forward_auth`) |
| `PUT /v1/conf_allowlist` | **Implemented** | `text/plain` (`.netset`/`.zone`) or JSON `{"cidrs": [...], "files": [...]}` | `IPFilter.allow` prefix trie |
| `PUT /v1/conf_droplist` | **Implemented** | `text/plain` or JSON | `IPFilter.drop` prefix trie |
| `PUT /v1/conf_authlist` | **Implemented** | `text/plain` or JSON | `IPFilter.auth` prefix trie |
| `PUT /v1/conf_relay` | **Implemented** | JSON `{"relay": "host:4443", "pin": "sha256:...", "ca_path": "", "insecure": false}` (`""` disables) | Outbound QUIC relay tunnel goroutine |
| `GET /v1/stats` | **Implemented** | — | Live counters (`bytes_in`/`out`, `active_conns`, `total_conns`, `refused_conns`, `dropped`, `forced_auth`, route/list counts, relay status), `started_at`, and per-rule `rules` hit counters |
| `PUT /v1/conf_rules` | **Implemented** | JSON `{"rules": [...]}` (`[]` clears) | Compiled Layer-7 "Under Attack" rule list (see Section 5); hit counters carry over by rule `id` |
| `GET /v1/recent` | **Implemented** | Query `after=<seq>`, `wait=<duration>` (both optional; `wait` needs `after`, at most `30s`) | Read-only: ring buffer of the last 1,000 requests, oldest first. With `wait`, a long-poll: if nothing is newer than `after`, held until something is, the wait runs out (`{"entries": []}`), or the client hangs up |
| `POST /v1/rules_test` | **Implemented** | JSON `{"rule": {...}}` | Read-only dry run of one rule's `when` against the ring buffer: `tested`, `matched`, `seqs` (newest first), `ips` |
| `POST /v1/dev_inject` | **Implemented** (`-dev` only) | JSON `{"requests": [...]}` | Feeds made-up requests through the live rules and ring buffer, no network; not registered without `-dev` |

*(Long-poll: recording a request never blocks on waiters; it closes a shared wake channel only when one exists. The control server's write timeout is 45s so a 30s `wait` is never cut short.)*

*(Cold-start ordering: `controller` should push `conf_allowlist` before `conf_droplist` / `conf_authlist` so allowlisted IPs are never momentarily dropped on startup.)*

---

## 5. "Under Attack" Layer-7 Rule Engine (`rules.go`, `recent.go`)

For the scenario *"I'm under attack, I can see the pattern in the logs, let me block this exact request shape right now"*:

- **Flat, ordered rule list (`PUT /v1/conf_rules`):** No scripting language or ModSecurity complexity. Each rule is an implicit AND over a tiny set of predicates, compiled (regexes included) once at `PUT` and swapped in through one `atomic.Pointer`:
  ```json
  {"id": "r-3f9a", "note": "wp-login stuffing", "mode": "enforce", "action": "drop",
   "expires_at": "2026-12-11T15:00:00Z",
   "when": [{"field": "path", "op": "prefix", "value": "/wp-login.php"},
            {"field": "header", "name": "User-Agent", "op": "contains", "value": "python-requests"},
            {"field": "ip", "op": "in", "values": ["203.0.113.0/24"], "negate": true}]}
  ```
  - **Fields:** `ip`, `host` (lowercased, port stripped), `method` (uppercased), `path`, `query` (raw, no `?`), `header` (`name`, case-insensitive; values joined with `", "`). Later maybe `ja4`.
  - **Operators:** `present`, `missing` (no value), `eq`, `prefix`, `contains`, `regex` (`value`; Go's stdlib RE2, linear-time), `in` (`values`), plus `"negate": true`. `ip` takes only `eq` and `in`, with bare IPs or CIDRs.
  - **Actions:** `allow` (stop evaluating rules), `auth` (force sign-in via `/forward-auth`), `drop` (`403`), `close` (no response: hijack-and-close on HTTP/1.1, stream reset on HTTP/2, nginx-444 style).
  - `id` (1-64 of `[A-Za-z0-9._-]`), `mode` and `action` are required, `when` must have at least one condition, and unknown keys are refused.
- **Evaluation order in `ServeHTTP`:** route lookup → IP policy → rules → forward-auth → proxy. An explicitly allowlisted peer IP skips rules; hosts with no route are recorded but never reach rules. Expired rules are skipped. Every matching rule bumps its hit counter; `log_only` matches carry on, and the first matching `enforce` rule decides.
- **Safety rails:**
  - **`mode: "log_only"` (shadow mode):** Watch hits climb before flipping to `"enforce"`.
  - **`expires_at`:** RFC 3339; absent means permanent. The controller should default panic rules to 1h or 24h.
  - **Admin immunity (planned):** Rules never apply to the gateway's own admin UI (`:8443`), preventing self-lockout.
- **`GET /v1/recent` (1,000-request in-memory ring buffer):** every HTTP request, including no-route `404`s and IP-policy `403`s, with `seq`, time, IP, host, method, path, query, status (`0` for `close`), `duration_ms`, `User-Agent`, `Accept-Language`, `Referer`, and the deciding (or else shadow) rule's id, action and mode. Strings are truncated (512 bytes for path, query, user agent and referer; 128 for the rest).
- **`POST /v1/rules_test`:** runs one candidate rule's `when` over the buffer with the same compiled predicates as live traffic (*"Would match 412 requests, 0 from your IP"*). Only the three recorded headers can be tested. Recording holds the buffer's lock only to write one slot; `recent` and `rules_test` hold it only to copy the entries out, then encode and match on their copy, so a dry run never holds up live requests.
- **`POST /v1/dev_inject` (gateway started with `-dev`):** each made-up request (`ip`, `host`, `method`, `path`, `query`, `headers`, `status`, `duration_ms`) goes through the allowlist check and the rules and is recorded; a deciding `drop` records `403`, `close` `0`, `auth` `401`. Lets a dashboard preview show many client IPs with no network.

---

## 6. Current State & Next Steps

### Already working in `fe/`
- `gateway` data plane (`gateway.go`), Unix-socket hot-reload API (`control.go`), lock-free 3-tier IP prefix trie (`ipfilter.go`), Layer-7 rules and the recent-request ring buffer (`rules.go`, `recent.go`), ACME DNS-01 via `certmagic` + `libdns/cloudflare` (`acme.go`), embedded QUIC relay client (`agent.go`), PROXY v2 (`proxyproto.go`), `ServerAuth`-only cert verification (`cert.go`), and full E2E tests (`gateway_test.go`, `bouncer_test.go`, `rules_test.go`).
- Run tests from this bundle folder: `./dev.sh test`

### Next steps toward replacing Traefik in `kelso-gw`
1. **Gateway parity with `kelso-gw`:**
   - LAN `:80` → `:443` redirect listener.
   - Admin `:8443` HTTPS listener (serving self-signed `admin.crt` to `controller:8001`, immune to `conf_rules`).
   - Nested wildcard cert provisioning in `acme.go` (`tv.media.<domain>` → `*.media.<domain>` via `certmagic` `ManageAsync` when routes are pushed).
   - `/.kelso/` path routing and paused-app handling in `conf_routes`.
2. **Wire in the Python `controller`:** Port/connect `kelso-gw/gw/` to push `conf_routes`, `conf_*list`, `conf_relay`, and `conf_rules` over `/run/kelso-fe/control.sock` and read `GET /v1/stats` + `GET /v1/recent` instead of writing Traefik YAML and tailing `/log/access.log`.
3. **Optional later:** Multi-QUIC connection pooling (`-conns N`) for high-concurrency tenants, JA4 TLS fingerprinting, and CrowdSec feed integration.
