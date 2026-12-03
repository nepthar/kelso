import json
import shutil
from dataclasses import replace
from pathlib import Path

import yaml
from filelock import FileLock

from kelso.lib.dev import _port_base
from kelso.lib.kelso import KelsoCtx

BASIC = "net.klso.basic-features"


def _docker_calls(kelso_env) -> list[dict]:
  return [json.loads(line) for line in kelso_env.docker_log.read_text().splitlines()]


def _bundle(kelso_env, app_id: str = BASIC) -> Path:
  return kelso_env.local_repo / f"{app_id}.klso"


def _dev_root(kelso_env) -> Path:
  return kelso_env.root / "var" / "dev"


def _run_dir(kelso_env, app_id: str) -> Path:
  return _dev_root(kelso_env) / "var" / "run" / app_id


def _logtab(kelso_env, app_id: str) -> Path:
  return _dev_root(kelso_env) / "conf" / "apps" / f"{app_id}.logtab"


def _volume(kelso_env, kind: str, app_id: str, name: str) -> Path:
  return _dev_root(kelso_env) / "volumes" / kind / app_id / name


def _dev_compose(kelso_env, app_id: str) -> dict:
  return yaml.safe_load((_run_dir(kelso_env, app_id) / "compose.yml").read_text())


def _host_ports(compose: dict) -> list[int]:
  return [int(p.split(":")[1]) for p in compose["services"]["main"]["ports"]]


def _outside_dev(kelso_env) -> dict[str, bytes | None]:
  """Everything in the real root but var/dev and the fake docker's own files."""
  dev, found = _dev_root(kelso_env), {}
  for path in sorted(kelso_env.root.rglob("*")):
    if dev in (path, *path.parents) or path.name.startswith("docker"):
      continue
    found[str(path)] = path.read_bytes() if path.is_file() else None
  return found


def _write_md_bundle(kelso_env, app_id: str) -> Path:
  bundle = kelso_env.root / f"{app_id}.klso.md"
  bundle.write_text(
    '```toml klso_path="manifest.toml"\n'
    '[app]\nversion = "1"\nnetwork_mode = "open"\n\n'
    '[volumes]\nhello = { kind = "app", src = "bin/hello.sh" }\n\n'
    "[run.main]\n"
    'image   = "alpine:latest"\n'
    'volumes = { hello = "/app/hello.sh" }\n'
    "```\n\n"
    '```bash klso_path="bin/hello.sh:+x"\n'
    'echo "hello"\n'
    "```\n"
  )
  return bundle


def test_dev_start_runs_isolated_with_no_restart_and_live_links(kelso_env):
  source = _bundle(kelso_env, "ports-demo")

  started = kelso_env.run("dev", "start", str(source))
  assert started.returncode == 0, started.stderr
  assert "Dev ports-demo" in started.stdout
  assert "Routes:" in started.stdout
  assert "main:8080 <- http://127.0.0.1:" in started.stdout
  assert "main:80 <- http://127.0.0.1:9000" in started.stdout

  # Nothing leaked into prod var/run, conf/apps, volumes, or kelsodb.
  assert not (kelso_env.run_root / "ports-demo").exists()
  assert not kelso_env.app_logtab("ports-demo").exists()
  assert "ports-demo" not in kelso_env.read_db().get("routes", {})

  compose = _dev_compose(kelso_env, "ports-demo")
  assert compose["name"] == "kelso_dev_ports-demo"
  main = compose["services"]["main"]
  assert main["restart"] == "no"
  assert main["labels"]["kelso.dev"] == "ports-demo"
  assert "kelso.app_id" not in main["labels"]
  assert all(p.startswith("127.0.0.1:") for p in main["ports"])

  # Dev apps appear in `kelso dev ps` and NOT in `kelso ps` or `kelso doctor`.
  dev_ps = kelso_env.run("dev", "ps")
  assert dev_ps.returncode == 0, dev_ps.stderr
  assert "ports-demo" in dev_ps.stdout
  assert "running 1/1" in dev_ps.stdout
  assert str(source.resolve()) in dev_ps.stdout
  assert "ports-demo" not in kelso_env.run("ps").stdout
  assert kelso_env.run("doctor").returncode == 0


def test_dev_coexists_with_a_running_prod_app_of_the_same_id(kelso_env):
  assert kelso_env.start(BASIC, "admin_user=prod-alice").returncode == 0
  source = _bundle(kelso_env, BASIC)

  assert (
    kelso_env.run("dev", "config", str(source), "admin_user=dev-bob").returncode == 0
  )
  started = kelso_env.run("dev", "start", str(source))
  assert started.returncode == 0, started.stderr

  # Prod config and running container are completely untouched.
  assert kelso_env.run("config", BASIC, "admin_user").stdout.strip() == "prod-alice"
  assert BASIC in kelso_env.run("ps").stdout
  assert BASIC in kelso_env.run("dev", "ps").stdout

  # App volumes link straight to the source; managed data is the dev root's.
  volumes = _run_dir(kelso_env, BASIC) / "volumes"
  data = _volume(kelso_env, "data", BASIC, "config")
  assert (volumes / "app" / "bin").readlink() == source.resolve() / "bin"
  frozen = _run_dir(kelso_env, BASIC) / "app_bundle"
  assert [p.name for p in frozen.iterdir()] == ["manifest.toml"]
  assert (volumes / "data" / "config").readlink() == data
  assert data.is_dir()

  # Stopping dev leaves prod running.
  assert kelso_env.run("dev", "stop", BASIC).returncode == 0
  assert "No dev apps running." in kelso_env.run("dev", "ps").stdout
  assert "running" in kelso_env.run("ps").stdout


def test_dev_secrets_are_plain_in_the_logtab_and_printed_as_is(kelso_env):
  source = _bundle(kelso_env, BASIC)
  assert (
    kelso_env.run(
      "dev", "config", str(source), "admin_user=bob", "admin_pass=my-dev-pw"
    ).returncode
    == 0
  )

  logtab = _logtab(kelso_env, BASIC)
  assert '"my-dev-pw"' in logtab.read_text()
  assert kelso_env.run("dev", "config", BASIC, "admin_pass").stdout.strip() == (
    "my-dev-pw"
  )
  listed = kelso_env.run("dev", "config", BASIC).stdout
  assert "my-dev-pw" in listed
  assert str(logtab) in listed

  logtab.write_text(logtab.read_text().replace("my-dev-pw", "edited-pw"))
  assert kelso_env.run("dev", "config", BASIC, "admin_pass").stdout.strip() == (
    "edited-pw"
  )


def test_dev_start_without_tty_refuses_missing_config_with_exit_2(kelso_env):
  source = _bundle(kelso_env, BASIC)
  refused = kelso_env.run("dev", "start", str(source))
  assert refused.returncode == 2
  assert "admin_user" in refused.stderr
  assert f"kelso dev config {source.resolve()} NAME=VALUE" in refused.stderr


def test_dev_start_prompts_for_missing_config_on_tty(kelso_env):
  source = _bundle(kelso_env, BASIC)
  started = kelso_env.run(
    "dev", "start", str(source), input="\nalice\nn\nn\ns\n", tty=True
  )
  assert started.returncode == 0, started.stderr
  assert kelso_env.run("dev", "config", BASIC, "admin_user").stdout.strip() == "alice"


def test_dev_binds_host_volume_to_a_local_path(kelso_env, tmp_path):
  source = _bundle(kelso_env, "host-volumes")
  local_dir = tmp_path / "my-local-photos"
  local_dir.mkdir()

  bound = kelso_env.run("dev", "config", str(source), f"volume.hostvol1={local_dir}")
  assert bound.returncode == 0, bound.stderr

  started = kelso_env.run("dev", "start", str(source))
  assert started.returncode == 0, started.stderr
  link = _run_dir(kelso_env, "host-volumes") / "volumes" / "host" / "hostvol1"
  assert link.readlink() == local_dir.resolve()


def test_dev_host_volume_must_be_a_path_that_exists(kelso_env, tmp_path):
  source = _bundle(kelso_env, "host-volumes")
  missing = tmp_path / "nope"
  refused = kelso_env.run("dev", "config", str(source), f"volume.hostvol1={missing}")
  assert refused.returncode == 1
  assert f"{missing} does not exist" in refused.stderr


def test_dev_start_recreates_a_running_app_and_keeps_its_port(kelso_env):
  source = _bundle(kelso_env, "ports-demo")
  first = kelso_env.run("dev", "start", str(source))
  assert first.returncode == 0, first.stderr
  port_first = _dev_compose(kelso_env, "ports-demo")["services"]["main"]["ports"][0]

  second = kelso_env.run("dev", "start", str(source))
  assert second.returncode == 0, second.stderr
  port_second = _dev_compose(kelso_env, "ports-demo")["services"]["main"]["ports"][0]
  assert port_first == port_second

  compose = [
    c["args"][1:] for c in _docker_calls(kelso_env) if c["args"][0] == "compose"
  ]
  assert compose == [["up", "-d"], ["down"], ["up", "-d"]]


def test_dev_start_keeps_data_of_a_volume_the_manifest_dropped(kelso_env, tmp_path):
  source = tmp_path / "ports-demo.klso"
  shutil.copytree(_bundle(kelso_env, "ports-demo"), source)
  manifest = source / "manifest.toml"
  original = manifest.read_text()
  manifest.write_text(original + '\n[volumes]\nscratch = { kind = "data" }\n')
  assert kelso_env.run("dev", "start", str(source)).returncode == 0
  data = _volume(kelso_env, "data", "ports-demo", "scratch")
  (data / "keep.txt").write_text("kept")

  manifest.write_text(original)
  restarted = kelso_env.run("dev", "start", str(source))
  assert restarted.returncode == 0, restarted.stderr
  assert (data / "keep.txt").read_text() == "kept"
  assert not (_run_dir(kelso_env, "ports-demo") / "volumes" / "data").exists()


def test_dev_start_fg_runs_foreground_and_tears_down(kelso_env):
  source = _bundle(kelso_env, "ports-demo")
  ran = kelso_env.run("dev", "start", "--fg", str(source))
  assert ran.returncode == 0, ran.stderr
  args = [c["args"] for c in _docker_calls(kelso_env)]
  assert ["compose", "up"] in args


def test_dev_start_fails_when_container_is_unhealthy(kelso_env, monkeypatch):
  source = _bundle(kelso_env, "ports-demo")
  docker_says = KelsoCtx.unit_status

  def unhealthy(ctx):
    return {
      app: tuple(replace(unit, status="Up 3 seconds (unhealthy)") for unit in units)
      for app, units in docker_says(ctx).items()
    }

  monkeypatch.setattr(KelsoCtx, "unit_status", unhealthy)

  failed = kelso_env.run("dev", "start", str(source))
  assert failed.returncode == 1
  assert "did not become healthy" in failed.stderr
  assert "kelso dev logs ports-demo" in failed.stderr


def test_dev_markdown_bundle_extracts_into_the_run_dir(kelso_env):
  bundle = _write_md_bundle(kelso_env, "md-demo")
  started = kelso_env.run("dev", "start", str(bundle))
  assert started.returncode == 0, started.stderr
  assert "markdown bundle" in started.stdout
  run_dir = _run_dir(kelso_env, "md-demo")
  link = run_dir / "volumes" / "app" / "hello"
  assert link.readlink() == Path("../../app_bundle/bin/hello.sh")
  assert (run_dir / "app_bundle" / "bin" / "hello.sh").is_file()


def test_dev_start_again_keeps_the_folders_docker_binds(kelso_env):
  """Docker Desktop binds a recreated folder's deleted one; keep them all."""
  bundle = _write_md_bundle(kelso_env, "md-demo")
  bundle.write_text(
    bundle.read_text().replace('network_mode = "open"', 'network_mode = "restrict"')
  )
  assert kelso_env.run("dev", "start", str(bundle)).returncode == 0
  run_dir = _run_dir(kelso_env, "md-demo")
  kept = [
    run_dir,
    run_dir / "kproxy",
    run_dir / "app_bundle",
    run_dir / "app_bundle" / "bin",
  ]
  before = [p.stat().st_ino for p in kept]

  bundle.write_text(bundle.read_text().replace('echo "hello"', 'echo "hi"'))
  again = kelso_env.run("dev", "start", str(bundle))
  assert again.returncode == 0, again.stderr
  assert [p.stat().st_ino for p in kept] == before
  assert (run_dir / "app_bundle" / "bin" / "hello.sh").read_text() == 'echo "hi"\n'


def test_dev_logs_and_clear_lifecycle(kelso_env, tmp_path, capfd):
  source = _bundle(kelso_env, "host-volumes")
  local_dir = tmp_path / "keep-me"
  local_dir.mkdir()
  (local_dir / "precious.txt").write_text("safe")

  assert (
    kelso_env.run(
      "dev", "config", str(source), f"volume.hostvol1={local_dir}"
    ).returncode
    == 0
  )
  assert kelso_env.run("dev", "start", str(source)).returncode == 0

  capfd.readouterr()
  logs = kelso_env.run("dev", "logs", "host-volumes")
  assert logs.returncode == 0, logs.stderr
  assert "hello from main" in capfd.readouterr().out

  refused = kelso_env.run("dev", "clear", "host-volumes")
  assert refused.returncode == 2
  assert "kelso dev stop host-volumes" in refused.stderr

  assert kelso_env.run("dev", "stop", "host-volumes").returncode == 0
  cleared = kelso_env.run("dev", "clear", "host-volumes")
  assert cleared.returncode == 0, cleared.stderr
  assert "Cleared dev state for host-volumes" in cleared.stdout
  assert not _run_dir(kelso_env, "host-volumes").exists()
  assert not _logtab(kelso_env, "host-volumes").exists()
  assert (local_dir / "precious.txt").read_text() == "safe"
  assert "No dev app matching" in kelso_env.run("dev", "logs", "host-volumes").stderr


def test_dev_stop_says_when_nothing_was_running(kelso_env):
  source = _bundle(kelso_env, "ports-demo")
  assert kelso_env.run("dev", "start", str(source)).returncode == 0
  assert kelso_env.run("dev", "stop", "ports-demo").returncode == 0
  again = kelso_env.run("dev", "stop", "ports-demo")
  assert again.returncode == 0
  assert "Dev ports-demo is not running" in again.stdout


def test_dev_refuses_another_bundle_with_the_same_name(kelso_env, tmp_path):
  first = _bundle(kelso_env, "ports-demo")
  second = tmp_path / "other" / "ports-demo.klso"
  shutil.copytree(first, second)

  assert kelso_env.run("dev", "start", str(first)).returncode == 0

  for command in ("start", "config"):
    refused = kelso_env.run("dev", command, str(second))
    assert refused.returncode == 2, command
    assert "belongs to" in refused.stderr
    assert "kelso dev clear ports-demo" in refused.stderr

  assert kelso_env.run("dev", "clear", "ports-demo").returncode == 2
  assert kelso_env.run("dev", "stop", "ports-demo").returncode == 0
  assert kelso_env.run("dev", "clear", "ports-demo").returncode == 0
  assert kelso_env.run("dev", "start", str(second)).returncode == 0


def test_dev_commands_wait_on_the_dev_roots_own_locks(kelso_env):
  source = str(_bundle(kelso_env, "ports-demo"))
  with FileLock(kelso_env.kelso_lockfile_path):
    assert kelso_env.run("dev", "start", source).returncode == 0
  with FileLock(_dev_root(kelso_env) / "var" / "lock" / "kelso.lock"):
    held = kelso_env.run("dev", "start", source)
  assert held.returncode == 1
  assert "Another process has locked kelso" in held.stderr
  assert kelso_env.run("dev", "start", source).returncode == 0


def test_dev_start_never_asks_about_access(kelso_env):
  source = kelso_env.root / "net.test.risky.klso.md"
  source.write_text(
    '```toml klso_path="manifest.toml"\n'
    '[app]\nversion = "1"\nnetwork_mode = "open"\n\n'
    '[run.main]\nimage = "alpine:latest"\ncompose = { privileged = true }\n'
    "```\n"
  )

  started = kelso_env.run("dev", "start", str(source))
  assert started.returncode == 0, started.stderr
  assert "Access Card" not in started.stdout


def test_dev_keeps_everything_under_the_dev_root(kelso_env, tmp_path):
  source = tmp_path / "ports-demo.klso"
  shutil.copytree(_bundle(kelso_env, "ports-demo"), source)
  manifest = source / "manifest.toml"
  manifest.write_text(
    manifest.read_text().replace('"open"', '"watch"')
    + '\n[volumes]\nscratch = { kind = "data" }\n'
  )
  assert kelso_env.run("ps").returncode == 0
  before = _outside_dev(kelso_env)

  for command in (
    ("start", str(source)),
    ("config", "ports-demo", "subdomain=elsewhere"),
    ("ps",),
    ("logs", "ports-demo"),
    ("stop", "ports-demo"),
    ("clear", "ports-demo"),
  ):
    ran = kelso_env.run("dev", *command)
    assert ran.returncode == 0, ran.stderr

  assert _outside_dev(kelso_env) == before


def test_dev_ports_are_clear_of_real_ones_and_stable(kelso_env):
  assert kelso_env.start("ports-demo").returncode == 0
  assert kelso_env.start("routes-demo").returncode == 0
  real = {
    route["host_port"]
    for routes in kelso_env.read_db()["routes"].values()
    for route in routes.values()
  }
  source = str(_bundle(kelso_env, "ports-demo"))

  assert kelso_env.run("dev", "start", source).returncode == 0
  first = _host_ports(_dev_compose(kelso_env, "ports-demo"))
  other = str(_bundle(kelso_env, "routes-demo"))
  assert kelso_env.run("dev", "start", other).returncode == 0
  assert kelso_env.run("dev", "start", source).returncode == 0

  assert _host_ports(_dev_compose(kelso_env, "ports-demo")) == first
  # 9000 is the manifest's own; kelso allocates the other.
  assert first == [43000, 9000]
  assert 43001 in _host_ports(_dev_compose(kelso_env, "routes-demo"))
  assert 41000 in real and not real & {43000, 43001}


def test_dev_port_range_never_meets_the_real_one():
  for real in (1024, 41000, 62000, 64535):
    dev = _port_base(real)
    assert 0 < dev and dev + 1000 <= 65535
    assert dev > real + 1000 or dev + 1000 < real


def test_dev_runs_kproxy_in_its_own_subnet_pool(kelso_env):
  bundle = _write_md_bundle(kelso_env, "md-demo")
  bundle.write_text(
    bundle.read_text().replace('network_mode = "open"', 'network_mode = "restrict"')
  )
  assert kelso_env.run("dev", "start", str(bundle)).returncode == 0
  compose = _dev_compose(kelso_env, "md-demo")
  subnet = compose["networks"]["internal"]["ipam"]["config"][0]["subnet"]
  assert subnet == "10.251.0.0/24"
  assert compose["services"]["kproxy"]["restart"] == "no"

  kelso_env.config.write_text(
    'subnet_pool = "10.251.128.0/17"\n' + kelso_env.config.read_text()
  )
  refused = kelso_env.run("dev", "start", str(bundle))
  assert refused.returncode == 1
  assert "overlaps 10.251.0.0/16" in refused.stderr


def test_dev_and_real_apps_cannot_reach_each_other(kelso_env):
  source = _bundle(kelso_env, "ports-demo")
  assert kelso_env.start("ports-demo").returncode == 0

  # A real app is no dev app, by id or by the bundle it came from.
  by_id = kelso_env.run("dev", "stop", "ports-demo")
  assert by_id.returncode == 1
  assert "No dev app matching 'ports-demo'; `kelso dev ps`" in by_id.stderr
  assert "is not running" in kelso_env.run("dev", "stop", str(source)).stdout
  assert "No dev state" in kelso_env.run("dev", "clear", str(source)).stdout
  assert "No dev apps running." in kelso_env.run("dev", "ps").stdout
  assert "running" in kelso_env.run("ps").stdout
  assert (kelso_env.run_root / "ports-demo" / "compose.yml").is_file()

  # And a dev app is none of the real root's.
  assert kelso_env.run("stop", "ports-demo").returncode == 0
  assert kelso_env.run("dev", "start", str(source)).returncode == 0
  assert "stopped" in kelso_env.run("ps").stdout
  assert kelso_env.run("stop", "ports-demo").returncode == 0
  assert kelso_env.run("rm", "--purge", "--yes", "ports-demo").returncode == 0
  assert "running 1/1" in kelso_env.run("dev", "ps").stdout
  assert _logtab(kelso_env, "ports-demo").is_file()


def test_dev_config_has_no_routes_or_backups_to_set(kelso_env):
  source = _bundle(kelso_env, "ports-demo")
  listed = kelso_env.run("dev", "config", str(source))
  assert listed.returncode == 0, listed.stderr
  assert "Route assignments" not in listed.stdout
  refused = kelso_env.run("dev", "config", "ports-demo", "route.web=none")
  assert refused.returncode == 1
  assert "`kelso dev config ports-demo` lists them" in refused.stderr


def test_a_dev_apps_admin_connection_is_to_the_real_roots_kelsod(kelso_env):
  source = kelso_env.root / "net.test.face.klso.md"
  source.write_text(
    '```toml klso_path="manifest.toml"\n'
    '[app]\nversion = "1"\nnetwork_mode = "open"\n\n'
    '[connections]\nadmin = { kind = "kelso.admin", desc = "its api" }\n\n'
    '[run.main]\nimage = "alpine:latest"\n'
    'env = { KELSO_SOCKET = "${conn.admin.socket}" }\n'
    "```\n"
  )
  started = kelso_env.run("dev", "start", str(source))
  assert started.returncode == 0, started.stderr
  mounts = _dev_compose(kelso_env, "net.test.face")["services"]["main"]["volumes"]
  assert str(kelso_env.root / "var" / "conn") in [m["source"] for m in mounts]
