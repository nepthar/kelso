import argparse
import logging
import os
import shutil
import socket
from pathlib import Path

import kelso
from kelso.cli import firstrun, phrase
from kelso.cli.service import NO_SYSTEMD, install_service
from kelso.lib import git, recovery, service
from kelso.lib.config import (
  CONF_DIR,
  MASTER_KEYFILE,
  ROOT_LOCATIONS,
  VAR_DIRS,
  VOLUME_KINDS,
  load_config,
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

STAPLES_REPO = "github://nepthar/kelso/apps"

CONFIG_TEMPLATE = f"""\
# Kelso configuration. Paths are relative to this file unless absolute.

port_base = 41000

# The pool each restricted app's private /24 network comes from
# subnet_pool = "10.250.0.0/16"

# Allow `kelso load --dev`, for a workstation where apps are written
# dev_mode = true

# Where apps are published: an IP address of this host, or adapters such as
# "eth0" or "eth0,wlan0". Apps with routes do not start without it
# route_address = "eth0"

# Address used to generate links you click on, if different from route_address
# link_address = "10.0.0.5"

# The gateway provider new routes are assigned to. Defaults to "none"
# default_gateway_provider = "web"

# This is the default set of apps that ship with kelso
[repo.staples]
url = "{STAPLES_REPO}"

# A folder of apps you are writing
# [repo.dev]
# path = "~/code/bundles"

# Nightly backups into backups/. Remove `schedule` to turn them off
[backup]
schedule = "0 3 * * *"
# require_mount = false
# keep          = {{ daily = 3, weekly = 2, monthly = 1, manual = 5 }}

# How kelsod runs; restart it after a change. `port` serves the admin API over
# TCP, with no authentication
# [kelsod]
# port              = 9800
# host              = "127.0.0.1"
# sign_in_port      = 9801
# startup_jobs      = "on_startup"
# startup_run_level = 7

# Gateway providers publish app routes. Store a secret with
# `kelso secret set <name>`, then check with `kelso route check <tag>`
#
# [gateway_provider.web]
# kind   = "nginx_proxy_manager"
# domain = "example.com"
# [gateway_provider.web.args]
# endpoint        = "http://npm-host:81"
# email           = "admin@example.com"
# password_secret = "gateway_provider.web.password"
#
# [gateway_provider.tunnel]
# kind   = "pangolin"
# domain = "example.com"
# [gateway_provider.tunnel.args]
# endpoint       = "https://pangolin-host:3003"
# org_id         = "my-org"
# site           = "substantial-atractaspis-branchi"
# api_key_secret = "gateway_provider.tunnel.api_key"
#
# [gateway_provider.cf]
# kind   = "cloudflare_tunnel"
# domain = "example.com"
# [gateway_provider.cf.args]
# account_id       = "0123456789abcdef0123456789abcdef"
# tunnel_id        = "8a7b6c5d-4e3f-2a1b-0c9d-8e7f6a5b4c3d"
# api_token_secret = "gateway_provider.cf.api_token"

# Host folders apps can bind, by tag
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


UNINSTALL = """\
To remove kelso from this machine completely, run these. Nothing has been
removed yet.

  kelso down
  sudo systemctl disable --now {unit}
  sudo rm {unit_path}
  sudo rm -rf {root}
  uv tool uninstall kelso

`kelso down` stops every app. The fourth command deletes all of kelso's data:
every app's volumes and config, the recovery phrase, and the backups in
{root}/backups unless that is a link to another disk. `sudo`, because
containers write volume files as root. A backup you keep can only be read with
the recovery phrase: `kelso secret recovery-phrase` shows it, so save it first.

Docker, uv and the images docker pulled stay; `docker image prune -a` removes
the images."""


def _uninstall() -> None:
  config = load_config()
  root = config.kelso_root if config else DEFAULT_ROOT.expanduser()
  print(
    UNINSTALL.format(unit=service.UNIT_NAME, unit_path=service.UNIT_PATH, root=root)
  )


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
    return _uninstall()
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
  # Kelso's apps, at the tag or branch kelso itself was installed from.
  at = f"@{kelso.INSTALLED_REF}" if kelso.INSTALLED_REF else ""
  template = CONFIG_TEMPLATE.replace(STAPLES_REPO, STAPLES_REPO + at)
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
    print(TUTORIAL.replace(DEMO_REPO, DEMO_REPO + at))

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
