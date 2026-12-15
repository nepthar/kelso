# kproxy

A DNS server and transparent proxy that decides what a set of containers may
reach. Point a container's DNS at it and every outbound connection by name goes
through it: HTTP and HTTPS by the name in the traffic (allowed, denied or held
until someone decides), other TCP and UDP ports to one fixed destination each.
It never terminates TLS.

A standalone Go program; its only dependency is `golang.org/x/net` (which
brings in `golang.org/x/sys`). Kelso runs one per app, but nothing in it is
Kelso-specific.

## How it works

- **DNS.** An `A` query for a name the rules would let through gets the
  address it arrived on: the proxy's own address on the asker's network.
  Other types for such a name get an empty answer; every other name gets
  `NXDOMAIN`, so a denied app fails at the lookup.
- **Listeners.** Each port has one kind, set by the rules:
  - `http` reads the `Host` header, `tls` the SNI from the ClientHello, and
    decide by that name. Many rules share one of these ports. Ports 80
    (`http`) and 443 (`tls`) always exist, even with no rules.
  - `tcp` and `udp` send everything to their one rule's destination unread.
    `tcp` dials as soon as a client connects, so server-speaks-first
    protocols work.

  After deciding, the proxy pipes the bytes through untouched, starting with
  the ones it already read.
- **Always refused:** `http` and `tls` connections with no name (no SNI, no
  `Host`), duplicate or malformed `Host` headers, a malformed name, an IP
  address, or a mismatched HTTP request-URI host and `Host` header. Names with
  no root domain (single labels, unknown TLDs, bare suffixes like `co.uk`) pass
  only by a rule naming them, never by the default policy. Plain HTTP inspects
  only the first request on a TCP connection, so `http` deny rules do not
  separate co-hosted domains sharing a keep-alive connection.
- **Names reach the internet, not your network.** A name sent where its own
  DNS says (`*`, the default) is only connected to a public address:
  loopback, private, link-local and shared address space are refused, so
  whoever runs an allowed name's DNS can't point it at your LAN. To reach your
  own network, give the rule a destination: see
  [Forward Targets](#forward-targets).
- **Rejections.** HTTP gets `503` with `Retry-After`; TLS gets an
  `access_denied` alert. A refused private address is a failed connection
  (`502` for HTTP, closed for TLS) with the reason in the log.

The proxy only sees connections made by name, so it needs the network layout
in [In Docker](#in-docker) to stop an app connecting straight to an IP.

## Default policy

On `http` and `tls` listeners, the default policy covers names no rule matches:

| Default policy | A name no rule matches is… |
|---|---|
| `deny` | rejected |
| `allow` | proxied, and counted in the stats |
| `ask` | held up to `-hold` (60s) and listed as pending until someone decides |

Under `ask` (like [Little Snitch](https://www.obdev.at/products/littlesnitch/)),
deciding a domain releases every connection held for it. A connection whose
hold runs out is closed without a verdict, and the domain stays pending.
`allow` is useful for finding out what an app talks to before writing rules.

Until rules are loaded, every connection is held and `/healthz` fails.

## Rules

Each line of the rules file (`-rules-file`) is one rule: listener, name, and
where it goes.

```
# rules.txt for kproxy. Lists allowed domains. See github.com/nepthar/kelso/kproxy for more information
default deny

http  adguard                rpi.lab.my-domain.com:3000
http  *.mylab.com
http  admin.mylab.com        deny
https api.weather.com
https *.googleapis.com
https ads.googleapis.com     deny

tls :6443 x.someapi.com      x.someapi.com:443
tcp :9669 redis              redis.lab.my-domain.com:9669
udp :2343 video-stream       cam0.lab.my-domain.com:2343

ingress tcp :20001 web       main:8080
ingress udp :20002 discovery main:10001
```

The long form is `[ingress] <kind> :<port> <name> [<dest>|deny]`:

| Kind | Name | Destination |
|---|---|---|
| `http`, `tls` | a name, or `*.name` for the name and everything below it | optional: `HOST:PORT`, or `*:PORT` for the name asked for; defaults to `*:<port>` |
| `tcp`, `udp` | a label, for the stats and DNS | required: `HOST:PORT` |
| `ingress tcp`, `ingress udp` | a label, for the stats | required: `HOST:PORT` |

`http NAME [...]` is short for `http :80 NAME [...]`; `https NAME [deny]` is
short for `tls :443 NAME *:443`. `https` takes no destination, so sending a
TLS name elsewhere needs the long form (see [Forward Targets](#forward-targets)).

- **Matching.** On one listener, an exact name beats any wildcard, and a longer
  wildcard beats a shorter one. Above, `ads.googleapis.com` is denied, the rest
  of `googleapis.com` and below is allowed, and `api.weather.com` is allowed
  but `weather.com` and `x.api.weather.com` fall to the default policy.
  Rules on different listeners never interact. Any name works, down to
  `*.com`.
- **`deny`** exists only on `http` and `tls`, to narrow a wildcard or answer a
  name for good under `ask`. A port with no rule already refuses connections.
- **DNS** answers a name if any listener would let it through: an allow
  matches it, or no rule does and the default isn't `deny`. A `tcp` or `udp`
  rule's name always resolves (above, `redis` does, `redsi` doesn't). An
  ingress name never does.
- **Lines** are split on spaces; `#` to end of line is a comment.

The proxy refuses to start, and `PUT /rules` refuses the change, on:

- two kinds on one port: `kproxy can't add a tcp listener on port 443 because
  it already has a tls listener`. TCP and UDP ports are separate (`tcp :53`
  and `udp :53` can coexist), but `http`, `tls` and `tcp` all use TCP ports.
- a second rule on a `tcp` or `udp` port, ingress or not.
- the same name twice on one listener.
- the port the proxy uses for DNS.

It warns, without refusing, for a `tls` rule that sends a name to a different
host, and for a listener with only denies under `default deny`.

With a rules file, the proxy loads it at startup and rewrites it (atomically,
keeping its permissions, with a header comment) on every change. Without one,
rules live in memory until pushed with `PUT /rules`. Changing the rules opens
and closes listeners to match and re-checks held connections; already-open
streams keep running until they close (restart `kproxy` to cut them off at
once).

### Forward Targets

A destination other than `*` sends a name somewhere other than where DNS
would, e.g. so an app on an internal network reaches one service on your LAN:

```
http adguard rpi.lab.my-domain.com:3000
tcp :1883 mqtt 192.168.0.32:1883
```

The app connects to `http://adguard`; the proxy answers DNS with itself and
pipes the connection to `rpi.lab.my-domain.com:3000`. The app still can't
reach that address, or anything else on the LAN, directly.

- The host is a name or IPv4 address; the port is required and numeric. A
  name is resolved by the proxy's resolver (in Docker, the host's DNS) over
  IPv4 on every connection, or for UDP once per client.
- An `http` target sees `Host: adguard`; servers that route by host name may
  not answer to it.
- A `tls` target sees SNI `adguard` and its certificate won't match, so the
  client's certificate check fails unless it skips it. The proxy warns.
- A container with the same name wins, because Docker resolves it first.
- `tcp` and `udp` targets get whatever the client sends. Servers that tell
  clients other addresses to connect to (Redis Cluster, Kafka) don't work.

## Ingress

Containers on an `internal: true` network can't publish ports. An `ingress`
rule relays inward: kproxy listens on the port and pipes everything to the
destination.

```
ingress tcp :20001 web main:8080
ingress udp :20002 discovery main:10001
```

Publish the port on the kproxy container. The destination is resolved on
every connection, so a compose service name works. DNS never answers an
ingress rule's name; the stats and web UI show it as ingress.

The app sees kproxy's address as every client's. For UDP (outbound and
ingress), kproxy keeps a socket towards the destination per client address,
dropped after two minutes without a reply, at most 1,024 at once.

## Running it

Needs Go 1.27.3 or newer (TLS and HTTP security fixes). `go.mod` says so, so
an older `go` fetches it itself; the Dockerfile builds with it.

### In Docker

```sh
docker build -t kproxy:dev .
```

Apps sit on an `internal: true` network with no route out, so a connection
straight to an IP fails as unreachable. The proxy is on that network and on
an ordinary one, so the only way out is by name, through the proxy:

```
[ app ]  [ app ]  [ db ]        internal network (internal: true): no route out
   │        │
   └───┬────┘                   DNS, HTTP and HTTPS, by name only
       ▼
  [ kproxy ]                    on both networks
       │
       ▼
ordinary network ──► internet and LAN
```

Containers on the internal network still reach each other by service name
(`db` above); Docker's own DNS answers those first.

The proxy gets a fixed address on the internal network (Docker's `dns:` takes
an IP, not a name) and a healthcheck; apps set `dns:` to that address and wait
for the proxy to be healthy. A fixed address needs the network's own subnet,
and every internal network needs a different one, since Docker refuses
overlapping subnets. [`itest/compose.yml`](itest/compose.yml) is a complete
example.

```yaml
proxy:
  image: kproxy:dev
  user: "1000:1000"   # owns the admin socket; binding 53/80/443 still works
  command: ["-admin", "/data/admin.sock", "-rules-file", "/data/rules.txt"]
  networks:
    internal: { ipv4_address: 10.88.0.2 }
    egress: {}
  volumes: ["./kproxy-data:/data"]
  healthcheck:
    test: ["CMD", "/kproxy", "healthcheck", "-admin", "/data/admin.sock"]
app:
  dns: 10.88.0.2
  networks: [internal]
  depends_on: { proxy: { condition: service_healthy } }
```

```yaml
networks:
  internal:
    internal: true
    ipam:
      config:
        - subnet: 10.88.0.0/24
          ip_range: 10.88.0.128/25
  egress: {}
```

`ip_range` keeps the addresses Docker hands out away from the proxy's.

### Standalone, with a real browser

Runs the proxy on a Mac and points a throwaway Chrome at it, to browse and
approve domains as they show up. Everything listens on localhost on high
ports, and Chrome uses its own profile.

**1. Build and write a rules file**, from this folder into a scratch folder:

```sh
mkdir -p ~/kproxy-test && go build -o ~/kproxy-test/kproxy . && printf 'default ask\nhttps *.google.com\nhttp *.google.com\n' > ~/kproxy-test/rules.txt
```

**2. Terminal 1: run the proxy.** The DNS server isn't used here, but must
listen somewhere, and port 53 needs root.

```sh
cd ~/kproxy-test && ./kproxy -dns 127.0.0.1:15353 -http 127.0.0.1:8080 -https 127.0.0.1:8443 -admin ./admin.sock -admin-http 127.0.0.1:18099 -rules-file ./rules.txt -hold 30s
```

**3. Open the admin page** in your normal browser, not the one from step 5.
It shows pending hosts, rules and traffic, refreshing every few seconds.

```sh
open http://127.0.0.1:18099/
```

**4. Terminal 2: check it with curl.** `--connect-to` sends curl to the proxy
while keeping the real name in SNI and `Host`. This prints `200`:

```sh
curl -sS -o /dev/null -w '%{http_code}\n' --connect-to ::127.0.0.1:8443 https://www.google.com/
```

This one hangs, because `example.com` has no rule and is held:

```sh
curl -sS -o /dev/null -w '%{http_code}\n' --connect-to ::127.0.0.1:8443 https://example.com/
```

Click **allow** on `*.example.com` within 30 seconds and curl gets `200`;
**deny** fails it with `tlsv1 alert access denied`; nothing closes it after 30
seconds with `example.com` still pending. Plain HTTP uses port 8080 the same
way (`--connect-to ::127.0.0.1:8080 http://...`); a deny there gets `503`.

**5. Terminal 3: browse with an isolated Chrome.**

```sh
open -na "Google Chrome" --args --user-data-dir="$HOME/kproxy-test/chrome-profile" --no-first-run --disable-quic --host-resolver-rules="MAP *:443 127.0.0.1:8443, MAP *:80 127.0.0.1:8080" https://www.google.com/
```

- `--user-data-dir`: a separate Chrome with its own profile; your usual
  windows, logins and history are untouched.
- `--host-resolver-rules`: every name resolves to the proxy, HTTPS and HTTP
  on their own ports, as the proxy's DNS would in Docker.
- `--disable-quic`: no HTTP/3 (UDP); the proxy only handles TCP.

Pages look broken until you allow `*.gstatic.com` (Google's images and
scripts). Pending also fills with Chrome's background traffic
(`update.googleapis.com`, `content-autofill.googleapis.com`, `gvt1.com`, ...).
Every decision is written to `~/kproxy-test/rules.txt`, so it survives a
restart.

**6. Clean up.** Quit the isolated Chrome (its own app instance), stop the
proxy with Ctrl-C, then:

```sh
rm -rf ~/kproxy-test
```

macOS won't let an unprivileged program bind 80 and 443 on localhost, hence
8080 and 8443. Unix socket paths are limited to about 104 characters there,
so keep `-admin` short.

## Flags

| Flag | Default | |
|---|---|---|
| `-dns` | `:53` | DNS listen address, UDP and TCP |
| `-http`, `-https` | `:80`, `:443` | listen addresses for the `http :80` and `tls :443` listeners; rules still call them 80 and 443 |
| `-bind` | every address | address every other listener binds to |
| `-admin` | `/run/kproxy/admin.sock` | admin unix socket |
| `-admin-http` | | also serve the admin API and UI on this TCP address |
| `-rules-file` | | load rules from and save them to this file |
| `-default` | `deny` | default policy for a rules file that doesn't set one |
| `-hold` | `60s` | how long the `ask` policy holds a connection |
| `-max-conns` | `1024` | most outbound client connections open at once (ingress gets a separate cap of the same size) |
| `-idle` | `10m` | close a connection after this long with no bytes either way; `0` for never |
| `-stats-file` | | on SIGTERM or SIGINT, write `{"stats": …, "pending": …}` (what `GET /stats` and `GET /pending` return) here, then exit |

`kproxy healthcheck [-admin PATH]` exits 0 once the proxy on that socket has
rules loaded.

## Admin API

Served on the unix socket, and on `-admin-http` if set. **No authentication:**
anyone who can reach it can change the rules. Over TCP it only accepts
requests addressed to an IP or `localhost`, and writes must be
`Content-Type: application/json`, which keeps other websites in your browser
out.

| | |
|---|---|
| `GET /` | web UI |
| `GET /healthz` | `200` once rules are loaded, else `503` |
| `GET /pending` | undecided hosts, grouped by listener and root domain |
| `POST /decide` | `{"kind": "tls", "port": 443, "name": "*.github.com", "verdict": "allow"}`, on an existing `http` or `tls` listener; no destination |
| `GET /rules` | default policy and rules; `?format=text` for the rules file |
| `PUT /rules` | replace everything: `{"default": "ask", "rules": [{"kind": "http", "port": 80, "name": "adguard", "verdict": "allow", "dest": "rpi.lab.my-domain.com:3000"}]}`; rules use the long form, with no shorthands |
| `DELETE /rules/{kind}/{port}/{name}` | remove one rule, such as `/rules/tls/443/*.github.com`; that name goes back to undecided |
| `GET /stats` | per root domain (or rule name, for `tcp` and `udp`), and per listener |

```sh
curl --unix-socket admin.sock http://k/pending
```

`kproxy admin [-admin PATH] METHOD /PATH [BODY]` makes one request from the
kproxy binary, for a client that can run it but not reach the socket (e.g.
`docker exec` where the socket lives in Docker Desktop's VM). The body goes to
stdout; any non-2xx status exits 1 with status and body on stderr. A request
body is sent as JSON.

```sh
docker exec <container> /kproxy admin GET /stats
```

The web UI shows pending hosts as a tree under their root domain, with
allow/deny on every row, plus the rules and traffic. Roots come from the
ICANN part of the Public Suffix List, so `googleapis.com` and `github.io` are
roots; rows whose subdomains belong to many owners (the list's private part)
are tagged "shared".

## Resources

Measured on arm64 Linux: about 8 MB idle, plus about 22 KB and 6 file
descriptors (2 sockets, 2 kernel pipes) per open connection, so roughly 30 MB
at the default `-max-conns`. On Linux bytes are spliced between sockets, not
copied. Once one side has finished sending, both are closed after 30 seconds
with no bytes from the other. The pending list keeps at most 1,000 hosts (more are still held, just not
listed). The stats keep at most 10,000 domains (counting overflow under
`other`) and at most 1,000 denied or timed-out domains; invalid or missing host
names, IP addresses, and unallowed domains past that cap are counted under
`other_denied`. `GOMEMLIMIT` makes Go return memory sooner after a spike.

## Testing

```sh
go test -race ./...                          # unit tests
go test -run '^$' -bench . -benchtime 3000x  # per-connection cost; run on Linux
./itest/run.sh                               # a real compose stack; needs Docker and internet
```

## Not supported

IPv6, QUIC (HTTP/3 over UDP 443; clients fall back to TCP), TLS termination,
listening on one address only for some rules, and different rules for
different containers behind one proxy.
