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
  get,
  logger,
  mirror,
  name_from_url,
)


@dataclass(frozen=True)
class AddResult:
  repo: Repo
  mirrored: MirrorResult | None


@dataclass(frozen=True)
class RemoveResult:
  name: str
  bound: tuple[str, ...]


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
    if remote:
      return AddResult(repo, mirror(repo, fresh))
    if repo.path.is_dir() and git.adopt(repo.path.resolve()):
      logger.info("put %s under git, so its apps can be edited", repo.path)
    return AddResult(repo, None)


def update(ctx: KelsoCtx, name: str = "") -> tuple[MirrorResult, ...]:
  wanted = [get(ctx, name)] if name else list(ctx.config.repos.values())
  mirrored = [repo for repo in wanted if repo.mirrored]
  if name and not mirrored:
    raise ValueError(f"Repo {name!r} is a local directory; there is nothing to update")
  with ctx.locked("repo update"):
    return tuple(mirror(repo, ctx) for repo in mirrored)


def remove(ctx: KelsoCtx, name: str) -> RemoveResult:
  repo = get(ctx, name)
  if repo.name == LOCAL_REPO:
    raise ValueError(f"{LOCAL_REPO} is built in and cannot be removed")

  bound = bound_apps(ctx, repo.name)
  with ctx.locked(f"repo remove {name}"):
    remove_repo(ctx, repo.name)
    if repo.checkout is not None:
      shutil.rmtree(repo.checkout, ignore_errors=True)
      ctx.kelso_db.del_repo_state(repo.name)
  return RemoveResult(repo.name, bound)
