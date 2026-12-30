import re
import shutil
import socket
import time
from dataclasses import dataclass
from pathlib import Path

from kelso.lib import git as git_lib
from kelso.lib.backup import (
  BackupHealth,
  backup_health,
  shares_kelso_disk,
  stamp,
)
from kelso.lib.docker import (
  DOCKER,
  MIN_DOCKER,
  DockerError,
  docker_info,
  docker_output,
)
from kelso.lib.git import git
from kelso.lib.kelso import KelsoCtx
from kelso.lib.observations import DEGRADED, DOWN, AppObservation
from kelso.lib.recovery import read_keyfile
from kelso.lib.run_layout import moved_route_binds
from kelso.lib.store import ROUTES_UNPUBLISHED


@dataclass(frozen=True)
class Finding:
  subject: str
  message: str


@dataclass(frozen=True)
class DoctorPrognosis:
  problems: tuple[Finding, ...]
  warnings: tuple[Finding, ...]

  @property
  def healthy(self) -> bool:
    return not self.problems


def diagnose(ctx: KelsoCtx) -> DoctorPrognosis:
  tools, info = check_tools()
  apps = ctx.observations() if info else ()
  host = diagnose_host(ctx, apps, backup_health(ctx))
  return DoctorPrognosis(
    (*tools, *host.problems), (*host.warnings, *_docker_warnings(info))
  )


def diagnose_host(
  ctx: KelsoCtx, apps: tuple[AppObservation, ...], health: BackupHealth
) -> DoctorPrognosis:
  problems = [
    *kelsod_problems(ctx),
    *_volume_problems(ctx),
    *_catalog_problems(ctx),
    *_key_problems(ctx),
    *_secret_problems(ctx),
    *_backup_problems(health),
  ]
  warnings = [
    *_repo_warnings(ctx),
    *_backup_warnings(ctx, health),
  ]
  for observation in apps:
    subject = observation.app_id
    problems += [Finding(subject, m) for m in _app_problems(observation, ctx)]
    warnings += [Finding(subject, m) for m in _app_warnings(observation, ctx)]
  return DoctorPrognosis(tuple(problems), tuple(warnings))


def _key_problems(ctx: KelsoCtx) -> list[Finding]:
  if read_keyfile(ctx.config.master_keyfile).seed is None:
    return [
      Finding(
        "the recovery phrase",
        f"there is none in {ctx.config.master_keyfile}, so kelso cannot encrypt "
        "or read secrets. Make one with `kelso secret rekey`.",
      )
    ]
  return []


def _secret_problems(ctx: KelsoCtx) -> list[Finding]:
  stored = set(ctx.kelso_db.list_secrets())
  return [
    Finding(
      ref.split(".args.")[0],
      f"{ref} names host secret {name!r}, which is not set. "
      f"Set it with `kelso secret set {name}`.",
    )
    for name, refs in ctx.config.secret_references().items()
    if name not in stored
    for ref in refs
  ]


# `git sparse-checkout set`, which mirroring needs, arrived in 2.25.
MIN_GIT = (2, 25)


def check_tools() -> tuple[list[Finding], dict]:
  findings = []
  if shutil.which("uv") is None:
    findings.append(
      Finding("uv", "Install uv and put it on PATH so kelso can update itself.")
    )
  try:
    version = git("--version")
  except RuntimeError as e:
    findings.append(Finding("git", f"{e}. Kelso mirrors repos with it."))
  else:
    found = re.search(r"(\d+)\.(\d+)", version)
    if not found:
      findings.append(
        Finding("git", f"Cannot determine the git version from {version!r}")
      )
    elif (int(found[1]), int(found[2])) < MIN_GIT:
      findings.append(
        Finding(
          "git",
          f"{version} is too old: kelso mirrors repos with `git sparse-checkout`, "
          f"which needs git {MIN_GIT[0]}.{MIN_GIT[1]} or newer. Upgrade git.",
        )
      )

  try:
    info = docker_info()
  except DockerError as e:
    findings.append(Finding("the docker daemon", _docker_unreachable(e.stderr)))
    info = {}
  except OSError:
    return [*findings, Finding("the docker daemon", "docker is not installed.")], {}
  else:
    findings.extend(_engine_problems(info))

  for plugin in ("compose", "buildx"):
    try:
      docker_output([plugin, "version"])
    except DockerError:
      findings.append(
        Finding(
          f"docker {plugin}",
          f"`{DOCKER} {plugin} version` failed. Install the docker {plugin} plugin.",
        )
      )
  return findings, info


def _engine_problems(info: dict) -> list[Finding]:
  findings = []
  version = info.get("ServerVersion") or ""
  major = version.partition(".")[0]
  if not major.isdecimal():
    findings.append(
      Finding(
        "the docker daemon",
        f"cannot determine the Docker server version from {version!r}",
      )
    )
  elif int(major) < MIN_DOCKER:
    findings.append(
      Finding(
        "the docker daemon",
        f"docker {major} is older than {MIN_DOCKER}. Upgrade Docker Engine.",
      )
    )
  if any("name=rootless" in option for option in info.get("SecurityOptions") or []):
    findings.append(
      Finding(
        "the docker daemon",
        "docker is running rootless, which kelso does not support yet: "
        "backups and restores read volume files as root and would "
        "silently miss them. Use rootful docker, with this user in the "
        "docker group.",
      )
    )
  return findings


def _docker_unreachable(stderr: str) -> str:
  if "permission denied" in stderr.lower():
    return (
      "this user cannot reach the docker daemon. If you just added it to the "
      "docker group (`sudo usermod -aG docker $USER`), only processes started "
      "since have it: log out and back in. kelsod reads its groups when it "
      "starts: `sudo systemctl restart kelsod`."
    )
  detail = stderr.strip().splitlines()[-1] if stderr.strip() else "no output"
  return f"`{DOCKER} info` failed ({detail}). Is docker installed and running?"


# kelsod records host metrics when it starts and every 5 minutes after.
STALE_METRICS_SECONDS = 15 * 60


def kelsod_problems(ctx: KelsoCtx) -> list[Finding]:
  path = ctx.config.admin_socket_path
  if not _listening(path):
    return [
      Finding(
        "kelsod",
        f"nothing is listening on {path}, so apps do not start at boot, cron "
        "jobs do not run, and volume sizes go blank. Start it with "
        "`sudo systemctl start kelsod`; `journalctl -u kelsod` says "
        "why it stopped.",
      )
    ]
  readings = ctx.metrics_db.latest("gauge/host_cpu_used_ratio").values()
  newest = max((entry.unix_seconds for entry in readings), default=0)
  if time.time() - newest > STALE_METRICS_SECONDS:
    return [
      Finding(
        "kelsod",
        f"it is listening but has recorded no host metrics for over "
        f"{STALE_METRICS_SECONDS // 60} minutes, so its scheduler is stuck and "
        "cron jobs are not running either. Restart it with "
        "`sudo systemctl restart kelsod`.",
      )
    ]
  return []


def _listening(path: Path) -> bool:
  probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
  try:
    probe.settimeout(1.0)
    probe.connect(str(path))
  except OSError:
    return False
  finally:
    probe.close()
  return True


def _backup_problems(health: BackupHealth) -> list[Finding]:
  findings = [Finding("backups", health.problem)] if health.problem else []
  failures = health.scheduled_failures
  if failures:
    assert health.last_scheduled is not None
    ok = health.last_scheduled_ok
    since = (
      f"The last one that succeeded ran at {ok['time']}."
      if ok
      else "None has succeeded yet."
    )
    findings.append(
      Finding(
        "backups",
        f"the scheduled backup at {health.last_scheduled['time']} failed: "
        + "; ".join(failure.rstrip(".") for failure in failures)
        + f". {since} {_next_scheduled(health)}; `kelso backup run` backs up now.",
      )
    )
  return findings


def _next_scheduled(health: BackupHealth) -> str:
  assert health.next_at is not None
  at = stamp(health.next_at)
  return f"Another was due at {at}" if health.overdue else f"The next runs at {at}"


def _docker_warnings(info: dict) -> list[Finding]:
  findings = []
  if info.get("MemoryLimit") is False:
    findings.append(
      Finding(
        "memory limits",
        "this host cannot enforce them, so an app's `mem_limit` does nothing. "
        "The kernel's memory cgroup is off, as it is by default on Raspberry "
        "Pi OS: add `cgroup_enable=memory cgroup_memory=1` to the one line in "
        "/boot/firmware/cmdline.txt and reboot.",
      )
    )
  return findings


def _backup_warnings(ctx: KelsoCtx, health: BackupHealth) -> list[Finding]:
  root = ctx.config.backups_root
  if not root.exists() or health.problem or not shares_kelso_disk(ctx):
    return []
  return [
    Finding(
      "backups",
      f"{root} is on the same disk as kelso, so a disk failure would take the "
      f"backups too. To keep them elsewhere, replace it with a link to another "
      f"disk, as with a volume root.",
    )
  ]


def _volume_problems(ctx: KelsoCtx) -> list[Finding]:
  findings = []
  for kind, root in ctx.config.volume_roots.items():
    target = ctx.config.dangling_volume_root(kind)
    if target is not None:
      findings.append(
        Finding(
          f"volumes {kind}",
          f"{root} links to {target}, which does not exist. "
          f"Apps with {kind} volumes will not load or start until it does.",
        )
      )
  return findings


def _catalog_problems(ctx: KelsoCtx) -> list[Finding]:
  findings = []
  for name, repo in ctx.config.repos.items():
    if not repo.path.is_dir():
      hint = (
        f"Run `kelso repo update {name}` to mirror it."
        if repo.mirrored
        else "Create it, fix its path in config.toml, or drop the entry."
      )
      findings.append(
        Finding(f"repo {name}", f"{repo.path} is not a directory. {hint}")
      )

  for app_id in sorted(ctx.inventory.contested()):
    try:
      ctx.inventory.bundle(app_id)
    except ValueError as e:
      findings.append(Finding("", str(e)))
  return findings


def _repo_warnings(ctx: KelsoCtx) -> list[Finding]:
  findings = []
  for name, repo in ctx.config.repos.items():
    checkout = repo.path.resolve()
    if repo.mirrored or not (checkout / ".git").exists():
      continue
    try:
      changed = git_lib.uncommitted(checkout)
    except RuntimeError:
      continue
    if changed:
      findings.append(
        Finding(
          f"repo {name}",
          f"{changed} uncommitted change(s) in {checkout}; commit them with git.",
        )
      )
  return findings


def _app_problems(observation: AppObservation, ctx: KelsoCtx) -> list[str]:
  notes = []
  try:
    spec = ctx.loaded_spec(observation.app_id)
  except ValueError as e:
    notes.append(str(e))
    spec = None
  if spec is not None:
    if observation.loaded and (
      why := run_problem(
        observation, observation.status(spec.run_units, spec.one_shots)
      )
    ):
      notes.append(why)
    if moved := moved_route_binds(spec, ctx):
      notes.append(moved)
  if observation.bundle_path is None and (
    observation.run_dir_exists or observation.containers
  ):
    origin = ctx.loaded_origin(observation.app_id)
    if origin is None:
      notes.append("app bundle missing (no load source recorded)")
    else:
      notes.append(f"app bundle missing, was: {origin}")
  if not observation.run_dir_exists and observation.containers:
    notes.append("run directory missing")
  elif observation.run_dir_exists and not observation.compose_exists:
    notes.append("compose missing")
  if observation.containers and not observation.compose_exists:
    notes.append("manual container recovery required")
  if any(not container.run_unit for container in observation.containers):
    notes.append("container run-unit label missing")
  return notes


def run_problem(observation: AppObservation, status: str) -> str | None:
  app = observation.app_id
  if observation.failure == "update":
    return (
      f"its last update failed and left it stopped; `kelso backup list {app}` "
      f"names the backup that `kelso restore {app} <backup>` goes back to"
    )
  if observation.failure == "start":
    return f"its last start failed; `kelso start {app}` says why"
  if observation.crashed:
    return f"a unit exited with an error; `kelso logs {app}` says why"
  if status == DEGRADED:
    return f"unhealthy or partly down; `kelso logs {app}` says why"
  if status == DOWN and observation.containers:
    return (
      f"its units exited outside kelso, as at a reboot; `kelso start {app}` starts it"
    )
  return None


def _app_warnings(observation: AppObservation, ctx: KelsoCtx) -> list[str]:
  notes = []
  if not ctx.config.dev_mode and (source := ctx.dev_source(observation.app_id)):
    notes.append(
      f"DEV APP ON A ROOT THAT DOES NOT ALLOW THEM. It runs from {source}, not "
      f"from a copy, so it changes whenever that folder does. Backups skip "
      f"this app. Load a copy with `kelso load {source}`. If this root is "
      f"for writing apps, add `dev_mode = true` to {ctx.config.config_path}. "
      "That pauses scheduled backups for the whole host."
    )
  if observation.running_count and (
    why := ctx.app_store(observation.app_id).get_meta(ROUTES_UNPUBLISHED)
  ):
    notes.append(
      f"running, but its routes are not published: {why.rstrip('.')}. Run `kelso start "
      f"{observation.app_id}` again after fixing the problem."
    )
  if observation.orphaned_routes:
    notes.append("orphaned route allocation; `kelso cleanup` releases it")
  return notes
