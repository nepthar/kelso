import json
import shutil
from pathlib import Path

import yaml

from kelso.lib.docker import KelsoRunUnitStatus
from kelso.lib.lifecycle import updown

BASIC = "net.klso.basic-features"


def _docker_calls(kelso_env) -> list[dict]:
  return [json.loads(line) for line in kelso_env.docker_log.read_text().splitlines()]


def _bundle(kelso_env, app_id: str = BASIC) -> Path:
  return kelso_env.local_repo / f"{app_id}.klso"


def _dev_compose(kelso_env, app_id: str) -> dict:
  return yaml.safe_load(
    (kelso_env.root / "var" / "dev" / app_id / "compose.yml").read_text()
  )


def _write_md_bundle(kelso_env, app_id: str) -> Path:
  bundle = kelso_env.root / f"{app_id}.klso.md"
  bundle.write_text(
    '```toml klso_path="manifest.toml"\n'
    '[app]\nversion = "1"\n\n'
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
  assert "main:8080 <- http://localhost:" in started.stdout
  assert "main:80 <- http://localhost:9000" in started.stdout

  # Nothing leaked into prod var/run, conf/apps, volumes, or kelsodb.
  assert not (kelso_env.run_root / "ports-demo").exists()
  assert not kelso_env.app_logtab("ports-demo").exists()
  assert "ports-demo" not in kelso_env.read_db().get("routes", {})

  compose = _dev_compose(kelso_env, "ports-demo")
  assert compose["name"] == "kelso_dev_ports-demo"
  main = compose["services"]["main"]
  assert main["restart"] == "no"
  assert main["labels"]["kelso.dev"] == "true"
  assert main["labels"]["kelso.dev_source"] == str(source.resolve())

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

  # Live app volume points directly at source; dev data dir sits under var/dev.
  dev_dir = kelso_env.root / "var" / "dev" / BASIC
  assert (dev_dir / "volumes" / "app" / "bin").readlink() == source.resolve() / "bin"
  assert (dev_dir / "volumes" / "data" / "config").is_dir()
  assert not (dev_dir / "volumes" / "data" / "config").is_symlink()

  # Stopping dev leaves prod running.
  assert kelso_env.run("dev", "stop", BASIC).returncode == 0
  assert "No dev apps running." in kelso_env.run("dev", "ps").stdout
  assert "running" in kelso_env.run("ps").stdout


def test_dev_stores_secrets_as_plain_secret_wrapper_in_logtab(kelso_env):
  source = _bundle(kelso_env, BASIC)
  assert (
    kelso_env.run(
      "dev", "config", str(source), "admin_user=bob", "admin_pass=my-dev-pw"
    ).returncode
    == 0
  )

  logtab_text = (kelso_env.root / "var" / "dev" / BASIC / "config.logtab").read_text()
  assert '"secret(my-dev-pw)"' in logtab_text

  got = kelso_env.run("dev", "config", BASIC, "admin_pass")
  assert got.stdout.strip() == "secret(my-dev-pw)"

  listed = kelso_env.run("dev", "config", BASIC)
  assert "secret(my-dev-pw)" in listed.stdout

  # Editing the logtab value directly works too.
  logtab = kelso_env.root / "var" / "dev" / BASIC / "config.logtab"
  logtab.write_text(logtab_text.replace("secret(my-dev-pw)", "secret(edited-pw)"))
  assert kelso_env.run("dev", "config", BASIC, "admin_pass").stdout.strip() == (
    "secret(edited-pw)"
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


def test_dev_binds_host_volume_to_any_local_path_or_tag(kelso_env, tmp_path):
  source = _bundle(kelso_env, "host-volumes")
  local_dir = tmp_path / "my-local-photos"
  local_dir.mkdir()

  bound = kelso_env.run("dev", "config", str(source), f"volume.hostvol1={local_dir}")
  assert bound.returncode == 0, bound.stderr

  started = kelso_env.run("dev", "start", str(source))
  assert started.returncode == 0, started.stderr
  link = (
    kelso_env.root / "var" / "dev" / "host-volumes" / "volumes" / "host" / "hostvol1"
  )
  assert link.readlink() == local_dir.resolve()


def test_dev_start_restarts_cleanly_and_keeps_allocated_port(kelso_env):
  source = _bundle(kelso_env, "ports-demo")
  first = kelso_env.run("dev", "start", str(source))
  assert first.returncode == 0, first.stderr
  port_first = _dev_compose(kelso_env, "ports-demo")["services"]["main"]["ports"][0]

  second = kelso_env.run("dev", "start", str(source))
  assert second.returncode == 0, second.stderr
  port_second = _dev_compose(kelso_env, "ports-demo")["services"]["main"]["ports"][0]
  assert port_first == port_second


def test_dev_start_fg_runs_foreground_and_tears_down(kelso_env):
  source = _bundle(kelso_env, "ports-demo")
  ran = kelso_env.run("dev", "start", "--fg", str(source))
  assert ran.returncode == 0, ran.stderr
  args = [c["args"] for c in _docker_calls(kelso_env)]
  assert ["compose", "up"] in args
  assert ["compose", "down"] in args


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
        dev_source=str(source.resolve()),
      ),
    )
  }
  monkeypatch.setattr(
    "kelso.lib.lifecycle.dev.load_dev_run_unit_status", lambda: unhealthy
  )
  monkeypatch.setattr(updown, "SETTLE", 0)

  failed = kelso_env.run("dev", "start", str(source))
  assert failed.returncode == 1
  assert "did not become healthy" in failed.stderr
  assert "kelso dev logs ports-demo" in failed.stderr


def test_dev_markdown_bundle_extracts_into_dev_dir(kelso_env):
  bundle = _write_md_bundle(kelso_env, "md-demo")
  started = kelso_env.run("dev", "start", str(bundle))
  assert started.returncode == 0, started.stderr
  assert "markdown bundle" in started.stdout
  link = kelso_env.root / "var" / "dev" / "md-demo" / "volumes" / "app" / "hello"
  assert link.readlink() == Path("../../app_bundle/bin/hello.sh")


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

  # Clear refuses while running.
  refused = kelso_env.run("dev", "clear", "host-volumes")
  assert refused.returncode == 2
  assert "kelso dev stop host-volumes" in refused.stderr

  assert kelso_env.run("dev", "stop", "host-volumes").returncode == 0
  cleared = kelso_env.run("dev", "clear", "host-volumes")
  assert cleared.returncode == 0, cleared.stderr
  assert not (kelso_env.root / "var" / "dev" / "host-volumes").exists()
  # Host volume target was never touched.
  assert (local_dir / "precious.txt").read_text() == "safe"


def test_dev_start_refuses_another_bundle_with_the_same_name(kelso_env, tmp_path):
  first = _bundle(kelso_env, "ports-demo")
  second = tmp_path / "other" / "ports-demo.klso"
  shutil.copytree(first, second)

  assert kelso_env.run("dev", "start", str(first)).returncode == 0

  # While running: refused with `kelso dev stop`.
  running = kelso_env.run("dev", "start", str(second))
  assert running.returncode == 2
  assert "already running" in running.stderr
  assert "kelso dev stop ports-demo" in running.stderr

  # Once stopped, dev state still belongs to the first path until cleared.
  assert kelso_env.run("dev", "stop", "ports-demo").returncode == 0
  stopped = kelso_env.run("dev", "start", str(second))
  assert stopped.returncode == 2
  assert "belongs to" in stopped.stderr
  assert "kelso dev clear ports-demo" in stopped.stderr

  assert kelso_env.run("dev", "clear", "ports-demo").returncode == 0
  assert kelso_env.run("dev", "start", str(second)).returncode == 0
