"""Finds what has changed upstream: each mirrored repo, and kelso itself.

It only asks the remote what a branch or tag names now. Nothing is fetched or
installed: `kelso repo update` and `kelso system update` do that, when asked.
"""

import logging

import kelso
from kelso.lib import git
from kelso.lib.kelso import KelsoCtx
from kelso.lib.repo import DEFAULT_BRANCH

logger = logging.getLogger("kelso.update_check")

KELSO = "kelso"


def check_updates(ctx: KelsoCtx) -> list[str]:
  """Record what each upstream names now; return those that have changed."""
  watched = {}
  if kelso.INSTALLED_FROM and kelso.INSTALLED_REF and kelso.INSTALLED_COMMIT:
    watched[KELSO] = (
      kelso.INSTALLED_FROM,
      kelso.INSTALLED_REF,
      kelso.INSTALLED_COMMIT,
    )
  for name, repo in ctx.config.repos.items():
    state = ctx.kelso_db.get_repo_state(name) if repo.mirrored else None
    if state:
      ref = repo.remote.ref or DEFAULT_BRANCH
      watched[name] = (repo.remote.clone_url, ref, state["sha"])

  changed = []
  for name, (url, ref, have) in watched.items():
    try:
      newest = git.remote_sha(url, ref)
    except RuntimeError as e:
      logger.warning("Could not ask %s about %s: %s", url, ref, e)
      continue
    # None: a commit sha, which names the same thing forever.
    if newest is None:
      continue
    if newest != ctx.kelso_db.get_upstream(name):
      ctx.kelso_db.set_upstream(name, newest)
    if newest != have:
      changed.append(name)
  return changed
