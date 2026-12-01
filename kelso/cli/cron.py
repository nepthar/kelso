import argparse
import sys
from datetime import UTC, datetime

from tabulate import tabulate

from kelso.jobs.cron import CronJob
from kelso.jobs.runner import BUILTINS, EVERY, JOBS, set_builtin_enabled
from kelso.lib.activity import BY_CLI
from kelso.lib.kelso import KelsoCtx, lock_holder_hint
from kelso.lib.lifecycle.cron import (
  cron_lock_path,
  cron_runs,
  set_cron_enabled,
  tick,
)

# Each unit takes over once a time is more than two of it.
_UNITS = (
  ("second", 1),
  ("minute", 60),
  ("hour", 60 * 60),
  ("day", 24 * 60 * 60),
  ("month", 30 * 24 * 60 * 60),
  ("year", 365 * 24 * 60 * 60),
)


def register(subparsers) -> None:
  parser = subparsers.add_parser(
    "cron", help="List upcoming cron jobs; tick runs due ones"
  )
  parser.set_defaults(func=run_list)
  sub = parser.add_subparsers(dest="cron_command")
  tick_parser = sub.add_parser("tick", help="Run every cron job that is due now")
  tick_parser.set_defaults(func=run_tick)
  for name, func, help_text in (
    ("run", run_now, "Run one job now, enabled or not"),
    ("disable", run_disable, "Stop a job running on its schedule until enabled"),
    ("enable", run_enable, "Put a disabled job back on its schedule"),
  ):
    target = sub.add_parser(
      name,
      help=help_text,
      description=f"{help_text}. APP JOB names an app's cron job; one NAME "
      f"alone names one of kelso's own: {', '.join(BUILTINS)}.",
    )
    target.add_argument("name", metavar="APP|NAME")
    target.add_argument("job", nargs="?", metavar="JOB")
    target.set_defaults(func=func)


def run_list(_args: argparse.Namespace, ctx: KelsoCtx) -> None:
  with ctx.kelso_lock("cron"):
    runs = cron_runs(ctx)
  now = datetime.now(UTC)
  rows = []
  for run in runs:
    when = in_words((run.next_at - now).total_seconds())
    if not run.enabled:
      when = "disabled"
    elif not run.runnable:
      when = f"{when} (app stopped)"
    rows.append((run.app_id, run.name, when))
  print(tabulate(rows, tablefmt="plain") if rows else "No cron jobs.")
  print("\nKelso's own, run by kelsod:")
  print(
    tabulate(
      [
        (verb, _every(verb, ctx) if ctx.kelso_db.scheduled(verb)[0] else "disabled")
        for verb in BUILTINS
      ],
      tablefmt="plain",
    )
  )


def run_now(args: argparse.Namespace, ctx: KelsoCtx) -> None:
  if args.job is None:
    _builtin(args.name)
    job, job_args = JOBS[args.name], {}
  else:
    job, job_args = CronJob, {"app": args.name, "job": args.job}
  # The CLI's own handler already shows kelso's log lines.
  job.call(job_args, ctx, started_by=BY_CLI, echo=sys.stderr, echo_logs=False)


def run_disable(args: argparse.Namespace, ctx: KelsoCtx) -> None:
  _set_enabled(args, ctx, False)


def run_enable(args: argparse.Namespace, ctx: KelsoCtx) -> None:
  _set_enabled(args, ctx, True)


def _set_enabled(args: argparse.Namespace, ctx: KelsoCtx, enabled: bool) -> None:
  if args.job is None:
    _builtin(args.name)
    with ctx.kelso_lock(f"cron {args.name}"):
      set_builtin_enabled(ctx, args.name, enabled)
    return
  app = ctx.resolve_app_id(args.name, prefer_loaded=True)
  with ctx.kelso_lock(f"cron {app} {args.job}"):
    set_cron_enabled(ctx, app, args.job, enabled)


def _builtin(name: str) -> None:
  if name not in BUILTINS:
    raise ValueError(
      f"{name!r} is not one of kelso's own jobs ({', '.join(BUILTINS)}); "
      f"for an app's cron job give the app and the job: `kelso cron run APP JOB`"
    )


def _every(verb: str, ctx: KelsoCtx) -> str:
  minutes = EVERY.get(verb)
  if minutes is None:
    return ctx.config.backup.schedule or "not scheduled"
  if minutes % 1440 == 0:
    return "daily" if minutes == 1440 else f"every {minutes // 1440} days"
  if minutes % 60 == 0:
    return "hourly" if minutes == 60 else f"every {minutes // 60} hours"
  return f"every {minutes} minutes"


def run_tick(_args: argparse.Namespace, ctx: KelsoCtx) -> None:
  ran = tick(ctx, by="cron tick", started_by=BY_CLI, echo=sys.stderr)
  if ran is None:
    raise ValueError(
      "A cron tick is already running; nothing was started.\n"
      + lock_holder_hint(cron_lock_path(ctx)).rstrip()
    )
  if not ran:
    print("No cron jobs ran.")
  else:
    for run in ran:
      print(f"Ran {run.app_id} {run.name}")


def in_words(seconds: float) -> str:
  if seconds <= 0:
    return "due"
  name, size = _UNITS[0]
  for unit, length in _UNITS[1:]:
    if seconds > 2 * length:
      name, size = unit, length
  count = round(seconds / size)
  return f"in {count} {name}{'' if count == 1 else 's'}"
