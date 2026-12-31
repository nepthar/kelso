import functools
import importlib
import io
import itertools
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest
from filelock import FileLock

import kelso.lib.docker
import kelso.lib.doctor
import kelso.lib.git
import kelso.lib.restic
import kelso.lib.rootfs
import kelso.operations.updown
from kelso.lib import activity
from kelso.lib.apps import AppID
from kelso.lib.bundle import scan_bundles
from kelso.lib.config import VAR_DIRS, load_config_file
from kelso.lib.kelso import KelsoCtx
from kelso.lib.logtab import LogTab
from kelso.lib.spec import AppSpec
from kelso.lib.store import KELSO_ID_KEY

from .fakedocker import FakeDocker, FakeSubprocess, GuardDocker

# `kelso.cli.main` the attribute is the function; this is the module.
cli_main = importlib.import_module("kelso.cli.main")


@pytest.fixture
def state_lock(tmp_path):
  with FileLock(tmp_path / "state.lock") as lock:
    yield lock


# No waiting: a lock that is held is refused on the first try.
LOCK_TIMEOUT = 0


TEST_SEED = bytes(range(16))


def write_test_seed(path: Path) -> None:
  from kelso.lib.recovery import write_seed

  write_seed(path, TEST_SEED)


def spec_of(tmp_path: Path, manifest: str, app_id: str = "demo") -> AppSpec:
  bundle = tmp_path / f"{app_id}.klso"
  bundle.mkdir()
  (bundle / "manifest.toml").write_text(manifest)
  return AppSpec.from_file(bundle / "manifest.toml", AppID(app_id))


# `pytester` runs a throwaway pytest inside a test, which is how
# tests/test_docker.py proves the docker guard actually fails a stray call.
pytest_plugins = ["pytester"]

FIXTURES = Path(__file__).parent / "fixtures" / "apps"

CONFIG = """\
port_base = 41000
route_address = "127.0.0.1"
default_gateway_provider = "web"

[gateway_provider.web]
kind = "noop"
domain = "kelso.localhost"

[host_volume.media]
path = "external-data"

[host_volume.other]
path = "other-data"
"""

# `bin/docker` for tests that start kelso as a real child process, where the
# in-process fake cannot reach. Same behaviour: it is tests/fakedocker.py.
FAKE_DOCKER = f"""#!{sys.executable}
import sys
sys.path.insert(0, {str(Path(__file__).parent)!r})
from fakedocker import main
main()
"""


@dataclass(frozen=True)
class Result:
  returncode: int
  stdout: str
  stderr: str


class _Terminal(io.StringIO):
  def isatty(self) -> bool:
    return True


@dataclass(frozen=True)
class KelsoEnv:
  root: Path
  config: Path
  docker_state: Path
  docker_log: Path

  @property
  def local_repo(self) -> Path:
    return self.root / "repos" / "local"

  @property
  def run_root(self) -> Path:
    return self.root / "var" / "run"

  @property
  def conf_root(self) -> Path:
    return self.root / "conf"

  @property
  def master_keyfile(self) -> Path:
    return self.conf_root / "master.key"

  def set_route_address(self, value: str | None, link_address: str = "") -> None:
    line = f'route_address = "{value}"\n' if value is not None else ""
    if link_address:
      line += f'link_address = "{link_address}"\n'
    text = re.sub(r'^route_address = ".*"\n', line, self.config.read_text(), flags=re.M)
    self.config.write_text(text)

  def app_logtab(self, app_id: str) -> Path:
    return self.conf_root / "apps" / f"{app_id}.logtab"

  @property
  def volumes_root(self) -> Path:
    return self.root / "volumes"

  @property
  def db_path(self) -> Path:
    return self.conf_root / "kelsodb.logtab"

  @property
  def kelso_lockfile_path(self) -> Path:
    return self.root / "var" / "lock" / "kelso.lock"

  def app_lockfile_path(self, app_id: str) -> Path:
    return self.root / "var" / "lock" / f"{app_id}.lock"

  def write_bundle(self, app_id: str, manifest: str) -> Path:
    bundle = self.local_repo / f"{app_id}.klso"
    bundle.mkdir(exist_ok=True)
    (bundle / "manifest.toml").write_text(manifest)
    return bundle

  def ctx(self) -> KelsoCtx:
    return KelsoCtx(load_config_file(self.config))

  def docker_calls(self) -> list[list[str]]:
    lines = self.docker_log.read_text().splitlines()
    return [json.loads(line)["args"] for line in lines]

  # The apps `docker compose <verb>` ran for, in order.
  def composed(self, verb: str) -> list[str]:
    calls = map(json.loads, self.docker_log.read_text().splitlines())
    return [Path(c["cwd"]).name for c in calls if c["args"][:2] == ["compose", verb]]

  def read_db(self) -> dict[str, Any]:
    db: dict[str, Any] = {}
    for key, entry in LogTab(self.db_path).load().items():
      value = json.loads(entry.value)
      parts = key.split("/")
      if parts[0] == "apps":
        app_id, section, rest = parts[1], parts[2], "/".join(parts[3:])
        app = db.setdefault("apps", {}).setdefault(app_id, {})
        # metadata is flattened onto the app; other sections (config, binds)
        # keep their sub-mapping.
        if section == "metadata":
          app[rest] = value
        else:
          app.setdefault(section, {})[rest] = value
      else:
        section, rest = parts[1], "/".join(parts[2:])
        db.setdefault(parts[0], {}).setdefault(section, {})[rest] = value
    return db

  def seed_db(self, entries: dict[str, Any]) -> None:
    store = LogTab(self.db_path)
    for key, value in entries.items():
      store.write(key, json.dumps(value))

  def run(self, *args: str, input: str | None = None, tty: bool = False) -> Result:
    out, err = io.StringIO(), io.StringIO()
    stdin = (_Terminal if tty else io.StringIO)(input or "")
    original_stdin = sys.stdin
    sys.stdin = stdin
    try:
      with redirect_stdout(out), redirect_stderr(err):
        code = cli_main.run(list(args))
    finally:
      sys.stdin = original_stdin
    return Result(code, out.getvalue(), err.getvalue())

  def run_at(self, root: Path, *args: str, **kwargs) -> Result:
    with pytest.MonkeyPatch.context() as patch:
      patch.setenv("KELSO_ROOT", str(root))
      return self.run(*args, **kwargs)

  def start(self, app: str, *config: str) -> Result:
    if config:
      configured = self.run("config", app, *config)
      assert configured.returncode == 0, configured.stderr
    return self.run("start", app)

  def run_subprocess(
    self,
    *args: str,
    input: str | None = None,
    timeout: float | None = None,
  ) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
      [sys.executable, "-m", "kelso.cli", *args],
      cwd=self.root,
      env={**os.environ},
      capture_output=True,
      text=True,
      input=input,
      timeout=timeout,
    )

  def set_containers(self, containers: list[dict[str, str]]) -> None:
    self.docker_state.write_text(json.dumps(containers))

  def set_images(self, images: list[dict[str, str]]) -> None:
    self.docker_state.with_name("docker-images").write_text(json.dumps(images))

  def set_registry(self, registry: dict[str, Any]) -> None:
    self.docker_state.with_name("fake-registry.json").write_text(json.dumps(registry))


# The executable twin of `GuardDocker`, first on PATH, for anything that runs
# `docker` without going through the modules `use_fake_docker` patches.
DOCKER_GUARD = """#!/usr/bin/env python3
import os
import sys

invocation = "docker " + " ".join(sys.argv[1:])
log = os.environ.get("DOCKER_GUARD_LOG")
if log:
    with open(log, "a") as f:
        f.write(invocation + "\\n")

sys.exit(
    "tests must not shell out to the real docker daemon, but one invoked: "
    + invocation
)
"""


def use_fake_docker(monkeypatch: pytest.MonkeyPatch, docker) -> None:
  fake = FakeSubprocess(docker)
  monkeypatch.setattr(kelso.lib.docker, "subprocess", fake)
  monkeypatch.setattr(kelso.lib.rootfs, "subprocess", fake)
  monkeypatch.setattr(kelso.lib.restic, "subprocess", fake)


@pytest.fixture(autouse=True)
def _docker_not_in_a_vm(monkeypatch):
  # Whatever this machine is: a test that wants the VM workarounds asks.
  monkeypatch.setattr("kelso.lib.config.docker_in_vm", lambda: False)


_numbers = itertools.count()


@pytest.fixture(scope="session")
def session_dir(tmp_path_factory: pytest.TempPathFactory) -> Path:
  # `mktemp` lists every folder made so far to number the next one, which an
  # autouse fixture would pay on every test. A folder under here is free.
  return tmp_path_factory.mktemp("session")


@pytest.fixture(scope="session")
def docker_guard_dir(session_dir: Path) -> Path:
  guard_dir = session_dir / "docker-guard"
  guard_dir.mkdir()
  guard = guard_dir / "docker"
  guard.write_text(DOCKER_GUARD)
  guard.chmod(0o755)
  return guard_dir


@pytest.fixture(scope="session", autouse=True)
def one_parser():
  # Every command would otherwise build the whole argparse tree again.
  with pytest.MonkeyPatch.context() as patch:
    patch.setattr(cli_main, "build_parser", functools.cache(cli_main.build_parser))
    yield


@pytest.fixture(autouse=True)
def cpu_is_not_sampled(monkeypatch: pytest.MonkeyPatch) -> None:
  # psutil sleeps for the length of the sample.
  monkeypatch.setattr("psutil.cpu_percent", lambda interval=None: 0.0)


@pytest.fixture(autouse=True)
def block_real_docker(
  request: pytest.FixtureRequest,
  docker_guard_dir: Path,
  session_dir: Path,
  monkeypatch: pytest.MonkeyPatch,
):
  if "docker" in request.keywords:
    yield None
    return

  guard_dir = docker_guard_dir
  log = session_dir / f"docker-invocations-{next(_numbers)}.log"

  monkeypatch.setenv("DOCKER_GUARD_LOG", str(log))
  monkeypatch.setenv("PATH", f"{guard_dir}{os.pathsep}{os.environ['PATH']}")
  use_fake_docker(monkeypatch, GuardDocker(log))

  yield log

  if log.exists():
    pytest.fail(
      "this test reached for the real docker binary:\n  "
      + "  ".join(log.read_text().splitlines(keepends=True))
      + "\nUse the kelso_env fixture, whose fake docker is safe to call."
    )


# `replies` maps how a command starts to what it prints; an exception there
# makes it fail, and a function is called with the folder it ran in. The
# longest match answers.
class GitStub:
  def __init__(self) -> None:
    self.calls: list[str] = []
    self.replies: dict[str, Any] = {
      "--version": "git version 2.45.0",
      "rev-parse --show-toplevel": RuntimeError("not a git repository"),
      # Kelso tells a checkout from a plain folder by its `.git`.
      "init": lambda cwd: (cwd / ".git").mkdir(exist_ok=True),
    }

  def run(self, argv: list[str], cwd: Path | None = None, **_):
    if argv[0] != "git":
      raise FileNotFoundError(argv[0])
    args = argv[1:]
    while args[:1] == ["-c"]:
      args = args[2:]
    command = " ".join(args)
    self.calls.append(command)
    matches = [start for start in self.replies if command.startswith(start)]
    reply = self.replies[max(matches, key=len)] if matches else ""
    if callable(reply):
      reply = reply(Path(cwd) if cwd else Path.cwd())
    if isinstance(reply, Exception):
      return subprocess.CompletedProcess(argv, 1, "", str(reply))
    return subprocess.CompletedProcess(argv, 0, reply or "", "")


@pytest.fixture(autouse=True)
def git_stub(monkeypatch: pytest.MonkeyPatch) -> GitStub:
  stub = GitStub()
  monkeypatch.setattr(kelso.lib.git, "subprocess", stub)
  return stub


@pytest.fixture(autouse=True)
def getpass_reads_stdin(monkeypatch: pytest.MonkeyPatch) -> None:
  # getpass opens /dev/tty, not sys.stdin, so a faked terminal would prompt the
  # real one.
  read = lambda prompt="": input(prompt)  # noqa: E731
  monkeypatch.setattr("kelso.cli.configform.getpass", read)
  monkeypatch.setattr("kelso.cli.kv.getpass", read)


@pytest.fixture(autouse=True)
def addresses_are_on_host(monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.setattr("kelso.lib.run_layout.address_on_host", lambda address: True)


@pytest.fixture(autouse=True)
def block_real_systemd(session_dir: Path, monkeypatch):
  monkeypatch.setattr("kelso.lib.service.has_systemd", lambda: False)
  xdg = session_dir / f"xdg-config-{next(_numbers)}"
  xdg.mkdir()
  monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg))


@pytest.fixture
def expect_docker_calls(block_real_docker: Path):
  yield block_real_docker
  block_real_docker.unlink(missing_ok=True)


@pytest.fixture
def kelso_env(
  tmp_path: Path,
  monkeypatch: pytest.MonkeyPatch,
  block_real_docker: Path | None,
) -> KelsoEnv:
  root = tmp_path / "kelso"
  apps = root / "repos" / "local"
  apps.mkdir(parents=True)
  (root / "conf" / "apps").mkdir(parents=True)
  (root / "volumes").mkdir()
  for name in VAR_DIRS:
    (root / "var" / name).mkdir(parents=True)

  for _, rel_path in scan_bundles(FIXTURES):
    source = FIXTURES / rel_path
    if source.is_dir():
      shutil.copytree(source, apps / source.name)
    else:
      shutil.copy2(source, apps / source.name)

  write_test_seed(root / "conf" / "master.key")
  config = root / "config.toml"
  config.write_text(CONFIG)

  bin_dir = root / "bin"
  bin_dir.mkdir()
  docker = bin_dir / "docker"
  docker.write_text(FAKE_DOCKER)
  docker.chmod(0o755)

  env = KelsoEnv(
    root=root,
    config=config,
    docker_state=root / "docker-state",
    docker_log=root / "docker.log",
  )
  env.seed_db({KELSO_ID_KEY: secrets.token_hex(8)})

  # Both replace the `block_real_docker` guard: in-process for kelso run in
  # this process, and first on PATH for kelso run as a child.
  use_fake_docker(monkeypatch, FakeDocker(env.docker_state, env.docker_log))
  monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
  monkeypatch.setenv("FAKE_DOCKER_STATE", str(env.docker_state))
  monkeypatch.setenv("FAKE_DOCKER_LOG", str(env.docker_log))
  # Commands run in-process, so the kelso root and the working directory kelso
  # resolves relative paths against have to be real process state.
  monkeypatch.setenv("KELSO_ROOT", str(root))
  monkeypatch.setenv("KELSO_LOCK_TIMEOUT", str(LOCK_TIMEOUT))
  monkeypatch.chdir(root)
  # No kelsod runs under test; its own tests call `kelsod_problems` directly.
  monkeypatch.setattr(kelso.lib.doctor, "kelsod_problems", lambda ctx: [])
  monkeypatch.setattr(kelso.operations.updown, "SETTLE", 0)
  return env


class TickingClock:
  def __init__(self) -> None:
    from datetime import UTC, datetime

    self.at = datetime.now(UTC).replace(microsecond=0)

  def __call__(self):
    from datetime import timedelta

    self.at += timedelta(minutes=10)
    return self.at

  def stamp(self) -> str:
    return self().isoformat().replace("+00:00", "Z")


@pytest.fixture(autouse=True)
def backup_clock(monkeypatch: pytest.MonkeyPatch) -> TickingClock:
  import kelso.lib.backup

  from . import fakerestic

  clock = TickingClock()
  monkeypatch.setattr(kelso.lib.backup, "now", clock)
  monkeypatch.setattr(fakerestic, "now", clock)
  return clock


class NoopCryptoEngine:
  def encrypt(self, plaintext: str) -> str:
    return plaintext

  def decrypt(self, ciphertext: str) -> str:
    return ciphertext


def record_run(
  ctx,
  verb: str,
  args: dict[str, str],
  *,
  app_id,
  status: str,
  started: datetime,
  finished: datetime,
  output: str,
  started_by: str,
) -> str:
  relpath = activity.begin_run(ctx, verb, args, app_id=app_id, started=started)
  if output:
    text = output if output.endswith("\n") else output + "\n"
    with open(ctx.config.activity_root / relpath, "a", encoding="utf-8") as f:
      f.write(text)
  activity.finish_run(
    ctx,
    relpath,
    verb,
    app_id=app_id,
    status=status,
    started=started,
    finished=finished,
    args=args,
    started_by=started_by,
  )
  return relpath
