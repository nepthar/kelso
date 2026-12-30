"""Queued administrative calls. Only the admin API and kelsod submit these."""

from __future__ import annotations

import logging
import math
import shlex
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING

from kelso.cron import tick
from kelso.lib import backup as backups
from kelso.lib import repo
from kelso.lib.activity import BY_CRON
from kelso.lib.apps import AppID
from kelso.lib.bundle import is_pathlike
from kelso.lib.cleanup import TEMP_AND_LOGS, UNUSED, cleanup_plan
from kelso.lib.kelso import KelsoCtx
from kelso.lib.options import APPS
from kelso.lib.receipt import published_urls
from kelso.lib.util import fmt_size
from kelso.operations import maintenance, run, updown
from kelso.operations import repo as repos
from kelso.operations.backup import report_backup, run_backups
from kelso.operations.cleanup import cleanup
from kelso.operations.load import LoadResult, load_source, load_target
from kelso.operations.restore import restore, restore_plan
from kelso.operations.rm import PURGE, RESET, RM, UNLOAD, RemovalMode, removal_plan, rm
from kelso.operations.update import update

if TYPE_CHECKING:
  from kelso.daemon.jobs import Job

logger = logging.getLogger("kelso.jobs")
_TIERS: dict[str, RemovalMode] = {"": RM, "reset": RESET, "purge": PURGE}


@dataclass(frozen=True)
class Verb:
  run: Callable[[KelsoCtx, Job], None]
  required: tuple[str, ...]
  optional: tuple[str, ...]
  description: str
  own_thread: bool


VERBS: dict[str, Verb] = {}


def job(
  name: str,
  *,
  required: tuple[str, ...] = (),
  optional: tuple[str, ...] = (),
  description: str = "",
  own_thread: bool = False,
):
  def register(func):
    if name in VERBS:
      raise ValueError(f"Duplicate job {name!r}")
    VERBS[name] = Verb(func, required, optional, description, own_thread)
    return func

  return register


def validate(verb: str, args: dict[str, str]) -> Verb:
  spec = VERBS.get(verb)
  if spec is None:
    known = ", ".join(sorted(VERBS))
    raise ValueError(f"Unknown verb {verb!r}; known verbs are: {known}")
  accepted = spec.required + spec.optional
  for key in args:
    if key not in accepted:
      raise ValueError(
        f"Verb {verb!r} takes no argument {key!r}. Accepted arguments: "
        + (", ".join(accepted) or "none")
      )
  for key in spec.required:
    if not args.get(key):
      raise ValueError(f"Verb {verb!r} requires argument {key!r}")

  # A caller choosing a bundle path could define arbitrary bind mounts as root.
  if (app := args.get("app")) and is_pathlike(app):
    raise ValueError(f'No app matching "{app}" found: verbs name apps, not paths')
  if verb == "cmd":
    _command_args(args.get("args", ""))
  if verb == "repo-add":
    url = args["url"].strip()
    if not url.startswith(repo.GITHUB_SCHEME):
      raise ValueError(
        f"repo-add takes a {repo.GITHUB_SCHEME} url, not {url!r}.\n  {repo.USAGE}\n"
        "A directory on this machine is added with `kelso repo add` instead."
      )
    repo.parse_github_url(url)
  if verb == "rm" and (tier := args.get("tier", "")) not in _TIERS:
    raise ValueError(f"tier {tier!r} is not one of: reset, purge")
  if verb == "up" and (which := args.get("which")):
    updown.check_which(which)
  if verb == "up" and (raw := args.get("timeout")):
    try:
      seconds = float(raw)
    except ValueError:
      raise ValueError(f"timeout {raw!r} is not a number of seconds") from None
    if not math.isfinite(seconds) or seconds < 0:
      raise ValueError("timeout must be a finite, nonnegative number of seconds")
  return spec


def _command_args(raw: str) -> list[str]:
  try:
    return shlex.split(raw)
  except ValueError as e:
    raise ValueError(f"Could not parse arguments: {e}") from e


def _report(ctx: KelsoCtx, message: str, result: LoadResult) -> None:
  urls = published_urls(result.spec, result.run_data, ctx)
  logger.info("\n".join([message, *(f"  {url}" for url in urls)]))


@job("start", required=("app",), optional=("force",))
def start(ctx: KelsoCtx, job: Job) -> None:
  target = load_target(ctx, job.args["app"], force=job.flag("force"))
  app = target.app_id
  with job.action(ctx, app):
    _report(ctx, f"Started {app}", run.start(app, ctx, target.bundle))


@job("stop", required=("app",))
def stop(ctx: KelsoCtx, job: Job) -> None:
  app = ctx.resolve_app_id(job.args["app"], prefer_loaded=True)
  with job.action(ctx, app):
    run.stop(app, ctx, keep_stopped=True)
    logger.info("Stopped %s", app)


@job("restart", required=("app",))
def restart(ctx: KelsoCtx, job: Job) -> None:
  app = ctx.resolve_app_id(job.args["app"], prefer_loaded=True)
  with job.action(ctx, app):
    _report(ctx, f"Restarted {app}", run.restart(app, ctx))


@job("load", required=("app",), optional=("force",))
def load(ctx: KelsoCtx, job: Job) -> None:
  target = load_target(ctx, job.args["app"], force=job.flag("force"))
  app = target.app_id
  with job.action(ctx, app):
    bundle = target.require_bundle()
    result = run.reload_app(app, bundle, ctx)
    logger.info(
      "Loaded %s at %s\n  from %s",
      app,
      ctx.run_path(app),
      load_source(target, bundle, ctx),
    )
    if result.was_running:
      logger.info("Restarted %s", app)


@job("update", required=("app",))
def update_app(ctx: KelsoCtx, job: Job) -> None:
  app = ctx.resolve_app_id(job.args["app"], prefer_loaded=True)
  with job.action(ctx, app):
    logger.info(update(app, ctx).summary(app))


@job("unload", required=("app",))
@job("rm", required=("app",), optional=("tier",))
def remove(ctx: KelsoCtx, job: Job) -> None:
  app = ctx.resolve_app_id(job.args["app"])
  mode = UNLOAD if job.verb == "unload" else _TIERS[job.args.get("tier", "")]
  with job.action(ctx, app):
    rm(removal_plan(app, ctx, mode=mode), ctx)
    logger.info("%s: %s", mode, app)


@job("up", optional=("which", "timeout"))
def up(ctx: KelsoCtx, job: Job) -> None:
  wait = float(job.args.get("timeout") or updown.DEFAULT_WAIT)
  with job.action(ctx):
    if problems := updown.up(ctx, job.args.get("which") or APPS, wait=wait):
      raise RuntimeError("; ".join(problems))


@job("cmd", required=("app", "command"), optional=("args",))
def command(ctx: KelsoCtx, job: Job) -> None:
  app = ctx.resolve_app_id(job.args["app"])
  name = job.args["command"]
  extra = _command_args(job.args.get("args", ""))
  with job.action(ctx, app):
    code = run.run_command(app, name, extra, ctx)
    if code:
      raise ValueError(f"Command {name!r} for {app} exited with status {code}")
    logger.info("Ran command %r for %s", name, app)


@job("backup", optional=("app",))
def backup(ctx: KelsoCtx, job: Job) -> None:
  app = ctx.resolve_app_id(raw) if (raw := job.args.get("app")) else None
  with job.action(ctx, app):
    report_backup(run_backups(ctx, reason=backups.MANUAL, apps=[app] if app else None))


def _known_app_id(raw: str, ctx: KelsoCtx) -> AppID | None:
  try:
    return ctx.resolve_app_id(raw, prefer_loaded=True)
  except ValueError:
    try:
      return AppID(raw)
    except ValueError:
      return None


@job("restore", required=("app", "backup"), optional=("no_backup",))
def restore_app(ctx: KelsoCtx, job: Job) -> None:
  with job.action(ctx, _known_app_id(job.args["app"], ctx)):
    restic = backups.repository(ctx)
    app, available = backups.resolve_app_backups(job.args["app"], ctx, restic)
    plan = restore_plan(app, job.args["backup"], ctx, restic, available=available)
    result = restore(plan, ctx, restic, backup_first=not job.flag("no_backup"))
    logger.info("%s", result.summary())


@job("delete-backup", required=("app", "backup"))
def delete_backup(ctx: KelsoCtx, job: Job) -> None:
  with job.action(ctx, _known_app_id(job.args["app"], ctx)):
    restic = backups.repository(ctx)
    app, available = backups.resolve_app_backups(job.args["app"], ctx, restic)
    backup_id = job.args["backup"]
    backups.delete(restic, backups.find_backup_in(app, backup_id, available))
    logger.info("Deleted backup %s of %s", backup_id, app)


@job("repo-add", required=("url",), optional=("name",))
def repo_add(ctx: KelsoCtx, job: Job) -> None:
  name = job.args.get("name", "").strip()
  with job.action(ctx):
    result = repos.add(ctx, job.args["url"].strip(), name=name)
    logger.info(result.summary())
    if result.mirrored:
      for app in result.mirrored.bundles:
        logger.info("  %s", app)


@job("repo-update", optional=("name",))
def repo_update(ctx: KelsoCtx, job: Job) -> None:
  name = job.args.get("name", "").strip()
  with job.action(ctx):
    results = repos.update(ctx, name)
    logger.info(repos.update_summary(results))


@job("repo-remove", required=("name",))
def repo_remove(ctx: KelsoCtx, job: Job) -> None:
  name = job.args["name"].strip()
  with job.action(ctx):
    logger.info(repos.remove(ctx, name))


@job("cleanup", optional=("temp",))
def clean(ctx: KelsoCtx, job: Job) -> None:
  with job.action(ctx):
    what = TEMP_AND_LOGS if job.flag("temp") else UNUSED
    with ctx.kelso_lock("cleanup"):
      plan = cleanup_plan(ctx, what)
    for item in plan.skipped:
      logger.info("Leaving the temp and logs of %s: it is running", item.app)
    if not plan.items:
      logger.info("Nothing to clean up.")
      return
    cleanup(plan, ctx)
    logger.info("Freed up to %s.", fmt_size(plan.size))


@job("cron-tick", description="Run the apps' cron jobs that are due", own_thread=True)
def cron_tick(ctx: KelsoCtx, job: Job) -> None:
  tick(
    ctx,
    by=f"cron tick ({job.started_by})",
    started_by=BY_CRON if job.scheduled else job.started_by,
  )


@job("volume-metrics", description="Record volume and kelso directory sizes")
def volume_metrics(ctx: KelsoCtx, job: Job) -> None:
  with job.action(ctx, quiet_on_schedule=True):
    maintenance.volume_metrics(ctx)


@job("host-metrics", description="Record host and running-app resource gauges")
def host_metrics(ctx: KelsoCtx, job: Job) -> None:
  with job.action(ctx, quiet_on_schedule=True):
    maintenance.host_metrics(ctx)


@job(
  "image-check",
  description="Check the loaded apps' images for newer builds",
  own_thread=True,
)
def image_check(ctx: KelsoCtx, job: Job) -> None:
  with job.action(ctx, quiet_on_schedule=True):
    maintenance.image_check(ctx)


@job(
  "metrics-rollup",
  description="Roll old metrics up to hourly and daily, and drop what is past keeping",
)
def rollup(ctx: KelsoCtx, job: Job) -> None:
  with job.action(ctx):
    maintenance.rollup(ctx)


@job(
  "scheduled-backup",
  description="Back up every app and kelso itself, on the [backup] schedule",
)
def scheduled_backup(ctx: KelsoCtx, job: Job) -> None:
  with job.action(ctx):
    maintenance.scheduled_backup(ctx)
