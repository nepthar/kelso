# Testing

```bash
uv run pytest
```

Around 1,200 tests in ~20s, in one process. `-n auto` runs them in parallel,
one worker per core, so a test must not count on another having run, or on a
fixed port or path outside its `tmp_path`. `--durations=20` lists the slowest.
If the per-test cost starts climbing, something below has been violated.

## How it works

Commands run **in this process**. `KelsoEnv.run` calls `kelso.cli.main.run`
directly and captures stdout, stderr, and `logging` output; it returns a
`Result` shaped like `subprocess.CompletedProcess`. Spawning an interpreter per
command used to cost ~0.12s and bought nothing — the environment is already
isolated by the `kelso_env` fixture.

Two consequences worth knowing:

- The fixture sets `KELSO_ROOT` and `chdir`s to the kelso root, because
  those used to be `subprocess.run` arguments and now have to be real process
  state.
- `KelsoEnv.run_subprocess` exists for the one case that needs a genuinely
  separate process (cross-process lock contention). Reach for it only when the
  test would be vacuous otherwise.

**Tests must never reach the real docker daemon.** `tests/conftest.py` shadows
`docker` with a guard that both refuses and *records* the call — recording
matters because kelso calls docker with `check=False` in places, which would
turn a refusal into an empty result that looks like "nothing is running".
`kelso_env` installs a working fake ahead of the guard.

**Docker is a function call, not a process.** Both the fake and the guard live
in `tests/fakedocker.py`, and `use_fake_docker` swaps them in for the
`subprocess` module in the only two places kelso starts docker
(`kelso/lib/docker.py` and `kelso/lib/lifecycle/rootfs.py`). Everything kelso
does around the process — arguments, streaming into a sink, error tails, JSON
parsing — still runs; only the process start is skipped. A Python interpreter
per docker call used to be ~45s of the suite. The fake appends every call to
`kelso_env.docker_log` and keeps containers in `kelso_env.docker_state`, so
assert on those. Two things still run for real: `bin/docker` (the same fake,
as an executable) for kelso started by `run_subprocess`, and
`test_a_streamed_failure_hands_the_error_a_tail`, the one test that streams
from an actual child. If kelso starts docker from a new module, patch it in
`use_fake_docker` too. Nothing fails if you forget -- under `kelso_env` the
call reaches `bin/docker` and works -- it is just an interpreter per call
again, and the suite gets slow.

**Git is never run.** `GitStub` in `conftest.py` stands in for `subprocess`
in `kelso/lib/git.py`, for every test. It records each command in
`git_stub.calls` and prints what `git_stub.replies` says for it, or nothing.
A test asserts on the commands kelso issued and sets the output it needs:
`git_stub.replies["status --porcelain=v1"] = "?? mine.txt\0"`. An exception
as a reply makes the command fail.

**What every test pays, keep small.** An autouse fixture runs 1,200 times.
`tmp_path_factory.mktemp` lists every folder made so far, so the autouse
fixtures take folders under the session's `session_dir` instead. The CLI's
argparse tree is built once for the session (`one_parser`), and
`psutil.cpu_percent` is stubbed to return a fixed value, because the real one
sleeps for its sample. Textual's
pilot sleeps ~60ms after each key it presses, so a TUI test types little.

`KELSO_LOCK_TIMEOUT` overrides the 5s lock acquire timeout; the suite sets it
to 0, so a held lock is refused on the first try with no wait.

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
| `test_config_edit.py` | Editing config.toml: comments kept, invalid results refused |
| `test_api.py` | kelsod's routes, its refusals, and jobs run to completion |
| `test_jobs.py` | Job: parse first, then file a run log, then do the work |
| `test_activity.py` | The activity log: kelso's own run output, on disk and indexed |
| `test_shell.py` | `kelso shell`, and kelsod's shell PTY (a local `sh` stands in for the container) |
| `test_metrics.py` | Volume-size and host-resource metric jobs |
| `test_icon.py` | App icons kelsod finds and keeps, against a fake app (`Site`) |

`test_spec.py` and `test_compose.py` share `spec_of` from `conftest.py`:
manifest TOML in, `AppSpec` out, through the real parse-and-validate path.
Reach for it before writing another CLI test — most questions about what a
manifest *means* are answerable in a hundredth of the time.

## Live tests

These are not automated, and deliberately so — each one's difficulty *is* the
thing being tested, and a fake would only assert that the fake works. Run them
by hand against a real kelso root before a release or after touching the
relevant area.

**Backup and restore of real volume data.** Containers write their files as
root, so restic runs in its own container and restore puts volumes back with
`cp -a` in a throwaway one (`lifecycle/rootfs.py`). `test_backup.py` pins down
what kelso asks of restic, but the fake restic copies plain files as an
ordinary user, so the part that actually needs root is untested.
`test_restic.py`'s `docker`-marked round trip runs real restic, without root-
owned files. On macOS it is also the test that Docker Desktop's file sharing
still reads with `restic-seccomp.json` in place: without it, every backed-up
file fails with `input/output error`. Check: a backup of an app with genuinely root-owned files in a
data volume, ownership and modes preserved on the way back, symlinks *inside* a
volume not dereferenced, and a restore that brings the data back intact. Also
that a restore interrupted part-way leaves `var/temp/restore/<app>` for
`kelso cleanup` to name, that `backups/` linked to a share that is not mounted
is refused, and that kelso pulls the pinned restic image on a host that does
not have it yet.

**Refusing to run as root.** `refuse_root` is unit-tested against a faked uid;
that it fires for a genuine `sudo kelso …` is not.

**Real `docker compose up` / `down`.** The fake in `conftest.py` knows four
argument shapes. Untested against it: image pull, `${__KELSO_CONFIG__*}`
interpolation actually reaching the container, restart policies, `depends_on`
ordering, and drift between compose versions.

**`kelso up` at boot.** `test_updown.py` drives the ordering against the fake,
with the settle time at zero. Untested: that after a reboot Docker leaves
`restart = "yes"` (`on-failure:5`) containers down, kelsod starts run_group `always` before
it listens and queues an `up` that starts, by `run_group`, every app not
stopped with `kelso stop`, a real healthcheck's
`(healthy)` is what ends a group's wait, an app with no healthcheck is held for
the 10 seconds before the next group, and stopping kelsod (`sudo systemctl stop
kelsod`) takes run_group `always` down with it. Also untested: what docker
leaves of an app's containers across a reboot, which decides whether `kelso ps`
says `down`, `finished` or `failed` for an app `up_at_boot` did not start.

**A multi-container app.** `net.klso.unifi-network-application.klso` is the natural
smoke test — two units, a generated secret shared between them, and a real
health dependency.

**Nginx Proxy Manager gateway provider.** `test_cli.py` stubs the provider and
only pins down *when* kelso calls it. Against a real NPM: token fetch, cache
and expiry, the wildcard certificate lookup, refusing a route another app
already owns, that `kelso stop` leaves the route up, and teardown on reload
and `kelso unload`.

**`logs -f`.** Streaming and TTY behavior, and that Ctrl-C exits 130 without a
traceback.

**`kelso system init` on a fresh host.** Ownership and permissions of the volume
roots as a non-root user, and on a filesystem that is not the developer's.

**`kelso repo add` against real GitHub, with real git.** The suite never runs
git, so untested: that `fetch --depth 1 --filter=blob:none` with
`sparse-checkout` brings only the folder, `ls-remote` peeling an annotated
tag, a second mirror replacing the first, the executable bit, and
`kelso system init` and `system update --post` committing the local and
staples repos.

**Apps behind kproxy.** `test_restricted.py` and `test_net.py` check the compose
file, rules and admin calls kelso makes, not what docker or kproxy do with them. On a Linux host with docker 27 or
newer, and once on Docker Desktop: kproxy's own `kproxy/itest/run.sh`, then
`kelso config demo-network lan_address=<host:port>`, `kelso start demo-network` and
`kelso cmd demo-network probe`, which exits non-zero on any unexpected result.
Also check that the app can't reach the host itself (its sshd, `docker0`, and on
Docker Desktop `host.docker.internal`), that a `web` host resolving to a private
address is refused, and that the route answers from outside. For `kelso net`:
put an app in `ask`, see a held domain in `kelso net` and `kelso ps`, allow
it, and see the app reach it without a restart.


**App icons from kelsod.** `test_icon.py` fakes what an app answers. On a host:
kelso-ui in `restrict` starts with only `pythonhosted.org` and shows apps'
icons, kelso-gw's Routes page shows them through the app socket, an app
answering on a self-signed port gives its icon, an app first asked about
while stopped gets its icon once started, and a reload drops
`var/run/<app>/icon.*`.
