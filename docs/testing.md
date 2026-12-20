# Testing

```bash
./check.sh       # every suite, at once; prints only failures
uv run pytest    # kelso's own tests
```

**This is what "test it" means.** A pass is enough to call a change tested,
unless it touches something under [Use a live host](#trying-the-gateway-and-bouncer)
or [Live tests](#live-tests). Then say which part a live host should check, and
ask before going there.

`./check.sh gw fe` runs only those; `./check.sh help` lists the names. It takes
about a minute, or half that when no Go code changed. Don't add `-count=1` to
`go test` without a reason: Go skips packages whose files have not changed.

Kelso's own tests, described below, are around 1,400 and take ~25s in one
process. `-n auto` runs one worker per core, so a test must not count on
another having run, or on a fixed port or path outside its `tmp_path`.
`--durations=20` lists the slowest; if per-test cost climbs, a rule below has
been broken.

## How it works

**Commands run in this process.** `KelsoEnv.run` calls `kelso.cli.main.run`
directly, captures stdout, stderr and `logging`, and returns a `Result` shaped
like `subprocess.CompletedProcess`. So the `kelso_env` fixture sets
`KELSO_ROOT` and `chdir`s to the kelso root as real process state.
`KelsoEnv.run_subprocess` is for a test that needs a separate process
(cross-process lock contention) and would be vacuous otherwise.

**Tests must never reach the real docker daemon.** `tests/conftest.py` shadows
`docker` with a guard that refuses and *records* the call: kelso calls docker
with `check=False` in places, where a refusal would look like "nothing is
running". `kelso_env` installs a working fake ahead of the guard.

**Docker is a function call, not a process.** The fake and the guard live in
`tests/fakedocker.py`; `use_fake_docker` swaps them in for `subprocess` in the
only two places kelso starts docker (`kelso/lib/docker.py` and
`kelso/lib/lifecycle/rootfs.py`). Everything around the process start still
runs: arguments, streaming into a sink, error tails, JSON parsing. The fake
appends every call to `kelso_env.docker_log` and keeps containers in
`kelso_env.docker_state`; assert on those. Run for real: `bin/docker` (the same
fake as an executable) for kelso started by `run_subprocess`, and
`test_a_streamed_failure_hands_the_error_a_tail`, which streams from an actual
child. If kelso starts docker from a new module, patch it in
`use_fake_docker` too. Nothing fails if you forget: the call reaches
`bin/docker` and works, at the cost of an interpreter per call.

**Git is never run.** `GitStub` in `conftest.py` stands in for `subprocess`
in `kelso/lib/git.py` for every test. It records each command in
`git_stub.calls` and prints what `git_stub.replies` says for it, or nothing:
`git_stub.replies["status --porcelain=v1"] = "?? mine.txt\0"`. An exception
as a reply makes the command fail.

**Keep per-test cost small.** An autouse fixture runs 1,200 times.
`tmp_path_factory.mktemp` lists every folder made so far, so autouse fixtures
take folders under the session's `session_dir`. The argparse tree is built
once per session (`one_parser`), and `psutil.cpu_percent` is stubbed to a
fixed value, since the real one sleeps. Textual's pilot sleeps ~60ms per key,
so a TUI test types little.

`KELSO_LOCK_TIMEOUT` overrides the 5s lock acquire timeout; the suite sets it
to 0, so a held lock is refused at once.

## Layout

| File | Covers |
|---|---|
| `test_logtab.py` | The append-only key-value log |
| `test_routes.py`, `test_ports.py` | Route records and host port allocation |
| `test_config_schema.py` | Config store, encryption, binds, metadata |
| `test_spec.py` | Manifest bytes in, `AppSpec` out |
| `test_bundle_md.py` | Single-file `.klso.md` bundles |
| `test_compose.py` | `AppSpec` + run data out to a compose file; readiness |
| `test_repo.py` | Repos and mirroring: the git commands issued, and what kelso makes of a checkout |
| `test_repo_catalog.py` | Several repos: the catalog, ambiguity, and bindings |
| `test_layout.py` | Loading: the run dir, volume links, re-loading |
| `test_observations.py` | Where an app stands, and whether what runs is current |
| `test_cli.py` | The command surface — exit codes, output, disk state |
| `test_lock.py` | Kelso + app locks; who holds them and for how long |
| `test_backup.py` | Backups and restore, against a fake restic that keeps plain files (`fakerestic.py`) |
| `test_restic.py` | Restic in its pinned container; the round trip is `docker`-marked |
| `test_docker.py` | That the docker guard actually fails a stray call |
| `test_gateway_containers.py` | kelso-gw and a Bouncer relay in real containers; `docker`-marked |
| `test_config_edit.py` | Editing config.toml: comments kept, invalid results refused |
| `test_api.py` | kelsod's routes, its refusals, and jobs run to completion |
| `test_jobs.py` | Job: parse first, then file a run log, then do the work |
| `test_activity.py` | The activity log: kelso's own run output, on disk and indexed |
| `test_shell.py` | `kelso shell`, and kelsod's shell PTY (a local `sh` stands in for the container) |
| `test_metrics.py` | Volume-size and host-resource metric jobs |
| `test_icon.py` | App icons kelsod finds and keeps, against a fake app (`Site`) |

`spec_of` in `conftest.py` (used by `test_spec.py` and `test_compose.py`)
takes manifest TOML through the real parse-and-validate path to an `AppSpec`.
Try it before writing a CLI test: most questions about what a manifest
*means* are answered in a hundredth of the time.

## Trying the gateway and Bouncer

Each half of kelso-gw has tests that fake the other: `gw/` in Python and `fe/`
in Go. `TestBothHalves` in `fe/rig_test.go` runs the real controller, frontend
and relay together. A change to what the halves send each other needs a case
there.

`./check.sh docker` runs tests in real containers, without kelso's own install.
GitHub does not run it, so run it here before a pull request.
`tests/test_gateway_containers.py` starts kelso-gw's units as its manifest
gives them, and the relay with the Docker command Settings shows. For the
recommended systemd service, follow the [VPS checks](../apps/net.klso.kelso-gw.klso/fe/bouncer/README.md#checking-the-service)
separately. One visitor is at home
and one on a separate "internet" network. It covers the build unit, users and
read-only mounts, both commands' flags, kelso's own gateway client, the Internet
switch, rules at home and at the relay, replacing the key and a restart. The
gateway has `GW_SELF_SIGNED=1`, which makes its own certificates and needs no
domain or CA; the manifest leaves it out on purpose.

To try something by hand, run the same thing with curl commands to visit it:

```bash
cd apps/net.klso.kelso-gw.klso && ./dev.sh rig
```

It starts in seconds, prints how to use it and needs no Docker, domain, real
certificate or internet. Ports and folders are its own, so several can run at
once. It has a signed-in admin, an API token, and visitors at home, through the
relay and from any address you name. Restart it after an edit.

For the three admission and eviction decisions, run `go test ./internal/visit`
from `apps/net.klso.kelso-gw.klso/fe/bouncer`. Run `./capacity.sh` in the same
folder for the [stalled download test](../apps/net.klso.kelso-gw.klso/fe/bouncer/README.md#relay-memory-and-capacity).

Use a live host only for what these leave out:

- Ports on the host's own network: telling a LAN visitor from the internet by
  the container's network, and an app on loopback reached as
  `host.docker.internal`
- Let's Encrypt, and a real domain's address and CAA records
- A real Cloudflare Tunnel: its Origin Server Name and `CF-Connecting-IP`
- kelsod's sockets: signing in to apps, and the Status page's charts and app icons
- Upgrading a gateway that already has data
- A browser on an app's own address: its cookies, going to `home` to sign in and
  back, the `/.kelso/open` handoff, websockets and event streams
- IPv6 visitors, NAT and real network delays

## Live tests

Not automated, deliberately: a fake would only test the fake. Run them by hand
against a real kelso root before a release or after touching the area.

**Backup and restore of real volume data.** Restic runs in its own container,
and restore puts volumes back with `cp -a` in a throwaway one
(`lifecycle/rootfs.py`), because containers write files as root.
`test_backup.py`'s fake restic copies plain files as an ordinary user, and
`test_restic.py`'s `docker`-marked round trip runs real restic without
root-owned files, so the root part is untested. On macOS that round trip also
checks Docker Desktop's file sharing still reads with `restic-seccomp.json` in
place; without it every backed-up file fails with `input/output error`.
Check: backing up an app with root-owned files in a data volume, ownership and
modes preserved on restore, symlinks *inside* a volume not dereferenced, data
restored intact. Also: an interrupted restore leaves `var/temp/restore/<app>`
for `kelso cleanup` to name; `backups/` linked to an unmounted share is
refused; kelso pulls the pinned restic image on a host without it.

**Refusing to run as root.** `refuse_root` is unit-tested against a faked uid,
not against a real `sudo kelso …`.

**Real `docker compose up` / `down`.** The fake in `conftest.py` knows four
argument shapes. Untested: image pull, `${__KELSO_CONFIG__*}` interpolation
reaching the container, restart policies, `depends_on` ordering, drift between
compose versions.

**`kelso up` at boot.** `test_updown.py` drives the ordering against the fake,
with settle time zero. Untested, after a reboot: Docker leaves
`restart = "yes"` (`on-failure:5`) containers down; kelsod starts run_group
`always` before it listens and queues an `up` that starts, by `run_group`,
every app not stopped with `kelso stop`; a real healthcheck's `(healthy)` ends
a group's wait; an app with no healthcheck is held 10 seconds before the next
group; `sudo systemctl stop kelsod` takes run_group `always` down with it.
Also what docker leaves of an app's containers across a reboot, which decides
whether `kelso ps` says `down`, `finished` or `failed` for an app `up_at_boot`
did not start.

**A multi-container app.** `net.klso.unifi-network-application.klso`: two
units, a generated secret shared between them, a real health dependency.

**Nginx Proxy Manager gateway provider.** `test_cli.py` stubs the provider and
pins only *when* kelso calls it. Against a real NPM: token fetch, cache and
expiry, the wildcard certificate lookup, refusing a route another app owns,
`kelso stop` taking the route down, teardown on reload and `kelso unload`.

**`logs -f`.** Streaming and TTY behavior; Ctrl-C exits 130 without a
traceback.

**`kelso system init` on a fresh host.** Ownership and permissions of the volume
roots as a non-root user, on a filesystem that is not the developer's.

**`kelso repo add` against real GitHub, with real git.** Untested, since the
suite never runs git: `fetch --depth 1 --filter=blob:none` with
`sparse-checkout` brings only the folder, `ls-remote` peels an annotated tag,
a second mirror replaces the first, the executable bit, and `kelso system init`
and `system update --post` commit the local and staples repos.

**Apps behind kproxy.** `test_restricted.py` and `test_net.py` check the
compose file, rules and admin calls kelso makes, not what docker or kproxy do
with them. On a Linux host with docker 27 or newer, and once on Docker
Desktop: kproxy's `kproxy/itest/run.sh`, then
`kelso config demo-network lan_address=<host:port>`, `kelso start demo-network`
and `kelso cmd demo-network probe`, which exits non-zero on any unexpected
result. Also check the app can't reach the host (its sshd, `docker0`, on Docker
Desktop `host.docker.internal`), a `web` host resolving to a private address is
refused, and the route answers from outside. For `kelso net`: put an app in
`ask`, see a held domain in `kelso net` and `kelso ps`, allow it, and see the
app reach it without a restart.

**App icons from kelsod.** `test_icon.py` fakes what an app answers. On a host:
kelso-ui in `restrict` starts with only `pythonhosted.org` and shows apps'
icons; kelso-gw's Routes page shows them through the app socket; an app on a
self-signed port gives its icon; an app first asked about while stopped gets
its icon once started; a reload drops `var/run/<app>/icon.*`.
