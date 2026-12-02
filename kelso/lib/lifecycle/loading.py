import os
import shlex
import shutil
import subprocess
from collections.abc import Iterable
from dataclasses import dataclass
from logging import getLogger
from pathlib import Path, PurePosixPath
from typing import IO

from kelso.lib import kproxy
from kelso.lib.apps import AppID, record_app_action
from kelso.lib.bundle import (
  app_id_from_path,
  is_pathlike,
  load_bundle,
  no_bundle_message,
)
from kelso.lib.config import NONE_ROUTE_PROVIDER_TAG, parse_route_providers
from kelso.lib.docker import DOCKER, running_apps
from kelso.lib.kelso import KelsoCtx
from kelso.lib.manifest import NETWORK_MODES, PROXIED_MODES, validate_option
from kelso.lib.recovery import SecretGenerationError, generate_secret
from kelso.lib.routes import (
  RouteProviderError,
  get_route_provider,
  refuse_foreign_route,
  route_ip,
)
from kelso.lib.run_layout import (
  AppRunData,
  AssignedPort,
  AssignedRoute,
  load_run_data,
  loaded_routes,
  network_mode,
  resolved_subdomain,
  write_compose,
)
from kelso.lib.spec import AppSpec
from kelso.lib.store import AppStore
from kelso.lib.util import now_ts, same_path

logger = getLogger("kelso.lifecycle")


def container_recovery_message(app_id: AppID, ctx: KelsoCtx) -> str:
  ids = ", ".join(c.container_id or c.name for c in ctx.run_state(app_id).containers)
  return (
    f"App {app_id} has Kelso-labeled containers but no usable compose.yml: {ids}. "
    "Refusing to remove state; recover or remove these containers manually."
  )


def managed_volume_dirs(app_id: AppID, ctx: KelsoCtx) -> list[Path]:
  return [root / app_id for root in ctx.config.volume_roots.values()]


# busybox's sh, tar, cp and rm are the whole toolbox this needs.
ROOTFS_IMAGE = "alpine:3.22"


def run_as_root(
  what: str,
  script: str,
  mounts: Iterable[Path],
  *,
  stdout: IO[bytes] | None = None,
) -> None:
  # dict, not set: docker rejects the same path bound twice, and the argument
  # order has to be stable for a test to assert on the command.
  resolved = dict.fromkeys(str(mount.resolve()) for mount in mounts)
  # `-v host:guest` is colon-delimited, so a colon in a path silently becomes
  # a different bind rather than an error. Kelso does not allow one anywhere
  # it puts files, so refuse here rather than mount something unintended.
  for path in resolved:
    if ":" in path:
      raise ValueError(
        f"Kelso cannot use a path containing a colon: {path}\n"
        f"Rename it, or point the matching root in config.toml somewhere else."
      )
  binds = [arg for path in resolved for arg in ("-v", f"{path}:{path}")]
  cmd = [DOCKER, "run", "--rm", *binds, ROOTFS_IMAGE, "sh", "-c", script]
  # Debug only: the step that calls this says what it is doing itself.
  logger.debug("using a throwaway %s container to %s", ROOTFS_IMAGE, what)
  logger.debug("running as root in a container: %s", " ".join(cmd))
  # stderr is captured for the error below, so a first-run image pull is silent.
  result = subprocess.run(cmd, stdout=stdout, stderr=subprocess.PIPE)
  if result.returncode != 0:
    detail = (result.stderr or b"").decode(errors="replace").strip()
    message = (
      f"Unable to {what}. Kelso does this in a throwaway {ROOTFS_IMAGE} "
      f"container because containers write volume files as root; that "
      f"container exited {result.returncode}. "
      f"Check the daemon with `docker info`."
    )
    raise RuntimeError(f"{message}\n{detail}" if detail else message)


def assigned_routes(
  run_data: AppRunData, ctx: KelsoCtx
) -> list[tuple[str, AssignedRoute, str]]:
  return [
    (name, route, tag)
    for name, route in run_data.routes.items()
    for tag in _published_tags(route)
  ]


def _published_tags(route: AssignedRoute) -> list[str]:
  return [tag for tag in route.providers if tag and tag != NONE_ROUTE_PROVIDER_TAG]


def preflight_app_routes(run_data: AppRunData, ctx: KelsoCtx) -> None:
  app = run_data.app
  for _, route, tag in assigned_routes(run_data, ctx):
    owner = get_route_provider(ctx, tag).route_owners().get(route.subdomain, app)
    if owner != app:
      domain = ctx.config.provider_domain(tag)
      raise refuse_foreign_route(f"{route.subdomain}.{domain}", owner)


def refuse_taken_subdomains(run_data: AppRunData, ctx: KelsoCtx) -> None:
  holders = ctx.kelso_db.subdomain_holders()
  running = running_apps()
  app = run_data.app
  taken: dict[str, list[str]] = {}
  for subdomain in sorted(route.subdomain for route in run_data.routes.values()):
    for other in sorted((holders.get(subdomain, set()) - {app}) & running):
      taken.setdefault(other, []).append(subdomain)
  if taken:
    held = "; ".join(
      f"{other} is running with subdomain{'s' if len(names) > 1 else ''} "
      + ", ".join(names)
      for other, names in taken.items()
    )
    raise ValueError(
      f"{app} cannot start: {held}. Pick another with "
      f"`kelso config {app} subdomain=<label>`"
    )


def register_app_routes(run_data: AppRunData, ctx: KelsoCtx) -> None:
  routes = assigned_routes(run_data, ctx)
  target = route_ip(ctx) if routes else None
  for name, route, tag in routes:
    if route.host_port < 0:
      raise RouteProviderError(
        f"route {name!r} has no allocated host port; run `kelso load` first"
      )
    domain, port = ctx.config.provider_domain(tag), route.host_port
    get_route_provider(ctx, tag).register_route(
      run_data.app, port, route.subdomain, domain, scheme=route.scheme
    )
    where = f"{route.subdomain}.{domain} -> {route.scheme}://{target}:{port}"
    logger.info("registered route %s via %s: %s", name, tag, where)


def take_down_routes(app: AppID, ctx: KelsoCtx) -> None:
  try:
    unregister_app_routes(app, ctx)
  except Exception as e:
    logger.error("failed to unregister routes for %s: %s", app, e)


def unregister_app_routes(app: AppID, ctx: KelsoCtx) -> None:
  try:
    routes = loaded_routes(app, ctx)
  except TypeError as e:
    logger.error("skipping malformed route records for %s: %s", app, e)
    return
  owners: dict[str, dict[str, str | None]] = {}
  for route in routes.values():
    for tag in _published_tags(route):
      provider = get_route_provider(ctx, tag)
      if tag not in owners:
        owners[tag] = provider.route_owners()
      domain = ctx.config.provider_domain(tag)
      mine = f"route {route.name} of {app}"
      where = f"{route.subdomain}.{domain}"
      if route.subdomain not in owners[tag]:
        logger.warning(
          f"{mine}: no route found for {where} at {tag}; nothing to remove"
        )
      elif (owner := owners[tag][route.subdomain]) != app:
        owner = owner or "something outside kelso"
        logger.warning(
          f"{mine}: {where} at {tag} belongs to {owner} now; leaving it alone"
        )
      else:
        try:
          provider.unregister_route(route.subdomain, domain)
          logger.info(f"unregistered route {route.name} via {tag}: {where}")
        except RouteProviderError as e:
          logger.error(f"failed to unregister route {route.name} for {app}: {e}")


def remove_published_route(tag: str, subdomain: str, ctx: KelsoCtx) -> None:
  provider = get_route_provider(ctx, tag)
  domain = ctx.config.provider_domain(tag)
  owners = provider.route_owners()
  if subdomain not in owners:
    raise ValueError(f"No route {subdomain}.{domain} at {tag}")
  owner = owners[subdomain]
  if owner is None:
    raise ValueError(
      f"{subdomain}.{domain} at {tag} was not published by kelso; "
      f"remove it in the provider itself"
    )
  provider.unregister_route(subdomain, domain)
  logger.info("removed route %s.%s of %s via %s", subdomain, domain, owner, tag)


INCOMING = ".app_bundle.incoming"


def _has_volume_data(app_id: AppID, ctx: KelsoCtx) -> bool:
  return any(
    not entry.is_dir()
    for app_dir in managed_volume_dirs(app_id, ctx)
    if app_dir.is_dir()
    for entry in app_dir.rglob("*")
  )


def _remove(path: Path) -> None:
  if path.is_dir() and not path.is_symlink():
    shutil.rmtree(path)
  else:
    path.unlink()


def sync_into(src: Path, dst: Path) -> None:
  # Docker Desktop's VM caches lookups of bind sources by name. Replacing a
  # folder or file under app_bundle/ leaves that cache pointing at the deleted
  # one, and the next bind fails with "bind source path does not exist".
  for old in dst.iterdir():
    if not (src / old.name).exists(follow_symlinks=False):
      _remove(old)
  for new in src.iterdir():
    target = dst / new.name
    if new.is_dir() and not new.is_symlink():
      if target.is_symlink() or (target.exists() and not target.is_dir()):
        _remove(target)
      target.mkdir(exist_ok=True)
      sync_into(new, target)
      continue
    if target.is_symlink() or new.is_symlink() or target.is_dir():
      if target.exists(follow_symlinks=False):
        _remove(target)
    shutil.copy2(new, target, follow_symlinks=False)


def generate_missing_config(spec: AppSpec, store: AppStore) -> None:
  for config_name, config in spec.config.items():
    if config.default is None or store.has_config(config_name):
      continue
    try:
      value = generate_secret(config.default) if config.secret else config.default
      store.set_config(config_name, config.secret, value)
    except SecretGenerationError as e:
      logger.error(f"{config_name}: {e}")


def _clear_and_reallocate_ports(spec: AppSpec, ctx: KelsoCtx) -> None:
  hdb, app = ctx.kelso_db, spec.app
  hdb.clear_routes(app)
  hdb.clear_ports(app)
  if spec.network_mode == "host":
    return
  subdomain = resolved_subdomain(spec, ctx)
  if spec.routes and not subdomain:
    raise ValueError(
      f"App {app} needs a subdomain for its routes; "
      f"run `kelso config {app} subdomain=<label>`"
    )

  def port(declared) -> int:
    return hdb.next_free_port() if declared.needs_allocation else declared.host_port

  store = ctx.app_store(app)
  for name, r in spec.routes.items():
    providers = tuple(store.get_route_assignment(name) or ())
    route = AssignedRoute(
      name, r.subdomain(subdomain), r.run_unit_name, port(r), r.container_port,
      r.scheme, providers,
    )  # fmt: skip
    hdb.set_route(app, name, route.record())
  for name, p in spec.ports.items():
    assigned = AssignedPort(name, p.run_unit_name, port(p), p.container_port, p.proto)
    hdb.set_port(app, name, assigned.record())


def _apply_default_route_assignments(spec: AppSpec, ctx: KelsoCtx) -> None:
  store = ctx.app_store(spec.app)
  default = ctx.config.default_route_provider
  tags = [] if default == NONE_ROUTE_PROVIDER_TAG else [default]
  for name, route in spec.routes.items():
    if not route.admin and not store.has_route_assignment(name):
      store.set_route_assignment(name, tags)


def rebuild_volume_links(spec: AppSpec, run_data: AppRunData) -> tuple[str, ...]:
  volumes_root = run_data.run_path / "volumes"
  existing = {
    link.name: kind.name
    for kind in (volumes_root.iterdir() if volumes_root.is_dir() else ())
    if kind.is_dir()
    for link in kind.iterdir()
  }
  for name, kind in existing.items():
    volume = spec.volumes.get(name)
    if volume is not None and volume.kind != kind:
      raise ValueError(
        f"App {spec.app} - volume {name} changed kind from {kind} to "
        f"{volume.kind}, but its data lives under the {kind} root. Move it by "
        f"hand, or run `kelso rm --purge {spec.app}` to delete it."
      )
  # Only links live here; the data they point at is outside the run dir, or (for
  # app volumes) under app_bundle/. So the whole tree can be torn down and rebuilt.
  shutil.rmtree(volumes_root, ignore_errors=True)
  _link_volumes(spec, run_data, host=False)
  _make_nested_mountpoints(spec, run_data)
  return tuple(sorted(name for name in existing if name not in spec.volumes))


# Sticky and writable by everyone, as /tmp is: a container running as any uid can
# make its own folders in a new volume, and only remove what it made.
SHARED_DIR_MODE = 0o1777


def _make_shared_dirs(root: Path, path: Path) -> None:
  root.mkdir(parents=True, exist_ok=True)
  for part in reversed((path, *path.parents)[: len(path.relative_to(root).parts)]):
    if not part.exists():
      part.mkdir()
      part.chmod(SHARED_DIR_MODE)


def _make_nested_mountpoints(spec: AppSpec, run_data: AppRunData) -> None:
  # Docker creates a missing mount target as root, and the app can't write there.
  for unit in spec.run_units.values():
    mounts = sorted(
      ((PurePosixPath(b.guest_path), name) for name, b in unit.volumes.items()),
      key=lambda m: len(m[0].parts),
    )
    for i, (inner, _) in enumerate(mounts):
      outers = [(p, n) for p, n in mounts[:i] if inner.is_relative_to(p)]
      if not outers:
        continue
      outer_path, outer_name = outers[-1]
      link = run_data.volume_links.get(outer_name)
      if link is None or not link.mkdir or outer_path == inner:
        continue
      _make_shared_dirs(link.source, link.source / inner.relative_to(outer_path))


def link_host_volumes(spec: AppSpec, run_data: AppRunData) -> None:
  unlink_host_volumes(run_data.run_path)
  _link_volumes(spec, run_data, host=True)


def unlink_host_volumes(run_path: Path) -> None:
  shutil.rmtree(run_path / "volumes" / "host", ignore_errors=True)


@dataclass(frozen=True)
class LoadResult:
  spec: AppSpec
  run_data: AppRunData
  dropped_volumes: tuple[str, ...] = ()


def materialize(spec: AppSpec, ctx: KelsoCtx) -> tuple[AppRunData, tuple[str, ...]]:
  _clear_and_reallocate_ports(spec, ctx)
  db = ctx.kelso_db
  if network_mode(spec, ctx) not in PROXIED_MODES:
    db.clear_subnet(spec.app)
  elif db.get_subnet(spec.app) is None:
    db.set_subnet(spec.app, db.next_free_subnet())
  run_data = load_run_data(spec, ctx)
  if run_data.load_blockers:
    raise ValueError(
      "\n".join(
        f"{i.problem}\n  {i.fix}" if i.fix else i.problem
        for i in run_data.load_blockers
      )
    )
  dropped = rebuild_volume_links(spec, run_data)
  rebuild_kproxy_dir(spec, run_data)
  write_compose(spec, run_data, ctx)
  return run_data, dropped


def rebuild_kproxy_dir(spec: AppSpec, run_data: AppRunData) -> None:
  if run_data.restricted is None:
    shutil.rmtree(run_data.run_path / kproxy.KPROXY_RUN_DIR, ignore_errors=True)
  write_kproxy_rules(run_data)


def write_kproxy_rules(run_data: AppRunData) -> None:
  if run_data.restricted is None:
    return
  root = run_data.run_path / kproxy.KPROXY_RUN_DIR
  root.mkdir(exist_ok=True)
  (root / "rules.txt").write_text(run_data.restricted.rules)


@dataclass(frozen=True)
class LoadTarget:
  app_id: AppID
  # None when no bundle is on disk; a loaded app then starts from its run copy.
  bundle: Path | None
  # The repo the bundle is in, to say so; None for one named by path.
  repo: str | None

  def require_bundle(self) -> Path:
    if self.bundle is None:
      raise ValueError(no_bundle_message(self.app_id))
    return self.bundle


def load_source(target: LoadTarget, bundle: Path, ctx: KelsoCtx) -> str:
  repo = ctx.config.repos.get(target.repo) if target.repo else None
  if repo is None:
    return str(bundle)
  where = f"repo {repo.name}"
  if repo.mirrored:
    state = ctx.kelso_db.get_repo_state(repo.name)
    at = f" at {state['sha'][:8]}" if state else ""
    where += f" ({repo.describe()}{at})"
  return f"{where}: {bundle}"


def load_target(ctx: KelsoCtx, target: str, *, force: bool = False) -> LoadTarget:
  if is_pathlike(target):
    bundle = Path(target).expanduser().resolve()
    resolved = LoadTarget(app_id_from_path(bundle), bundle, None)
  else:
    name, _, repo = target.partition("@")
    app = ctx.inventory.app_id(name, repo=repo)
    entry = ctx.inventory.bundle(app, repo)
    resolved = LoadTarget(app, entry and entry.path, entry and entry.repo)
  was, now = ctx.loaded_origin(resolved.app_id), resolved.bundle
  if force or was is None or now is None or same_path(was, now):
    return resolved
  raise ValueError(
    f"{resolved.app_id} was previously loaded from {was}, and this would "
    f"load it from {now}.\n"
    f"Its configuration, secrets and volume data were made for the old source "
    f"and would carry over.\n"
    f"Pass --force if you know that is fine. Otherwise remove it completely "
    f"with `kelso rm --purge {resolved.app_id}` and load again."
  )


def apply_config_sets(
  spec: AppSpec, sets: list[tuple[str, str]], store: AppStore
) -> None:
  for name, value in sets:
    config = spec.config.get(name)
    if not config:
      raise ValueError(
        f"No config {name} in {spec.app}'s manifest; "
        f"`kelso config {spec.app}` lists them"
      )
    if not value:
      raise ValueError(f"Empty value for config {name!r}")
    validate_option(name, value)
    store.set_config(name, config.secret, value)


def assign_route(spec: AppSpec, route_name: str, raw: str, ctx: KelsoCtx) -> list[str]:
  app = spec.app
  if route_name not in spec.routes:
    known = ", ".join(sorted(spec.routes)) or "(none)"
    raise ValueError(
      f"route {route_name!r} is not declared in {app}'s manifest; known routes: {known}"
    )
  tags = parse_route_providers(route_name, raw)
  for tag in tags:
    if tag not in ctx.config.route_providers:
      known = ", ".join(sorted(ctx.config.route_providers))
      raise ValueError(
        f"route provider {tag!r} is not configured; known tags: {known}. "
        f"Add [route_provider.{tag}] to config.toml"
      )

  ctx.app_store(app).set_route_assignment(route_name, tags)
  # The compose file carries ${routes.*} URLs, so the next start needs it rewritten.
  if ctx.is_loaded(app):
    write_compose(spec, load_run_data(spec, ctx), ctx)
  return tags


def set_network(spec: AppSpec, mode: str | None, store: AppStore) -> None:
  if mode is not None and mode not in NETWORK_MODES:
    choices = ", ".join(m for m in NETWORK_MODES if m != "host")
    raise ValueError(f"network mode {mode!r} is not one of {choices}, or default")
  if "host" in (mode, spec.network_mode) and mode not in (None, spec.network_mode):
    raise ValueError(
      f"{spec.app}: host networking can't be switched to or from; "
      f"it is the manifest's to choose"
    )
  store.set_network_mode(None if mode == spec.network_mode else mode)


def bind(spec: AppSpec, volname: str, host_volume_tag: str, ctx: KelsoCtx) -> None:
  app, tag = spec.app, host_volume_tag
  vol = spec.volumes.get(volname)
  if vol is None:
    raise ValueError(
      f"App {app} - no such volume {volname}; "
      f"`kelso config {app}` lists its host volumes"
    )
  if vol.kind != "host":
    raise ValueError(
      f"App {app} - volume {volname}, kind={vol.kind}, only host volumes can be bound"
    )
  host_vol = ctx.config.host_volumes.get(tag)
  if host_vol is None:
    known = ", ".join(sorted(ctx.config.host_volumes)) or "(none)"
    raise ValueError(
      f"App {app} - host volume {tag!r} is not configured; "
      f"known tags: {known}. Add [host_volume.{tag}] to config.toml"
    )
  if host_vol.readonly and not vol.readonly:
    raise ValueError(
      f"App {app} - host volume {tag!r} is readonly, but volume "
      f"{volname} is writable; declare it with readonly = true, or bind to a "
      f"writable host volume"
    )
  if not host_vol.path.exists():
    raise ValueError(
      f"App {app} - host volume {tag!r} path does not exist: "
      f"{host_vol.path}. Create it, or point the host volume elsewhere with "
      f"`kelso system host-volume --set {tag}=<path>`"
    )
  if host_vol.require_mount and not host_vol.path.is_mount():
    raise ValueError(
      f"App {app} - host volume {tag!r} is not mounted at "
      f"{host_vol.path}; mount the share, or clear require_mount on "
      f"[host_volume.{tag}]"
    )
  ctx.app_store(app).set_bind(volname, tag)


def _refuse_version_change(app: AppID, spec: AppSpec, ctx: KelsoCtx) -> None:
  try:
    loaded = ctx.loaded_spec(app)
  except ValueError:
    return
  if loaded is not None and loaded.version != spec.version:
    raise ValueError(
      f"App {app} is loaded at version {loaded.version}, and this would load "
      f"{spec.version}. Run `kelso update {app}`, which backs it up first."
    )


def check_same_version(app: AppID, bundle: Path, ctx: KelsoCtx) -> None:
  try:
    spec = load_bundle(bundle).app_spec()
  except ValueError:
    return
  _refuse_version_change(app, spec, ctx)


def load(
  app: AppID,
  bundle: Path,
  ctx: KelsoCtx,
  *,
  version_change: bool = False,
) -> LoadResult:
  with ctx.locked(f"load {app}", app):
    paths = ctx.loaded_paths(app)
    was_loaded = paths.exists()
    running_count = ctx.run_state(app).running_count
    if running_count:
      raise ValueError(
        f"App {app} has {running_count} running Kelso-labeled container(s); "
        f"run `kelso stop {app}` first"
      )
    # Config gone while the data it belongs to is still here means someone
    # deleted the logtab by hand. Loading would generate fresh `auto` secrets
    # against data expecting the old ones, so refuse instead.
    config_path = ctx.config.app_config_path(app)
    if not config_path.is_file() and _has_volume_data(app, ctx):
      raise ValueError(
        f"App {app} has volume data but no config at {config_path}. "
        f"Loading would generate new secrets that its existing data does not "
        f"expect. Restore it from a backup, or run "
        f"`kelso rm --purge {app}` to delete its config and data together."
      )
    # Extract the bundle under var/run/ first, validate *that* copy, then promote it
    # to app_bundle/. AppSpec always comes from the run tree, never the source bundle.
    run_path = paths.run_path
    run_path.mkdir(parents=True, exist_ok=True)
    run_path.chmod(0o700)
    incoming = run_path / INCOMING
    try:
      shutil.rmtree(incoming, ignore_errors=True)
      load_bundle(bundle).extract_to(incoming)
      spec = AppSpec.from_file(incoming / "manifest.toml", app)
      if not version_change:
        _refuse_version_change(app, spec, ctx)
    except Exception:
      shutil.rmtree(incoming, ignore_errors=True)
      if not any(run_path.iterdir()):
        run_path.rmdir()
      raise
    if paths.bundle_path_in_run.is_dir():
      sync_into(incoming, paths.bundle_path_in_run)
      shutil.rmtree(incoming)
    else:
      os.replace(incoming, paths.bundle_path_in_run)
    store = ctx.app_store(app)
    store.set_meta("origin", str(bundle))
    # On the way down: routes are re-derived below, and may come back under a
    # different name, so what was published goes first.
    if was_loaded:
      take_down_routes(app, ctx)
    generate_missing_config(spec, store)
    _apply_default_route_assignments(spec, ctx)
    try:
      run_data, dropped = materialize(spec, ctx)
    except Exception:
      record_app_action("load-failed", app, ctx)
      raise
    store.set_meta("loaded_at", now_ts())
    store.set_meta("loaded_version", spec.version)
    record_app_action("loaded", app, ctx, version=spec.version)
    return LoadResult(spec, run_data, dropped)


IN_USE = "in use"
IDLE = "idle"
# The app is not loaded, so no manifest speaks for the volume; kept on purpose.
UNLOADED = "unloaded"
# The app is loaded and its manifest does not name the volume as this kind.
ORPHANED = "orphaned"
# The app is loaded but its manifest no longer parses, so nothing can say.
UNKNOWN = "unknown"


@dataclass(frozen=True)
class VolumeOnDisk:
  app_id: AppID
  name: str
  kind: str
  path: Path
  use: str


def volumes_on_disk(ctx: KelsoCtx) -> list[VolumeOnDisk]:
  running = {o.app_id for o in ctx.observations() if o.running_count}
  specs: dict[str, AppSpec | None] = {}
  found = []
  for kind, root in sorted(ctx.config.volume_roots.items()):
    for app_dir in (
      sorted(p for p in root.iterdir() if p.is_dir()) if root.is_dir() else ()
    ):
      app_id = AppID(app_dir.name)
      if app_id not in specs:
        try:
          specs[app_id] = ctx.loaded_spec(app_id)
        except ValueError:
          specs[app_id] = None
      spec = specs[app_id]
      for volume_dir in sorted(p for p in app_dir.iterdir() if p.is_dir()):
        declared = spec.volumes.get(volume_dir.name) if spec else None
        if spec is None:
          use = UNKNOWN if ctx.is_loaded(app_id) else UNLOADED
        elif declared is None or declared.kind != kind:
          use = ORPHANED
        else:
          use = IN_USE if app_id in running else IDLE
        found.append(VolumeOnDisk(app_id, volume_dir.name, kind, volume_dir, use))
  return found


def remove_orphaned_volume(app_id: AppID, name: str, ctx: KelsoCtx) -> None:
  orphans = [
    v
    for v in volumes_on_disk(ctx)
    if v.app_id == app_id and v.name == name and v.use == ORPHANED
  ]
  if not orphans:
    raise ValueError(
      f"{app_id} has no orphaned volume {name!r}; only a volume its manifest "
      f"no longer names can be removed this way"
    )
  for volume in orphans:
    remove_as_root(volume.path, f"remove the orphaned volume {volume.path}")
    logger.info("Removed orphaned %s volume %s of %s", volume.kind, name, app_id)


def _link_volumes(spec: AppSpec, run_data: AppRunData, *, host: bool) -> None:
  for name, link in run_data.volume_links.items():
    if (spec.volumes[name].kind == "host") != host:
      continue
    logger.debug("volume %s: %s -> %s", name, link.destination, link.target)
    if not host:
      if link.mkdir:
        _make_shared_dirs(link.source.parent, link.source)
      if not link.source.exists():
        raise ValueError(f"volume {name} source does not exist: {link.source}")
    link.destination.parent.mkdir(parents=True, exist_ok=True)
    link.destination.symlink_to(link.target)


def remove_as_root(path: Path, what: str | None = None) -> None:
  """Delete what a container may have written as root."""
  if path.exists():
    quoted = shlex.quote(str(path.resolve()))
    run_as_root(what or f"remove {path}", f"rm -rf -- {quoted}", [path.parent])
