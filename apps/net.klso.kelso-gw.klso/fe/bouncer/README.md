# Bouncer

The gateway dials the saved IPv4 address over QUIC (UDP 43010 by default)
and tries the optional IPv6 address on the same port if that fails. The relay reads the
hostname from a visitor's TLS hello on TCP 443 and forwards the original bytes
to the gateway. The gateway holds the certificates and checks CAA. TCP 80
redirects only published names.

Save those addresses under Relay in the gateway's Settings. Enable the
relay for each domain under Domains and confirm the wildcard DNS changes.
For CAA and publishing a route, start with the [gateway's setup guide](../../README.md#through-a-bouncer-relay).
This page covers the VPS and the tests you can run on it.

## Running the relay

On a dedicated Linux VPS with systemd 250 or newer, use the systemd command
under **Settings → Relay**. It builds the commit of the kelso that
loaded the gateway with Git and Go and installs `bouncer.service` using sudo. Allow TCP 80 and 443 and UDP 43010.
Stop any other relay on those ports first.

When Settings shows no command, because kelso was not installed from a git
repository, run these commands in this directory from the matching checkout. Go 1.21 or newer can download the toolchain in `go.mod`.
On a small VPS you can also build on another machine for the target Linux
architecture and copy `bouncer`, `bouncer.service` and `install.sh` together.

```sh
CGO_ENABLED=0 go build -p 1 -trimpath -ldflags="-s -w" -o bouncer .
./install.sh
```

Paste the relay key from Settings when prompted. The installer encrypts it
with this machine's host key in `/etc/credstore.encrypted/bouncer-key`.
systemd supplies the credential at startup. The relay runs under a dynamic
UID with only the capability to bind low ports. The service has a 128 MiB
memory limit and no swap allowance for the default 256 slots. Raise the
memory limit too if you increase `-slots`.

The installer then says whether the relay stayed up and whether the gateway
connected with the key. It waits up to 45 seconds for the gateway. If the
relay's address is not saved in Settings yet, save it; Settings then shows
the connection. To look closer, [check the service](#checking-the-service).

To upgrade without changing the key, build the new binary and run
`./install.sh --keep-key`. To rotate, choose **New key** in Settings and run
`./install.sh` again. Anyone with the key can replace the connected gateway.
A replacement takes over immediately. The displaced gateway waits five minutes
before reconnecting. Update the gateway first, then Bouncer. The wire protocol is `bouncer/6`.

Settings also offers Docker. From a checkout:

```sh
docker build -t bouncer .
docker run -d --name bouncer-relay --restart unless-stopped --network host \
  --user 0:0 --cap-drop ALL --cap-add NET_BIND_SERVICE --read-only \
  -e BOUNCER_KEY=<relay key> bouncer
```

Use `-quic :43011` to change the UDP port or `-verbose` to log each visitor.

Each report includes the first 64 admission refusals since the previous report
for Live, with the visitor address and the TLS name when available. Reports
normally go out every five seconds when there is activity. Use `-refusals N`
(0 to 1024) to change the sample limit. Zero sends only counters. The counters
include every refusal even when the sample fills or a report fails.

### Checking the service

```sh
systemctl is-enabled bouncer
systemctl is-active bouncer
systemctl show bouncer -p DynamicUser -p CapabilityBoundingSet -p MemoryMax -p MemorySwapMax
sudo ss -lntup | grep bouncer
sudo journalctl -u bouncer -n 20
```

Expect the bind capability alone, TCP 80 and 443, UDP 43010 unless changed,
128 MiB and zero swap. A listening process shows only that the service
started. Check the tunnel under **Settings → Relay**, then open a published
app from outside your LAN to test the whole path. A name the gateway says
the relay carries has been sent to the connected relay. That does not show
that public DNS or the VPS's firewall lets a visitor reach it.

On a replacement VPS, run setup again with the gateway's key: the encrypted
credential on disk works only on the machine that made it. If the key may
have leaked, choose **New key** first. Keep the Docker command private too.

## Who gets in

Home decides, in every State it sends, with `limit` and `close`. A State
that leaves both out admits nobody, so nothing is open by default.

| Decision | New visitors | Visitors already connected |
| --- | --- | --- |
| `"limit": 256` | Admitted while fewer than the limit are active | Kept |
| `"limit": 0` | Refused | Kept until they finish |
| `"close": true` | Refused | Ended at once, counted as `closed` |

The relay applies the smaller of the limit and its `-slots`, and reports it as
`limit` beside `slots`. Lowering the limit below the number connected ends
nobody. The gateway sends Close when no route has Internet on, and applies the
same decision itself to the connections the relay hands it.

Set the limit under **Settings → Relay**. With none set, the gateway asks for
1,024 and the relay clamps that to its slots. A connection kept after the
limit drops can carry more requests until it closes. Close also stops the
redirects on TCP 80. A limit of 0 and a full relay still redirect published
names.

The relay applies address and hostname filters early. The gateway enforces
every rule again itself, including those too many or too specific to send,
and admits a visitor from the relay only for a name it told the relay to
carry. A visitor on this path always counts as from the internet. A relay can
report a wrong address or wrong counters. It cannot sign anyone in.

## Changing a decision

Start with a row in [the gate tests](internal/visit/gates_test.go).
`Add` sees usage, `Route` sees a visitor, the published State and whether
the relay is full, and `ToClose` sees a visitor, State and elapsed idle time.
Keep sockets, timers and locks in [relay](relay/visitors.go). Only
`finish` removes a registered visitor. Admission refusals are counted before
registration. Home applies the same
split in [publish](../tunnels.go) and [planRelay](../rules.go).

Run `go test ./internal/visit` for decisions alone or `go test -race ./...`
for real loopback TLS and QUIC as well. To try the gateway and relay together,
run `./dev.sh rig` in the gateway bundle.

## Relay memory and capacity

Run `./capacity.sh` with Docker. The load generator shares the relay's isolated
loopback network and has its own memory budget. It fills all but 16 slots
with stalled downloads, opens 256 silent connections and checks their timeout
counts, then downloads 20 files while the original readers remain stalled.
The State has 100 names, 64 filters and 1,024 ranges.

| Command | Slots | Relay cap | Observed peak |
| --- | ---: | ---: | ---: |
| `./capacity.sh` | 256 | 128 MiB | 115.3 MiB |
| `./capacity.sh 512 256` | 512 | 256 MiB | 199.0 MiB |
| `./capacity.sh 1024 512` | 1,024 | 512 MiB | 380.3 MiB |

All 20 downloads finished in each run on local Linux containers on a Mac.
These are individual cgroup peaks. Allow extra memory for the OS and for
building the binary. Repeat the test after changing QUIC versions or buffers.

The relay holds counters in memory while home is away. Reports contain deltas.
A disconnect after a successful write can lose a Report before home reads it.

## Full relay and home network tests

The regular suite runs `TestFullRelay` on loopback with 32 slots. It checks
refusals, slot reuse, existing streams, filter changes, name withdrawal and
gateway replacement. Run it alone with `go test -race -run '^TestFullRelay$' ./relay`.

Run `./live.sh` to rehearse the longer test in an isolated Linux container.
It holds all 256 default slots for 10 seconds, then tests restart and silent
packet loss on real clocks. Allow just over a minute for the whole run.

For a real home-to-VPS run, use a Linux amd64 or arm64 SSH host with an
executable /tmp and a spare UDP port reachable from home. Substitute its
SSH alias and public IPv4 address below. Leave the production port alone.

```sh
./live.sh my-vps 192.0.2.10:43011 30m
BOUNCER_OUTAGE=1h ./live.sh my-vps 192.0.2.10:43011 30m
```

The script copies a temporary test binary over SSH and sends a disposable
key over stdin. Keep SSH connected. Only QUIC crosses the network under
test. The VPS generates TLS visitors on loopback and home runs the tunnel
client with a TLS echo server. The worker logs combined visitor and relay
heap usage. Use `capacity.sh` for the relay's separate memory budget.

The test rejects visitor 257, blocks one address, refills and exchanges data
on every stream throughout the hold (default 30 minutes), dropping every
50th outbound UDP packet. It then restarts the relay at capacity, refills
and silently cuts both directions of the test tunnel. Home sends keepalives
every 5 seconds. With a 15-second QUIC idle timeout the relay notices a cut
after 15 seconds and the local rehearsal's home after about 20. Until the
relay notices, it still sends new visitors into the dead tunnel. A run from
home to a VPS with the earlier 10 and 30 seconds took 40. BOUNCER_OUTAGE sets a minimum cut duration.
On recovery the test checks the latest State, fills all slots again,
checks traffic and counters, then drains the relay.
