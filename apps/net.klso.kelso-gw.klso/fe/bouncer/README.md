# Bouncer

The gateway dials one relay over QUIC on UDP 43010. The relay reads the
hostname from a visitor's TLS hello on TCP 443 and forwards the original bytes
to the gateway. The gateway holds the certificates and checks CAA. TCP 80
redirects only published names.

## Running the relay

Settings builds the relay from the `latest` release. When testing an unreleased
gateway, build the matching relay here with `docker build -t bouncer .` and use
the run portion of the Settings command. To build without Docker, run
`go build -o bouncer .` here. Give the executable permission to bind ports
80 and 443 and supply the gateway's key in `BOUNCER_KEY`. Run `./bouncer`.
Use `-slots` to change capacity, `-quic :43011` to listen on another UDP port,
or `-verbose` to log each visitor.

Anyone with the key can replace the connected gateway. Change the key in
Settings and rerun the setup command if it leaks. A replacement takes over
immediately. The displaced gateway waits five minutes before reconnecting.
Update both ends together. The wire protocol is `bouncer/5`.

## Who gets in

Home decides, in every State it sends: `{"limit": n}` or `{"close": true}`.
A State without exactly one of them is refused, so nothing is open by default.

| Decision | New visitors | Visitors already connected |
| --- | --- | --- |
| `{"limit": 256}` | Admitted while fewer than the limit are active | Kept |
| `{"limit": 0}` | Refused | Kept until they finish |
| `{"close": true}` | Refused | Ended at once, counted as `closed-by-home` |

The relay applies the smaller of the limit and its `-slots`, and reports it as
`limit` beside `slots`. Lowering the limit below the number connected ends
nobody. The gateway sends Close when no route has Internet on, and applies the
same decision itself to the connections the relay hands it.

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
