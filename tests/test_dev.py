import json
import shutil
from pathlib import Path

import yaml
from filelock import FileLock

from kelso.lib.docker import KelsoRunUnitStatus
from kelso.lib.lifecycle import run as updown

BASIC = "net.klso.basic-features"


def _docker_calls(kelso_env) -> list[dict]:
  return [json.loads(line) for line in kelso_env.docker_log.read_text().splitlines()]


def _bundle(kelso_env, app_id: str = BASIC) -> Path:
  return kelso_env.local_repo / f"{app_id}.klso"


def _dev_dir(kelso_env, app_id: str) -> Path:
  return kelso_env.root / "var" / "dev" / app_id


def _dev_compose(kelso_env, app_id: str) -> dict:
  return yaml.safe_load(
    (_dev_dir(kelso_env, app_id) / "run" / "compose.yml").read_text()
  )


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

  # App volumes link straight to the source; managed data sits under data/.
  dev_dir = _dev_dir(kelso_env, BASIC)
  volumes = dev_dir / "run" / "volumes"
  assert (volumes / "app" / "bin").readlink() == source.resolve() / "bin"
  assert (
    volumes / "data" / "config"
  ).readlink() == dev_dir / "data" / "data" / "config"
  assert (dev_dir / "data" / "data" / "config").is_dir()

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

  logtab = _dev_dir(kelso_env, BASIC) / "config.logtab"
  assert '"my-dev-pw"' in logtab.read_text()
  assert kelso_env.run("dev", "config", BASIC, "admin_pass").stdout.strip() == (
    "my-dev-pw"
  )
  assert "my-dev-pw" in kelso_env.run("dev", "config", BASIC).stdout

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
  link = _dev_dir(kelso_env, "host-volumes") / "run" / "volumes" / "host" / "hostvol1"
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
  data = _dev_dir(kelso_env, "ports-demo") / "data" / "data" / "scratch"
  (data / "keep.txt").write_text("kept")

  manifest.write_text(original)
  restarted = kelso_env.run("dev", "start", str(source))
  assert restarted.returncode == 0, restarted.stderr
  assert (data / "keep.txt").read_text() == "kept"
  assert not (_dev_dir(kelso_env, "ports-demo") / "run" / "volumes" / "data").exists()


def test_dev_start_fg_runs_foreground_and_tears_down(kelso_env):
  source = _bundle(kelso_env, "ports-demo")
  ran = kelso_env.run("dev", "start", "--fg", str(source))
  assert ran.returncode == 0, ran.stderr
  args = [c["args"] for c in _docker_calls(kelso_env)]
  assert ["compose", "up"] in args


def test_dev_start_fails_when_container_is_unhealthy(kelso_env, monkeypatch):
  source = _bundle(kelso_env, "ports-demo")
  unhealthy = {
    "ports-demo": (
      KelsoRunUnitStatus(
        "ports-demo",
        "main",
        "cid",
        "ports-demo-main-1",
        "running",
        "Up 3 seconds (unhealthy)",
      ),
    )
  }
  monkeypatch.setattr("kelso.lib.dev.dev_units", lambda: unhealthy)
  monkeypatch.setattr(updown, "SETTLE", 0)

  failed = kelso_env.run("dev", "start", str(source))
  assert failed.returncode == 1
  assert "did not become healthy" in failed.stderr
  assert "kelso dev logs ports-demo" in failed.stderr


def test_dev_markdown_bundle_extracts_into_the_run_dir(kelso_env):
  bundle = _write_md_bundle(kelso_env, "md-demo")
  started = kelso_env.run("dev", "start", str(bundle))
  assert started.returncode == 0, started.stderr
  assert "markdown bundle" in started.stdout
  run_dir = _dev_dir(kelso_env, "md-demo") / "run"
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
  run_dir = _dev_dir(kelso_env, "md-demo") / "run"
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
  assert not _dev_dir(kelso_env, "host-volumes").exists()
  assert (local_dir / "precious.txt").read_text() == "safe"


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


def test_dev_commands_fail_at_once_while_another_holds_the_lock(kelso_env):
  source = str(_bundle(kelso_env, "ports-demo"))
  with FileLock(kelso_env.root / "var" / "lock" / "dev.lock"):
    held = kelso_env.run("dev", "start", source)
  assert held.returncode == 1
  assert "Another `kelso dev` command is running" in held.stderr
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
