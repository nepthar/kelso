# Bouncer

Bouncer publishes TLS services from a home behind NAT or CGNAT through a
public relay, without opening ports at home and without giving the relay the
TLS key. The visitor's address reaches home in a PROXY protocol v2 header.

```text
visitor ──TLS──▶ bouncer relay (VPS) ◀══ QUIC tunnel, dialed from home ══ bouncer agent ──▶ your TLS server
                 routes by server name,
                 never decrypts
```

- **`bouncer relay`** runs on a public host. A home proves control of its names
  with an ordinary web server certificate; the relay then forwards visitors
  whose TLS server name (SNI) matches, without terminating TLS. It keeps
  nothing on disk except its identity key, `relay.key`.
- **`bouncer agent`** runs at home in front of an existing TLS server (Caddy,
  nginx, Traefik). It dials the relay, registers the names on its certificate,
  and forwards each visitor to `-backend`, with or without a PROXY v2 header.

Go programs can embed the home side directly: `tunnel.Client` is a
`net.Listener` whose connections carry the visitor's address. The agent is a
thin wrapper around it.

## Running the relay

Build a static binary (Go 1.27 or newer):

```sh
CGO_ENABLED=0 go build -trimpath -ldflags="-s -w" -o bouncer .
sudo install bouncer /usr/local/bin/
```

Point DNS for each published name at the relay. In the relay host's firewall,
open TCP `443` for visitors, UDP `4443` for homes' QUIC tunnels, and TCP `80`
for redirects to HTTPS. Give the relay a home for its key. A systemd unit,
`/etc/systemd/system/bouncer-relay.service`:

```ini
[Unit]
Description=Bouncer relay
After=network-online.target
Wants=network-online.target

[Service]
ExecStart=/usr/local/bin/bouncer relay -allow-suffix example.com -public-ip 203.0.113.10
DynamicUser=yes
StateDirectory=bouncer
WorkingDirectory=/var/lib/bouncer
AmbientCapabilities=CAP_NET_BIND_SERVICE
Restart=always
MemoryMax=128M
Environment=GOMEMLIMIT=80MiB

[Install]
WantedBy=multi-user.target
```

```sh
sudo systemctl enable --now bouncer-relay
journalctl -u bouncer-relay | grep pin=
# relay listening: tls=:443 quic=:4443 http=:80 pin=sha256:...
```

The pin stays the same as long as `relay.key` does. For high QUIC throughput
on Linux, raise UDP buffers: `sysctl -w net.core.rmem_max=7500000 net.core.wmem_max=7500000`.

## Running the agent

The agent needs the certificate and key your TLS server uses, the relay's
pin, and the ACME account the certificate was issued under:

```ini
[Unit]
Description=Bouncer agent
After=network-online.target
Wants=network-online.target

[Service]
ExecStart=/usr/local/bin/bouncer agent \
  -relay relay.example.com:4443 -relay-pin sha256:<pin> \
  -cert /etc/letsencrypt/live/example.com/fullchain.pem \
  -key /etc/letsencrypt/live/example.com/privkey.pem \
  -backend 127.0.0.1:8443 \
  -acme-account https://acme-v02.api.letsencrypt.org/acme/acct/<id>
Restart=always

[Install]
WantedBy=multi-user.target
```

It registers every name on the certificate and logs, per name, whether the
relay accepted it and why not. When the certificate files change it opens a
new tunnel with the renewed certificate; connections on the old tunnel carry
on until they finish. Pass `-proxy-protocol=false` if the backend does not
read PROXY v2 headers.

## Running with Docker

The image runs as `65532:65532` with `/data` as its working directory, so
mount a volume there to keep `relay.key`. For `bouncer agent` in Docker, ensure
UID `65532` can read the mounted certificate and private key (or pass `--user`):

```sh
docker build -t bouncer .

docker run -d --name bouncer-relay --restart unless-stopped \
  -p 80:80/tcp -p 443:443/tcp -p 4443:4443/udp -v bouncer-data:/data \
  bouncer relay -allow-suffix example.com -public-ip 203.0.113.10

docker run -d --name bouncer-agent --restart unless-stopped --network host \
  -v /etc/letsencrypt:/certs:ro \
  bouncer agent -relay relay.example.com:4443 -relay-pin sha256:<pin> \
    -cert /certs/live/example.com/fullchain.pem -key /certs/live/example.com/privkey.pem \
    -backend 127.0.0.1:8443 \
    -acme-account https://acme-v02.api.letsencrypt.org/acme/acct/<id>
```

## Security model

- **The relay never sees plaintext.** TLS runs end to end between the visitor
  and home. The relay sees server names, addresses and traffic volume.
- **A home proves its names with a certificate.** The relay verifies the
  chain for server authentication (the usual web certificate, no client EKU
  needed) against system roots or `-roots`, and TLS 1.3 proves the home holds
  the key. A name is served only if the certificate covers it, it is under
  `-allow-suffix`, its DNS points at the relay (`-verify-dns`) and its CAA
  records pass (`-verify-caa`). The tunnel closes when the certificate
  expires.
- **Lock certificate issuance with CAA.** DNS for a published name points at
  the relay, so whoever controls the relay could pass an HTTP-01 or
  TLS-ALPN-01 challenge and get a certificate of their own. A CAA record that
  allows only `dns-01`, from your ACME account, stops that:

  ```text
  example.com. CAA 0 issue "letsencrypt.org; validationmethods=dns-01; accounturi=https://acme-v02.api.letsencrypt.org/acme/acct/<id>"
  ```

  For a wildcard name both `issue` and `issuewild` (where present) must be
  limited this way. A CA that does not implement these parameters ignores
  them, so the agent allows only `-caa-issuer` to issue: it refuses a name
  whose CAA set lets any other CA issue, or lets `-caa-issuer` issue without
  `dns-01` or for another account. Parameter names must be lowercase and
  appear once. The error names the record to add, change or remove. The
  agent will not start without `-acme-account` unless you pass `-skip-caa`.
  The relay checks the same records, but it cannot know which CA or account
  is yours, so it only catches records that allow other validation methods
  or no CAA at all; the agent's check is the one that protects you from a
  compromised relay.
- **CAA lookups go to public resolvers** (`-caa-resolvers`, by default
  Cloudflare, Google and Quad9), because a home's split DNS may answer
  differently from what a CA sees. A lookup that fails, times out or returns
  SERVFAIL refuses the name.
- **Pin the relay.** `-relay-pin` stops anyone between home and relay from
  impersonating it and inventing visitor addresses. `-relay-ca` is the
  alternative for a relay with a CA-signed `-cert`.
- **The visitor address is what the relay observed.** Trust it as far as you
  trust the relay, and never treat a relayed visitor as local because the
  address looks local: behind CGNAT, strangers share your public address.
- **Keep the backend's PROXY protocol port private.** Anyone who can reach it
  can claim any visitor address.

### Filters and limits

A home can send filters with its names: each drops new visitor connections
from a set of CIDRs (or any address) for some or all of its names, optionally
for a number of seconds, before anything reaches home. Filters only ever
apply to the names of the tunnel that sent them, and the relay reports how
many connections each one dropped. The relay keeps names and filters in
memory; after a relay restart, homes reconnect and send them again.

When two tunnels claim the same name the newer one gets it, the older one is
told, and the relay logs the move. A home that reconnects therefore takes over
from its own dead tunnel at once. An exact name wins over a wildcard.

The relay bounds what a home can make it hold: 100 names, 64 filters and 1024
CIDRs per tunnel, 64 KiB per control message, one control stream per tunnel,
four tunnels per certificate key, `-max-tunnels` tunnels and `-max-conns`
visitor connections, `-max-conns-per-address` from one address. A tunnel that
has no name accepted within 10 seconds is closed.

Visitors that stop reading can make the relay hold up to 32 MiB for each
tunnel. With the default limits and one tunnel, the relay stays under 128 MB
with every connection taken by such visitors; allow more memory if you raise
`-max-conns`. Around 64 of them, from at least two addresses, can hold up that
tunnel's other visitors until `-idle` closes them.

The relay logs its start, homes coming and going, the names each serves or is
refused, and a stats line for each interval with visitors. `-verbose` adds a
line for every visitor, with their address.

## Flags

### `bouncer relay`

| Flag | Default | Description |
|---|---|---|
| `-tls` | `:443` | TCP address for visitors' TLS connections |
| `-quic` | `:4443` | UDP address for homes' QUIC tunnels |
| `-http` | `:80` | TCP address for HTTP to HTTPS redirects (`""` disables) |
| `-key` | `relay.key` | identity key, created if missing; the pin comes from it |
| `-cert` | | optional CA-signed certificate for `-key`, instead of a self-signed one |
| `-roots` | system | PEM file of CAs that home certificates must chain to |
| `-allow-suffix` | | comma-separated domains homes may register names under |
| `-verify-dns` | `true` | refuse names whose DNS does not point here (a wildcard checks `_bouncer-check.<domain>` or `<domain>`) |
| `-public-ip` | detected | comma-separated public addresses for `-verify-dns` |
| `-verify-caa` | `true` | refuse names whose CAA records allow issuance without `dns-01` |
| `-caa-resolvers` | public | comma-separated DNS servers for CAA lookups |
| `-sni-timeout` | `5s` | time a visitor has to send its ClientHello |
| `-idle` | `2m` | close a visitor connection idle this long (`0` disables) |
| `-stats-interval` | `1h` | log traffic stats this often, when there were any visitors (`0` disables) |
| `-verbose` | `false` | log every visitor connection |
| `-max-conns` | `512` | concurrent visitor connections |
| `-max-conns-per-address` | `48` | concurrent connections from one visitor address, or one IPv6 /64 |
| `-max-tunnels` | `256` | concurrent home tunnels |

### `bouncer agent`

| Flag | Default | Description |
|---|---|---|
| `-relay` | required | relay QUIC address, e.g. `relay.example.com:4443` |
| `-cert` | required | PEM certificate chain; its names are registered |
| `-key` | required | PEM private key for `-cert` |
| `-backend` | required | local TLS server, e.g. `127.0.0.1:8443` |
| `-proxy-protocol` | `true` | send a PROXY v2 header to `-backend` |
| `-relay-pin` | | relay pin (`sha256:<hex>`) from its log |
| `-relay-ca` | | PEM file of CAs for a relay with a CA-signed certificate |
| `-insecure-relay` | `false` | do not verify the relay |
| `-acme-account` | required | ACME account URI that CAA must name |
| `-caa-issuer` | `letsencrypt.org` | the only CA that CAA may allow to issue; it must enforce `validationmethods` and `accounturi` |
| `-caa-resolvers` | public | comma-separated DNS servers for CAA lookups |
| `-skip-caa` | `false` | register names without checking CAA |
| `-idle` | `2m` | close a connection idle this long (`0` disables) |

With none of `-relay-pin`, `-relay-ca` and `-insecure-relay`, the relay needs
a certificate from a system CA for the host in `-relay`.

## Development

```sh
go vet ./... && go test -race ./...
```

The Kelso Gateway's frontend builds from a copy of this module in its bundle.
After changing it, run `shared-ui/sync.py` from the repository root.
