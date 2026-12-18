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
Use `-slots` to change capacity or `-verbose` to log each visitor.

Anyone with the key can replace the connected gateway. Change the key in
Settings and rerun the setup command if it leaks. A replacement takes over
immediately. The displaced gateway waits five minutes before reconnecting.
Update both ends together. The wire protocol is `bouncer/4`.

## Changing a decision

Start with a row in [the gate tests](internal/visit/gates_test.go).
`Add` sees usage, `Route` sees a visitor, the published State and whether
the relay is full, and `ToClose` sees a visitor, State and elapsed idle time.
Keep sockets, timers and locks in [relay](relay/visitors.go). Only
`finish` removes a visitor and counts the reason. Home applies the same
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
