# Bouncer

Bouncer publishes TLS services from a home behind NAT or CGNAT through a
public relay, without opening ports at home and without giving the relay the
TLS key. The visitor's address reaches home in a PROXY protocol v2 header.

```text
visitor ──TLS──▶ bouncer relay (VPS) ◀══ QUIC tunnel, dialed from home ══ bouncer agent ──▶ your TLS server
                 routes by server name,
                 never decrypts
```

- **`bouncer relay`** runs on a public host. Homes prove they know its key;
  the relay then forwards visitors whose TLS server name (SNI) matches one a
  home registered, without terminating TLS. It keeps nothing on disk.
- **`bouncer agent`** runs at home in front of an existing TLS server (Caddy,
  nginx, Traefik). It dials the relay, registers the names on its certificate,
  and forwards each visitor to `-backend`, with or without a PROXY v2 header.

The relay and its homes share one key, `BOUNCER_KEY`, read from the
environment. Make one with `openssl rand -hex 32`. With `-allow-suffix`, a home
also needs a certificate from a public CA for each name it registers.

Go programs can embed the home side directly: `tunnel.Client` is a
`net.Listener` whose connections carry the visitor's address. The agent is a
thin wrapper around it.

## Running the relay

We recommend a dedicated VPS with **512 MiB of RAM**. Start with the
default limit of **512 simultaneous visitor connections**. See
[Relay memory and capacity](#relay-memory-and-capacity) before raising it.

Build a static binary (Go 1.27 or newer):

```sh
CGO_ENABLED=0 go build -trimpath -ldflags="-s -w" -o bouncer .
sudo install bouncer /usr/local/bin/
```

Point DNS for each published name at the relay. In the relay host's firewall,
open TCP `443` for visitors, UDP `43010` for homes' QUIC tunnels, and TCP `80`
for redirects to HTTPS.

Put the key in a file only root can read:

```sh
sudo sh -c 'umask 077 && mkdir -p /etc/bouncer && echo "BOUNCER_KEY=$(openssl rand -hex 32)" > /etc/bouncer/relay.env'
```

A systemd unit, `/etc/systemd/system/bouncer-relay.service`:

```ini
[Unit]
Description=Bouncer relay
After=network-online.target
Wants=network-online.target

[Service]
EnvironmentFile=/etc/bouncer/relay.env
ExecStart=/usr/local/bin/bouncer relay -allow-suffix example.com
DynamicUser=yes
AmbientCapabilities=CAP_NET_BIND_SERVICE
Restart=always
RestartPreventExitStatus=2
MemoryMax=128M
Environment=GOMEMLIMIT=80MiB

[Install]
WantedBy=multi-user.target
```

```sh
sudo systemctl enable --now bouncer-relay
```

systemd reads `relay.env` as root before starting the relay as its own user.
Without a leading `-` on `EnvironmentFile=`, a missing file stops the service
rather than starting it without a key. Never put the key in an `Environment=`
line: any user can read those. Bouncer exits with 2 when it refuses its
settings, and `RestartPreventExitStatus=2` makes that a plain failure rather
than a restart loop; `journalctl -u bouncer-relay` says what to fix.

The relay detects its public addresses from its network interfaces. Behind
1:1 NAT, where the public address is on no interface, pass it with
`-public-ip 203.0.113.10`. Leave out `-allow-suffix` to let any home with the
key register any name, for a relay only you use, or a test on one machine.
For high QUIC throughput on Linux, raise UDP buffers:
`sysctl -w net.core.rmem_max=7500000 net.core.wmem_max=7500000`.

## Running the agent

The agent needs the relay's key, the certificate and key your TLS server uses,
and the ACME account the certificate was issued under. Copy the relay's
`relay.env` line into `/etc/bouncer/agent.env`, owned by root with mode
`0600`, then:

```ini
[Unit]
Description=Bouncer agent
After=network-online.target
Wants=network-online.target

[Service]
EnvironmentFile=/etc/bouncer/agent.env
ExecStart=/usr/local/bin/bouncer agent \
  -relay relay.example.com:43010 \
  -cert /etc/letsencrypt/live/example.com/fullchain.pem \
  -key /etc/letsencrypt/live/example.com/privkey.pem \
  -backend 127.0.0.1:8443 \
  -acme-account https://acme-v02.api.letsencrypt.org/acme/acct/<id>
Restart=always
RestartPreventExitStatus=2

[Install]
WantedBy=multi-user.target
```

It registers every name on the certificate and logs, per name, whether the
relay accepted it and why not. When the certificate files change it opens a
new tunnel with the renewed certificate; connections on the old tunnel carry
on until they finish. Pass `-proxy-protocol=false` if the backend does not
read PROXY v2 headers. A wrong key shows as `the relay refused the key`, and
the agent keeps retrying.

## Running with Docker

```sh
docker build -t bouncer "https://github.com/nepthar/kelso.git#latest:bouncer"

docker run -d --name bouncer-relay --restart unless-stopped --network host --user 0:0 --cap-drop ALL --cap-add NET_BIND_SERVICE --read-only -e BOUNCER_KEY=<key> bouncer relay -allow-suffix example.com
```

The relay uses the host's network: with `-p` port mappings it would see
Docker's addresses in place of visitors' and of its own public ones. It runs
as root with only the capability to bind ports 80 and 443, since on the
host's network no other user can. The key shows in `docker inspect`, to
anyone who can run docker and so is root already. Behind 1:1 NAT, add
`-public-ip`.

For the agent, ensure UID `65532` can read the mounted certificate and private
key (or pass `--user`):

```sh
docker run -d --name bouncer-agent --restart unless-stopped --network host \
  -e BOUNCER_KEY=<key> -v /etc/letsencrypt:/certs:ro \
  bouncer agent -relay relay.example.com:43010 \
    -cert /certs/live/example.com/fullchain.pem -key /certs/live/example.com/privkey.pem \
    -backend 127.0.0.1:8443 \
    -acme-account https://acme-v02.api.letsencrypt.org/acme/acct/<id>
```

## Security model

- **The relay never sees plaintext.** TLS runs end to end between the visitor
  and home. The relay sees server names, addresses and traffic volume.
- **The key proves each side to the other.** After the QUIC handshake, the
  home sends an HMAC of that TLS session's exported keying material under the
  key; the relay answers with its own only if the home's was right. The key
  is never sent, and a proof is good for that one session, so no one between
  home and relay can pass it on. The relay's certificate is a throwaway made
  at each start: the key, not the certificate, is what the home trusts.
  Without the key, someone between home and relay can learn neither names nor
  visitors, nor invent visitor addresses.
- **The home proves first**, so a stranger gets nothing to guess the key
  from offline. A wrong key is logged with the address it came from. Use a
  key from `openssl rand -hex 32`; shorter than 32 characters is refused.
- **`-allow-suffix` adds certificates.** A home must then also present a
  certificate for each name, chaining to a system CA, for server
  authentication (the usual web certificate). TLS 1.3 proves the home holds
  its private key. Each name must be under the suffix, its DNS must point at
  the relay, and its CAA records must allow only `dns-01`. The tunnel closes
  when the certificate expires. The key is checked first: a stranger learns
  nothing about which certificates the relay accepts.
- **Someone with a leaked key** can, without `-allow-suffix`, claim any name.
  The newest claim wins, so they then receive that name's visitors, though
  not their plaintext, since they hold no certificate a visitor trusts. A CA
  that validates over the network (HTTP-01, TLS-ALPN-01) would reach them too,
  and could issue them one. The CAA record below stops that. With
  `-allow-suffix` they also need a certificate for the name, so they can
  claim only names they could already get certificates for. In either mode
  they can pose as the relay to a home whose traffic they can intercept. Make
  a new key and give it to the relay and every home.
- **Lock certificate issuance with CAA.** DNS for a published name points at
  the relay, so whoever controls the relay, or holds the key of a relay
  without `-allow-suffix`, could pass an HTTP-01 or TLS-ALPN-01 challenge and
  get a certificate of their own. A CAA record that allows only `dns-01`,
  from your ACME account, stops that:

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
  A relay with `-allow-suffix` checks the same records, but it cannot know
  which CA or account is yours, so it only catches records that allow other
  validation methods or no CAA at all; the agent's check is the one that
  protects you from a compromised relay.
- **CAA lookups go to public resolvers** (`-caa-resolvers`, by default
  Cloudflare, Google and Quad9), because a home's split DNS may answer
  differently from what a CA sees. A lookup that fails, times out or returns
  SERVFAIL refuses the name.
- **The visitor address is what the relay observed.** Trust it as far as you
  trust the relay, and never treat a relayed visitor as local because the
  address looks local: behind CGNAT, strangers share your public address.
- **Keep the backend's PROXY protocol port private.** Anyone who can reach it
  can claim any visitor address.

### Filters and limits

A home can send filters with its names. Each filter covers a set of CIDRs
(or any address) and some or all of the tunnel's names. It can expire after
a number of seconds. The relay checks new visitors before forwarding them
and checks open connections once a second. It reports both kinds of drops
in the filter's count. The relay keeps names and filters in
memory; after a relay restart, homes reconnect and send them again.

When two tunnels claim the same name the newer one gets it, the older one is
told, and the relay logs the move. A home that reconnects therefore takes over
from its own dead tunnel at once. An exact name wins over a wildcard.

The relay bounds what a home can make it hold: 100 names, 64 filters and 1024
CIDRs per tunnel, 64 KiB per control message, one control stream per tunnel,
four tunnels per certificate key with `-allow-suffix`, `-max-tunnels` tunnels
and `-max-conns` visitor connections, `-max-conns-per-address` from one
address. A tunnel that has no name accepted within 10 seconds is closed.

### When the relay is flooded

At `-max-conns` the relay closes each new visitor at once. After closing 100 that
way in 10 seconds it takes no new visitors for 5 minutes, on either port. It
resets them without reading anything, for every home, and tells each home.
Streams already open carry on. A visitor turned away for its own
`-max-conns-per-address` does not count, so one address cannot close the relay:
at the defaults it takes 11. Restart the relay to open it sooner.

### Connections without the key

A connection that has not yet proved the key takes no `-max-tunnels` slot. It
has 5 seconds to do so, and the relay lets 32 wait at once, 4 from one
address (or IPv6 /64); a stranger can therefore delay new tunnels, but not
take over or close existing ones.

Each tunnel has a shared 32 MiB QUIC receive window.
Once a second the relay closes idle connections and those with a write
stuck in either direction for `-idle`. Time spent waiting for bandwidth
doesn't count toward that timeout.

A blocked write to a visitor and a download waiting for bandwidth both
stop the relay reading from the tunnel. After a second of either wait,
the relay counts a full 512 KiB stream against the shared window, even if
less is queued. Above 56 such streams it closes those waiting longest
first until 56 remain, leaving an estimated 4 MiB for other traffic.
This check and filters still apply with `-idle 0`.

The relay logs its start, homes coming and going, the names each serves or is
refused, and a stats line for each interval with visitors. `-verbose` adds a
line for every visitor, with their address.

### Relay memory and capacity

We chose 512 connections to keep the relay itself within a 128 MiB memory
budget on one tunnel. Each established connection uses two 32 KiB copy
buffers, even when quiet. Doubling the limit with `-max-conns 1024` doubles
the space those buffers use at capacity. Each tunnel can carry at most
1,024 connections, even if you raise the relay-wide limit further.

We ran a short local test in a Linux container with one CPU and one tunnel.
After each TLS connection received 32 KiB, we stopped all visitors from
reading while the home kept sending.

| Simultaneous connections | Copy buffers (included) | Quiet relay | Peak during stalls | Peak TCP send queues (separate) |
|---:|---:|---:|---:|---:|
| 512 | 32 MiB | 45 MiB | 105 MiB | 42 MiB |
| 1,024 | 64 MiB | 68 MiB | 141 MiB | 81 MiB |

The container reported no socket memory, so we measured queued TCP data
separately. The peaks occurred at different times. At 512 connections,
the relay alone peaked just 23 MiB below its budget. At 1,024 it exceeded
that budget. We recommend **512 MiB for the VPS** to leave room for Linux,
socket buffers and other tunnels.

## Flags

### `bouncer relay`

| Flag | Default | Description |
|---|---|---|
| `-tls` | `:443` | TCP address for visitors' TLS connections |
| `-quic` | `:43010` | UDP address for homes' QUIC tunnels |
| `-http` | `:80` | TCP address for HTTP to HTTPS redirects (`""` disables) |
| `-allow-suffix` | | comma-separated domains homes may register names under; each name then also needs a certificate, DNS pointing here (a wildcard checks `_bouncer-check.<domain>` or `<domain>`) and CAA allowing only `dns-01` |
| `-public-ip` | detected | comma-separated public addresses DNS must point to, with `-allow-suffix` |
| `-caa-resolvers` | public | comma-separated DNS servers for CAA lookups, with `-allow-suffix` |
| `-sni-timeout` | `5s` | time a visitor has to send its ClientHello |
| `-idle` | `2m` | close a visitor connection idle or stuck this long (`0` disables) |
| `-stats-interval` | `1h` | log traffic stats this often, when there were any visitors (`0` disables) |
| `-verbose` | `false` | log every visitor connection |
| `-max-conns` | `512` | concurrent visitor connections |
| `-mbps-per-address` | `0` | Mbps shared by all streams from one IPv4 address or IPv6 /64, separately in each direction with a 32 KiB burst. Zero is unlimited. |
| `-max-conns-per-address` | `48` | concurrent connections from one visitor address, or one IPv6 /64 |
| `-max-tunnels` | `256` | concurrent home tunnels |

### `bouncer agent`

| Flag | Default | Description |
|---|---|---|
| `-relay` | required | relay QUIC address, e.g. `relay.example.com:43010` |
| `-cert` | required | PEM certificate chain; its names are registered |
| `-key` | required | PEM private key for `-cert` |
| `-backend` | required | local TLS server, e.g. `127.0.0.1:8443` |
| `-proxy-protocol` | `true` | send a PROXY v2 header to `-backend` |
| `-acme-account` | required | ACME account URI that CAA must name |
| `-caa-issuer` | `letsencrypt.org` | the only CA that CAA may allow to issue; it must enforce `validationmethods` and `accounturi` |
| `-caa-resolvers` | public | comma-separated DNS servers for CAA lookups |
| `-skip-caa` | `false` | register names without checking CAA |
| `-idle` | `2m` | close a visitor connection idle or stuck this long (`0` disables) |

Both read `BOUNCER_KEY` from the environment and remove it; there is no flag
for it.

## Development

```sh
go vet ./... && go test -race ./...
```

The Kelso Gateway's frontend builds from a copy of this module in its bundle.
After changing it, run `shared-ui/sync.py` from the repository root.
