---
type: grilling
status: closed
claimed_by: antigravity (with operator)
blocked_by: []
---

# The slice's build order

## Question

In what order is **Slice 1** built, so each step can be run and checked before
the next? Settle the steps (`[sign_in]` manifest parsing + `default = ""` on
secrets, `RouteProvider` → `GatewayProvider` with `gateway` provider kind
writing `apps/*.toml` into `kelso-gw`'s `temp` volume + mDNS `auth.local`,
kelsod's `gateway.sock` with `GET /sign-in/{app}/secrets`, the `kelso-gw`
bundle with bridge networking + DNS-01 startup wrapper + `admin-link` +
passcode sign-in/throttling/CSRF/cookie clearing, and the Mealie `header`
bundle), what each step proves, and which steps are live tests.

*(Slice 2 — domain accounts and `session`/`handoff` commands on Jellyfin —
follows once Slice 1 works end to end.)*

## Resolution

Settled with the operator, 2026-12-07. Seven incremental steps for **Slice 1**,
each runnable and testable before the next:

1. **Manifest `[sign_in]` + optional secrets + `kelso sign-in test`** *(unit tests)*
   - Parse and validate `[sign_in]` (`header`, `session`, `handoff`, `headers`,
     `session_headers`, `accounts` list, `[sign_in.commands]`, `handoff_page`)
     in `manifest.py`/`spec.py`; allow `default = ""` on `secret = true`; add
     `[sign_in]` info line to `access.py`; implement `kelso sign-in test`
     (static shape output with secrets hidden).
   - *Proves:* Mealie's updated manifest validates cleanly and `kelso sign-in
     test` prints resolved header names without secret values.

2. **`RouteProvider` → `GatewayProvider` + `gateway` provider kind + mDNS `auth.local`** *(unit tests)*
   - Rename/extend `RouteProvider` to `GatewayProvider` (passing optional
     `[sign_in]` metadata on `register_route`; Cloudflare/NPM/Pangolin ignore
     it); add kind `gateway` writing `apps/<app-id>.toml` into `kelso-gw`'s
     `temp` volume (refusing only if `kelso-gw` is not loaded) + re-sync on
     `kelso-gw` start; provider-driven `http`/`https` scheme (`http` for
     `local`); announce `auth.local` in `mdns.py` while `kelso-gw` serves
     `local`.
   - *Proves:* Route registration writes/cleans `apps/*.toml`, reserves `auth`
     in `route_owners()`, announces `auth.local`, and leaves bare kelso
     untouched.

3. **`kelsod`'s `gateway.sock` (`kelso.gateway`) + `GET /sign-in/{app}/secrets`** *(unit + socket tests)*
   - Place `gateway.sock` in its own subdir (`conn/gateway/gateway.sock`,
     separate from `admin.sock`'s dir so `kelso-gw` can never see `admin.sock`);
     add `kelso.gateway` to `connections.py`; run a narrow second ASGI app in
     `kelso/daemon/server.py` serving only `GET /sign-in/{app}/secrets` (403
     unless the app declares `[sign_in]` and is routed via a gateway provider),
     plus a TCP listener option for Docker Desktop.
   - *Proves:* `kelso-gw` fetches Mealie's `proxy_secret`, gets 403 for
     non-gateway or non-`[sign_in]` apps, and cannot reach admin endpoints.

4. **`kelso-gw` skeleton as a plain LAN proxy** *(Live test 1)*
   - Create `apps/net.klso.kelso-gw.klso/` (`network_mode = "open"`,
     `start_group = 4`, `[run.main]` + `[run.proxy]` on `80:80` / `443:443`
     with `extra_hosts: host.docker.internal:host-gateway`, `data` volume for
     SQLite + self-signed cert, `temp` volume for `apps/` and Traefik dynamic
     config).
   - `main` watches `apps/*.toml`, generates Traefik dynamic config (dialing
     `<route_address>:<host_port>`, or `host.docker.internal:<port>` when
     loopback on Docker Desktop), and runs `yoyo-migrations` on `gateway.db`
     (WAL + `busy_timeout`).
   - *Proves:* An `open` app routed to `lan` works at `http://<app>.local`
     with no ForwardAuth hop and survives a `kelso-gw` restart.

5. **Admin HTTPS + `admin-link` + passcode management UI** *(Live test 2)*
   - Persist self-signed cert in `data`, serve HTTPS `:8443` `main` route
     (`admin = true`), implement `kelso cmd kelso-gw admin-link` (10-min
     one-time link via `${routes.main}`, 12-hour idle admin session, `Origin`
     CSRF check), four-step setup checklist, per-app access (`open` / `own` /
     `gateway`), passcode CRUD (`scrypt`, live guess-time estimate, rotating
     ends sessions), and session list/revoke.
   - *Proves:* Operator opens admin via `admin-link`, switches Mealie to
     `gateway`, and creates named passcodes.

6. **Passcode sign-in, ForwardAuth, throttling & Mealie bundle end-to-end** *(Live test 3)*
   - Built-in `auth.local` / `auth.<domain>` sign-in host (plain-HTTP warning
     on `local`), `GET /forward-auth` (`401` for API/XHR, `302` for browser
     navigations), `/.kelso/callback` (one-time code, `__Host-` on HTTPS /
     plain on `.local`, cookie clearing + `Clear-Site-Data` on HTTPS),
     `auth.<domain>/` sign-out, two-tier throttle (5/min per IP+app, 20/min
     global fallback), secret pull over `gateway.sock`, and bumping
     `apps/net.klso.mealie.klso.md` to v3.32+.
   - *Proves:* Real browser flow on Mealie (`header` sign-in, `pass_through`
     with no cookie leak, direct `ip:port` shows Mealie's login, sign-out and
     passcode rotation revoke access, throttle locks out).

7. **DNS-01 wildcard TLS wrapper + real-domain HTTPS + Slice 1 docs** *(Live test 4)*
   - Small Python startup wrapper for `[run.proxy]` validating `dns_provider`
     + `dns_api_token`, exporting provider-specific env vars (`CF_DNS_API_TOKEN`
     for Cloudflare; refusing unknown providers loudly), and execing Traefik
     with DNS-01 ACME (`*.<domain>`).
   - Complete [ticket 24](24-the-slices-glossary-and-docs.md) docs
     (`docs/manifest.md`, `kelso/agent_help/sign-in.md`, `kelso-gw` docs,
     roadmap).
   - *Proves:* Wildcard cert over Cloudflare DNS-01, `__Host-` + `Secure`
     cookies and `Clear-Site-Data` over HTTPS on `auth.<domain>` and
     `mealie.<domain>`.

**Slice 2 (follows Slice 1):** `POST /sign-in/{app}/cmd/{name}` on
`gateway.sock` (`shlex.quote`/`argv`), `session`/`handoff` levels + Jellyfin
Quick Connect bundle (`apps/<app-id>.handoff.html`, per-`(sid, app)` lock),
and domain accounts CLI + sign-in ([ticket 20](20-domain-accounts.md)).
