import shutil
from dataclasses import dataclass

from kelso.lib import git
from kelso.lib.config import load_config_file
from kelso.lib.config_edit import add_repo, remove_repo
from kelso.lib.kelso import KelsoCtx
from kelso.lib.repo import (
  GITHUB_SCHEME,
  LOCAL_REPO,
  MirrorResult,
  Repo,
  bound_apps,
  contested_lines,
  get,
  logger,
  mirror,
  name_from_url,
)
from kelso.lib.util import fmt_size


@dataclass(frozen=True)
class AddResult:
  repo: Repo
  mirrored: MirrorResult | None

  def summary(self) -> str:
    added = f"Added repo {self.repo.name} -> {self.repo.describe()}"
    if not self.mirrored:
      return added
    done = self.mirrored
    return (
      f"{added}\nMirrored {len(done.bundles)} apps at {done.sha[:8]} "
      f"({fmt_size(done.total_bytes)})"
    )


def _warn_contested(ctx: KelsoCtx) -> None:
  for line in contested_lines(ctx):
    logger.warning(line)


def add(ctx: KelsoCtx, location: str, *, name: str = "") -> AddResult:
  remote = location.startswith(GITHUB_SCHEME)
  name = name or (name_from_url(location) if remote else "")
  if not name:
    raise ValueError(f"Repo {location} needs a name of its own; pass --name")

  with ctx.locked(f"repo add {name}"):
    add_repo(ctx, name, url=location) if remote else add_repo(ctx, name, path=location)
    # `ctx.config` predates the entry just written.
    fresh = KelsoCtx(load_config_file(ctx.config.config_path))
    repo = fresh.config.repos[name]
    mirrored = mirror(repo, fresh) if remote else None
    if not remote and repo.path.is_dir() and git.adopt(repo.path.resolve()):
      logger.info("put %s under git, so its apps can be edited", repo.path)
  _warn_contested(fresh)
  return AddResult(repo, mirrored)


def update(ctx: KelsoCtx, name: str = "") -> tuple[MirrorResult, ...]:
  wanted = [get(ctx, name)] if name else list(ctx.config.repos.values())
  mirrored = [repo for repo in wanted if repo.mirrored]
  if name and not mirrored:
    raise ValueError(f"Repo {name!r} is a local directory; there is nothing to update")
  with ctx.locked("repo update"):
    results = tuple(mirror(repo, ctx) for repo in mirrored)
  if results:
    _warn_contested(KelsoCtx(load_config_file(ctx.config.config_path)))
  return results


def update_summary(results: tuple[MirrorResult, ...]) -> str:
  if not results:
    return "No mirrored repos to update."
  lines = []
  for result in results:
    sha = result.sha[:8]
    if result.unchanged:
      lines.append(f"{result.name}: already at {sha}")
    else:
      lines.append(
        f"{result.name}: {sha} ({len(result.bundles)} apps, {fmt_size(result.total_bytes)})"
      )
  return "\n".join(lines)


def remove(ctx: KelsoCtx, name: str) -> str:
  repo = get(ctx, name)
  if repo.name == LOCAL_REPO:
    raise ValueError(f"{LOCAL_REPO} is built in and cannot be removed")

  bound = bound_apps(ctx, repo.name)
  with ctx.locked(f"repo remove {name}"):
    remove_repo(ctx, repo.name)
    if repo.checkout is not None:
      shutil.rmtree(repo.checkout, ignore_errors=True)
      ctx.kelso_db.del_repo_state(repo.name)
  if bound:
    logger.warning(
      "These apps were loaded from %s: %s. They keep running, "
      "but kelso will no longer see updates for them.",
      repo.name,
      ", ".join(bound),
    )
  return f"Removed repo {repo.name}"
