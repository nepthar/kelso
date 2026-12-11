import logging
import re
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import kelso
from kelso.lib import git
from kelso.lib.bundle import scan_bundles
from kelso.lib.util import (
  fmt_size,
  now_ts,
  same_path,
  validate_github_segment,
  validate_identifier,
)

logger = logging.getLogger("kelso.repo")

LOCAL_REPO = "local"

GITHUB_SCHEME = "github://"

_REF_RE = re.compile(r"[A-Za-z0-9._-]+")

RepoKind = Literal["local", "github"]

USAGE = (
  f"{GITHUB_SCHEME}<user>/<repo>[/<path>][@<ref>]\n"
  f"  e.g. {GITHUB_SCHEME}nepthar/kelso/apps@main\n"
  f"  <path> is the folder of apps inside the repository, and defaults to its\n"
  f"  root. <ref> is a branch, tag, or commit sha. Left off, it is the\n"
  f"  repository's default branch; for the repository kelso was installed\n"
  f"  from, it is the commit kelso was installed at."
)

# What git calls a repository's default branch.
DEFAULT_BRANCH = "HEAD"


@dataclass(frozen=True)
class GithubFolder:
  user: str
  repo: str
  path: tuple[str, ...]
  ref: str | None = None

  @property
  def ships_with_kelso(self) -> bool:
    installed = (kelso.INSTALLED_URL or "").lower().rstrip("/").removesuffix(".git")
    return installed == f"https://github.com/{self.user}/{self.repo}".lower()

  @property
  def fetch_ref(self) -> str:
    """What to fetch: the ref given, or the apps that match this kelso."""
    if self.ref is not None:
      return self.ref
    if self.ships_with_kelso and kelso.INSTALLED_COMMIT:
      return kelso.INSTALLED_COMMIT
    return DEFAULT_BRANCH

  @property
  def url(self) -> str:
    where = "/".join((f"{GITHUB_SCHEME}{self.user}", self.repo, *self.path))
    return f"{where}@{self.ref}" if self.ref is not None else where

  @property
  def clone_url(self) -> str:
    return f"https://github.com/{self.user}/{self.repo}.git"

  @property
  def repo_path(self) -> str:
    return "/".join(self.path)

  def describe(self, sha: str) -> str:
    where = f" {self.repo_path}" if self.path else ""
    return f"{self.user}/{self.repo}@{sha[:8]}{where}"


@dataclass(frozen=True)
class Repo:
  name: str
  path: Path
  kind: RepoKind
  remote: GithubFolder | None = None
  # Where a mirrored repo's git checkout lives; `path` is its folder inside.
  checkout: Path | None = None

  @property
  def mirrored(self) -> bool:
    return self.remote is not None

  def describe(self) -> str:
    return self.remote.url if self.remote else str(self.path)


def parse_github_url(raw: str) -> GithubFolder:
  if not raw.startswith(GITHUB_SCHEME):
    raise ValueError(f"Unsupported repo url {raw!r}; expected\n  {USAGE}")

  where, at, ref = raw[len(GITHUB_SCHEME) :].partition("@")
  parts = where.split("/")
  if len(parts) < 2:
    raise ValueError(f"Malformed repo url {raw!r}; expected\n  {USAGE}")

  user, repo, *path = parts
  user = validate_github_segment(user, "user")
  repo = validate_github_segment(repo, "repo")
  if at and not ref:
    raise ValueError(f"Malformed repo url {raw!r}: empty ref after @")
  # The ref is handed to `git fetch`, where a leading dash would be an option.
  if at and (not _REF_RE.fullmatch(ref) or ref.startswith("-") or ".." in ref):
    raise ValueError(
      f"Malformed repo url {raw!r}: {ref!r} is not a branch, tag, or commit sha"
    )
  for segment in path:
    check_segment(segment, raw)

  return GithubFolder(user=user, repo=repo, path=tuple(path), ref=ref if at else None)


def check_segment(segment: str, context: str) -> None:
  if segment in ("", ".", ".."):
    raise ValueError(f"Malformed path segment {segment!r} in {context}")
  if any(c < " " or c == "\x7f" for c in segment):
    raise ValueError(f"Unprintable character in path segment of {context}")


def name_from_url(raw: str) -> str:
  name = parse_github_url(raw).repo
  try:
    validate_identifier(name)
  except ValueError as e:
    raise ValueError(
      f"{raw} implies the repo name {name!r}, which kelso cannot use: {e}\n"
      f"Pass --name to choose another."
    ) from e
  return name


# --- mirroring -------------------------------------------------------------

MAX_BUNDLES = 128
MAX_REPO_BYTES = 64 * 1024 * 1024


@dataclass(frozen=True)
class MirrorResult:
  name: str
  sha: str
  previous_sha: str | None
  bundles: tuple[str, ...]
  total_bytes: int

  @property
  def unchanged(self) -> bool:
    return self.sha == self.previous_sha


def mirror(repo: Repo, ctx) -> MirrorResult:
  if repo.remote is None or repo.checkout is None:
    raise ValueError(
      f"Repo {repo.name!r} is a local directory; there is nothing to update"
    )

  previous = git.head(repo.checkout)
  logger.info("Fetching the latest from %s", repo.remote.url)
  try:
    sha = git.checkout_folder(
      repo.checkout,
      repo.remote.clone_url,
      repo.remote.fetch_ref,
      repo.remote.repo_path,
    )
  except RuntimeError as e:
    raise ValueError(f"Could not update {repo.name} from {repo.remote.url}: {e}") from e
  if not repo.path.is_dir():
    raise ValueError(
      f"{repo.remote.url}: there is no folder {repo.remote.repo_path!r} at {sha[:8]}"
    )

  bundles = tuple(sorted(app_id for app_id, _ in scan_bundles(repo.path)))
  total = sum(
    f.stat().st_size
    for f in repo.path.rglob("*")
    if f.is_file() and ".git" not in f.relative_to(repo.checkout).parts
  )
  if len(bundles) > MAX_BUNDLES or total > MAX_REPO_BYTES:
    shutil.rmtree(repo.checkout)
    ctx.kelso_db.del_repo_state(repo.name)
    raise ValueError(
      f"{repo.describe()} holds {len(bundles)} apps in {fmt_size(total)}, over "
      f"kelso's limit of {MAX_BUNDLES} apps or {fmt_size(MAX_REPO_BYTES)} for one "
      f"repo. Its copy was removed."
    )

  ctx.kelso_db.set_repo_state(repo.name, sha=sha, at=now_ts())
  return MirrorResult(repo.name, sha, previous, bundles, total)


# --- the repo verbs --------------------------------------------------------


@dataclass(frozen=True)
class AddResult:
  repo: Repo
  mirrored: MirrorResult | None


@dataclass(frozen=True)
class RemoveResult:
  name: str
  bound: tuple[str, ...]


def add(ctx, location: str, *, name: str = "") -> AddResult:
  from kelso.lib.config import load_config_file
  from kelso.lib.config_edit import add_repo
  from kelso.lib.kelso import KelsoCtx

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


def update(ctx, name: str = "") -> tuple[MirrorResult, ...]:
  wanted = [get(ctx, name)] if name else list(ctx.config.repos.values())
  mirrored = [repo for repo in wanted if repo.mirrored]
  if name and not mirrored:
    raise ValueError(f"Repo {name!r} is a local directory; there is nothing to update")
  with ctx.locked("repo update"):
    return tuple(mirror(repo, ctx) for repo in mirrored)


def remove(ctx, name: str) -> RemoveResult:
  from kelso.lib.config_edit import remove_repo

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


def get(ctx, name: str) -> Repo:
  repo = ctx.config.repos.get(name)
  if repo is None:
    known = ", ".join(sorted(ctx.config.repos))
    raise ValueError(f"No repo {name!r}; configured repos: {known}.")
  return repo


def bound_apps(ctx, name: str) -> tuple[str, ...]:
  repo = ctx.config.repos.get(name)
  if repo is None:
    return ()
  return tuple(
    sorted(
      app_id
      for app_id, origin in ctx.inventory.origins.items()
      if origin is not None and same_path(origin.parent, repo.path)
    )
  )


def contested_lines(ctx) -> list[str]:
  return [
    f"{app_id} is in {len(repos)} repos ({', '.join(sorted(repos))}); "
    f"load it as {app_id}@<repo>."
    for app_id, repos in sorted(ctx.inventory.contested().items())
  ]
