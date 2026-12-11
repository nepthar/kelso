import argparse
import logging
import os
import shutil
import socket
from pathlib import Path

from kelso.cli import firstrun, phrase, uninstall
from kelso.cli.service import NO_SYSTEMD, install_service
from kelso.lib import git, recovery, service
from kelso.lib.config import (
  CONF_DIR,
  MASTER_KEYFILE,
  ROOT_LOCATIONS,
  VAR_DIRS,
  VOLUME_KINDS,
  load_config_file,
)
from kelso.lib.doctor import tool_problems
from kelso.lib.kelso import KelsoCtx
from kelso.lib.receipt import volume_root_lines
from kelso.lib.repo import LOCAL_REPO
from kelso.lib.route_address import adapter_addresses

logger = logging.getLogger("kelso.cli")

DEFAULT_ROOT = Path("~/kelso")
DEMO_REPO = "github://nepthar/kelso/demo-apps"

CONFIG_TEMPLATE = """\
# Kelso configuration — edit this file to change your setup.
# Paths are relative to the directory containing this file unless absolute.
# Loaded apps live in var/run/, repos in repos/, and the master key, kelsodb
# and per-app config in conf/; those are fixed.

port_base = 41000

# Each kproxy app's private network is a /24 from this pool. Move it if it
# overlaps a network this machine is on.
# subnet_pool = "10.250.0.0/16"

# Set on a workstation, where apps are written: lets `kelso load --dev` run a
# bundle folder with its app folders linked to the source, not copied.
# dev_mode = true

# Whether docker runs in a VM, as Docker Desktop does. Kelso then works around
# two faults in such a VM's file sharing: it shows docker each folder it
# remakes, and it keeps backups from a file flag the sharing cannot read with.
# Unset, this is true on macOS and false elsewhere.
# docker_in_vm = true

# Where route ports are published and gateway providers send traffic: one IP
# address of this host, or one or more of its network adapters, such as "eth0"
# or "eth0,wlan0". An adapter follows whatever IPv4 address it has when an app
# is loaded; providers point at the first one's. Apps with routes do not start
# without it. A top-level key, like link_address: keep both above the first
# [table].
# route_address = "eth0"

# The host in links people click: the `<-` URLs `kelso status APP` prints and
# the web UI. Defaults to route_address's first address, then localhost.
# link_address = "10.0.0.5"

# Routes are auto-assigned to this provider tag on first load (like a config
# default), unless marked admin = true in the manifest. The reserved tag
# "none" is a built-in noop and is the default when this key is omitted.
# default_gateway_provider = "web"

# Repos are where the catalog comes from. `repos/local` is always there and is
# where you drop bundles by hand. Add more with `kelso repo add`, which writes
# tables like the ones below -- a directory on this machine, or a folder in a
# GitHub repository that kelso mirrors into repos/<name> with git.
#
# An app id carried by two repos is ambiguous: `kelso doctor` reports those,
# and you load one by naming its repo, `kelso load <app>@<repo>`.
#
# Adding a repo is a standing commitment to whatever appears in it later, not
# just to what is in it today. This one ships enabled; remove the table to drop
# it, or run `kelso repo remove <name>`.

# The apps kelso maintains and expects you to actually run. A url may end in
# @<branch or tag>. This one does not, and kelso was installed from this
# repository, so its apps are the ones at the commit kelso was installed at:
# they always match it, and after upgrading kelso, `kelso repo update` brings
# them along. For another branch's apps as well, add the same repo again under
# another name: `kelso repo add github://nepthar/kelso/apps@main --name staples-main`.
[repo.staples]
url = "github://nepthar/kelso/apps"

# A directory on this machine, for bundles you are writing yourself:
#
# [repo.dev]
# path = "~/code/bundles"

# Backups: every app's data volumes, its configuration and the bundle it was
# loaded from, plus kelso's own state, into backups/ next to this file. Point
# backups/ at another disk by replacing it with a link, as with a volume root;
# require_mount refuses to back up while that disk is not mounted. Keep is per
# app, and small on purpose. Without a schedule, kelsod takes none on its own:
# remove the line to turn nightly backups off.

[backup]
schedule = "0 3 * * *"
# require_mount = false
# keep          = { daily = 3, weekly = 2, monthly = 1, manual = 5 }

# How this machine's kelsod runs; a change takes a restart of it. `port` also
# serves the admin API over TCP, for a container the admin socket cannot reach
# into (Docker Desktop) or an ssh tunnel: it has no authentication, so `host`
# stays on loopback unless the network is trusted. `startup_jobs = "skip"`
# leaves kelso's scheduled jobs to their schedules instead of running each as
# kelsod starts. `startup_run_level` is the highest start group whose apps
# kelsod brings back when it starts; 0 brings back none.
#
# [kelsod]
# port              = 9800
# host              = "127.0.0.1"
# sign_in_port      = 9801
# startup_jobs      = "on_startup"
# startup_run_level = 7

# Optional: reverse-proxy (or other) providers that publish app routes.
# Each block is tagged by you ("web", "lan", "homelab", …); `kind` selects
# the implementation. Kind-specific settings go under `args`. Store the
# password with `kelso secret set gateway_provider.web.password`,
# then verify with `kelso route check web`. Assign routes with
# `kelso config <app> route.main=web`.
#
# [gateway_provider.web]
# kind   = "nginx_proxy_manager"
# domain = "example.com"
# [gateway_provider.web.args]
# endpoint        = "http://npm-host:81"
# email           = "admin@example.com"
# password_secret = "gateway_provider.web.password"

# Pangolin publishes each route as a public HTTP resource on `domain`, with a
# target on `site` pointing at route_address. `endpoint` must be https -- the
# API key is a bearer token on every call. `org_id` and `site` are the names in
# the Pangolin dashboard URL: .../<org_id>/settings/sites/<site>/general. Store
# the key with `kelso secret set gateway_provider.tunnel.api_key`.
#
# [gateway_provider.tunnel]
# kind   = "pangolin"
# domain = "example.com"
# [gateway_provider.tunnel.args]
# endpoint       = "https://pangolin-host:3003"
# org_id         = "my-org"
# site           = "substantial-atractaspis-branchi"
# api_key_secret = "gateway_provider.tunnel.api_key"

# Cloudflare Tunnel publishes each route as an ingress rule on a remotely-managed
# tunnel plus a proxied CNAME in the zone, so nothing is exposed on your router.
# Run the connector itself with `kelso load cloudflared`. `account_id` and
# `tunnel_id` are in the Zero Trust dashboard; the API token needs Account >
# Cloudflare Tunnel: Edit and Zone > DNS: Edit. Store the token with
# `kelso secret set gateway_provider.cf.api_token`.
#
# [gateway_provider.cf]
# kind   = "cloudflare_tunnel"
# domain = "example.com"
# [gateway_provider.cf.args]
# account_id       = "0123456789abcdef0123456789abcdef"
# tunnel_id        = "8a7b6c5d-4e3f-2a1b-0c9d-8e7f6a5b4c3d"
# api_token_secret = "gateway_provider.cf.api_token"
# # zone_id is optional; kelso looks the zone up by domain when it is omitted.

# Optional: tagged host paths that apps with kind = "host" volumes can bind to.
# Paths must exist before an app binds one. Assign with
# `kelso config <app> volume.media=media`.
# Set require_mount = true for network shares or external drives so an empty
# mount-point directory is refused when the share is not mounted.
#
# [host_volume.media]
# path          = "/mnt/media"
# readonly      = true
# require_mount = true
"""


TUTORIAL = f"""
Take kelso for a spin with its demo apps, small ones that each show off a
feature. Add them as a repo, then start one and run its commands:
  kelso repo add {DEMO_REPO} --name demos
  kelso start demo-cron              load and start it
  kelso cmd demo-cron                list the commands it declares
  kelso cmd demo-cron stamp hello    run one
  kelso cmd demo-cron show           and another, to see what it wrote
  kelso logs demo-cron               its containers' output
  kelso stop demo-cron
`kelso repo list` shows every app you can start. When you are done exploring,
`kelso unload demo-cron` and `kelso repo remove demos` tidy up.

{firstrun.BY_HAND}"""


def lan_address() -> str | None:
  # A UDP connect sends nothing; it only makes the kernel pick a source address.
  with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
    try:
      probe.connect(("192.0.2.1", 9))
      address = probe.getsockname()[0]
    except OSError:
      return None
  return None if address.startswith(("127.", "0.")) else address


def detected_route_address() -> tuple[str, str] | None:
  """The adapter carrying this host's LAN address, or that address; and the address."""
  address = lan_address()
  if address is None:
    return None
  for name, addresses in adapter_addresses().items():
    if address in addresses:
      return name, address
  return address, address


def register(subparsers) -> None:
  parser = subparsers.add_parser("init", help="Initialize a kelso root directory")
  parser.add_argument(
    "-y",
    "--yes",
    action="store_true",
    help="Use the default root directory instead of asking for one",
  )
  parser.add_argument(
    "--no-mirror",
    action="store_true",
    help="Skip fetching the default repos; `kelso repo update` gets them later",
  )
  parser.add_argument(
    "--with-phrase",
    action="store_true",
    help="Read an existing recovery phrase from stdin instead of making one: "
    "the first step of restoring a kelso from its backups",
  )
  parser.add_argument(
    "--web",
    action="store_true",
    help="Finish in a browser: a one-time page checks that you wrote the "
    "recovery phrase down and takes the web UI's admin password, then "
    "kelso-ui is started",
  )
  parser.add_argument(
    "--uninstall",
    action="store_true",
    help="Print the commands that remove kelso from this machine completely; "
    "removes nothing itself",
  )
  parser.set_defaults(func=run)


RECOVERING = """\
This kelso uses the recovery phrase you entered, so it can read backups made
under it. Before restoring, point any volume roots that should live on another
disk at it -- replace {root}/volumes/<kind> with a link -- and, if the backups
are where new ones should go too, {root}/backups. Then:

    kelso restore <backups directory>"""


def _read_phrase() -> bytes:
  try:
    entered = input(f"Recovery phrase ({recovery.WORDS} words): ")
  except EOFError:
    raise ValueError("No recovery phrase on stdin; nothing was made") from None
  return recovery.entropy_from_phrase(entered.split())


def _mirror_default_repos(config) -> None:
  from kelso.lib import repo as repo_lib

  remotes = [r for r in config.repos.values() if r.mirrored]
  if not remotes:
    return

  print("")
  ctx = KelsoCtx(config)
  for repo in remotes:
    try:
      result = repo_lib.mirror(repo, ctx)
    except Exception as e:
      logger.warning(
        f"Could not mirror {repo.name} from {repo.describe()}: {e}\n"
        f"  It is still configured. Run `kelso repo update {repo.name}` "
        f"when you can reach GitHub."
      )
      continue
    print(f"Mirrored {repo.name}: {len(result.bundles)} apps at {result.sha[:8]}")


def run(args: argparse.Namespace, _ctx) -> None:
  if args.uninstall:
    return uninstall.run(DEFAULT_ROOT)
  missing = tool_problems()
  if missing:
    raise RuntimeError(
      "kelso needs these working before it can be set up:\n"
      + "\n".join(f"  {f.subject}: {f.message}" for f in missing)
    )
  if args.web and (args.with_phrase or args.no_mirror):
    raise ValueError(
      "--web starts the web UI on a new kelso, so it goes with neither "
      "--with-phrase nor --no-mirror"
    )
  if args.web and shutil.which("openssl") is None:
    raise ValueError(
      "--web serves its page over https, which takes openssl to make a "
      "certificate for. Install openssl, or leave --web off."
    )
  if args.web and not service.has_systemd():
    raise ValueError(
      f"--web starts the web UI, which needs kelsod running as a service. {NO_SYSTEMD}"
    )
  # Before anything is made: a phrase that does not check out stops init here.
  given = _read_phrase() if args.with_phrase else None

  default = Path(os.environ.get("KELSO_ROOT") or DEFAULT_ROOT).expanduser()
  response = "" if args.yes else input(f"Kelso root directory [{default}]: ").strip()
  root = Path(response if response else default).expanduser().resolve()

  if root.exists() and not root.is_dir():
    raise ValueError(f"{root} exists and is not a directory")

  config_path = root / "config.toml"
  if config_path.exists():
    raise ValueError(
      f"config already exists at {config_path}. "
      f"If you want to re-initialize, remove it first."
    )

  (root / "repos" / LOCAL_REPO).mkdir(parents=True, exist_ok=True)
  git.adopt(root / "repos" / LOCAL_REPO)
  (root / CONF_DIR).mkdir(parents=True, exist_ok=True)
  (root / CONF_DIR).chmod(0o700)
  (root / CONF_DIR / "apps").mkdir(parents=True, exist_ok=True)
  (root / CONF_DIR / "apps").chmod(0o700)
  (root / "volumes").mkdir(exist_ok=True)
  (root / "volumes").chmod(0o700)
  for kind in VOLUME_KINDS:
    # A link made before init is where the operator wants this kind to live.
    kind_root = root / "volumes" / kind
    if not kind_root.is_symlink():
      kind_root.mkdir(parents=True, exist_ok=True)
  for name in VAR_DIRS:
    (root / "var" / name).mkdir(parents=True, exist_ok=True)
  (root / "var" / "run").chmod(0o700)
  # Like a volume root: a link made before init is where backups should go.
  backups = root / "backups"
  if not backups.is_symlink():
    backups.mkdir(exist_ok=True)
    backups.chmod(0o700)

  detected = detected_route_address()
  template = CONFIG_TEMPLATE
  if detected:
    template = template.replace(
      '# route_address = "eth0"', f'route_address = "{detected[0]}"'
    )
  config_path.write_text(template)

  # A new root has no secrets, so making its key is all a rekey would do.
  master_key_path = root / CONF_DIR / MASTER_KEYFILE
  entropy = given if given is not None else recovery.new_entropy()
  recovery.write_seed(master_key_path, entropy)

  config = load_config_file(config_path)
  kelso_id = KelsoCtx(config).kelso_id()

  print(f"Initialized kelso {kelso_id} at {root}")
  print(f"  config:      {config_path}")
  if detected:
    route_address, address = detected
    shown = address if route_address == address else f"{route_address} ({address})"
    print(f"  address:     {shown}, detected; edit route_address if it is wrong")
  else:
    print(
      "  address:     not detected; apps with routes will not start until you set "
      "route_address"
    )
  print(f"  conf:        {root / CONF_DIR} (master.key, kelsodb, apps)")
  print(f"  repos:       {root / 'repos'}")
  print(f"  backups:     {root / 'backups'}")
  print(f"  var:         {root / 'var'} ({', '.join(VAR_DIRS)})")
  print("  volumes:")
  for line in volume_root_lines(config):
    print(f"    {line}")
  print(
    "    To keep one of these somewhere else -- bulk on a NAS, say -- replace\n"
    '    its directory with a symlink. See "Volume Storage Locations" in the README,\n'
    "    which covers what to link to on a share that may not be mounted."
  )
  if args.no_mirror:
    print("\nSkipped mirroring the default repos (--no-mirror).")
    print("  Fetch them with `kelso repo update`.")
  else:
    _mirror_default_repos(config)

  print("")
  kelsod_runs = False
  if not service.has_systemd():
    print(NO_SYSTEMD)
  else:
    try:
      install_service(config.kelso_root)
      kelsod_runs = True
    except RuntimeError as e:
      logger.error("%s", e)

  if root not in (r.expanduser().resolve() for r in ROOT_LOCATIONS):
    print(
      f"\nKelso only finds {root} through KELSO_ROOT. Add this to your shell "
      f"profile:\n  export KELSO_ROOT={root}"
    )

  print(f"\nTo change your configuration, edit {config_path}")
  if not args.web:
    print(TUTORIAL)

  # Last, so it is what is on screen when init is done.
  print("")
  if given is not None:
    print(RECOVERING.format(root=root))
  else:
    phrase.show(recovery.phrase(entropy))
    print("`kelso secret recovery-phrase` shows it again.")

  if args.web:
    if not kelsod_runs:
      raise RuntimeError(
        f"kelsod is not running, so the web UI was not set up. Once "
        f"`kelso system service` succeeds:\n{firstrun.BY_HAND}"
      )
    firstrun.run(config, recovery.phrase(entropy))
