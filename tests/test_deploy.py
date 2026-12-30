import json
import subprocess
from types import SimpleNamespace

import pytest

import kelso.cli.deploy
import kelso.cli.remote
from kelso.lib.configflow import (
  ConfigField,
  ConfigRequest,
  request_from_view,
)
from kelso.lib.views import config_request_view

APP = "dep-app"
ROOT = "/srv/kelso"


@pytest.fixture
def remote(kelso_env, monkeypatch):
  box = SimpleNamespace(
    calls=[],
    cwds=[],
    inputs=[],
    source="",
    fields=[],
    version=kelso.VERSION,
    diff_code=0,
  )

  def run(argv, **kwargs):
    if argv[0] == "ssh":
      argv = [*argv[:-1], argv[-1].removeprefix("PATH=~/.local/bin:$PATH; ")]
    box.calls.append(argv)
    box.cwds.append(kwargs.get("cwd"))
    box.inputs.append(kwargs.get("input"))
    code, out = 0, ""
    if argv[-1] == "kelso --version && kelso root":
      out = f"kelso {box.version}\n{ROOT}\n"
    elif argv[-1] == f"kelso status {APP} --json":
      loaded = {"app": APP, "loaded": True, "bundle": box.source, "repo": None}
      code, out = (0, json.dumps(loaded)) if box.source else (1, "")
    elif argv[-1] == f"kelso diff {APP}":
      code = box.diff_code
    elif argv[-1].endswith("--json"):
      request = ConfigRequest(APP, tuple(box.fields))
      out = json.dumps(config_request_view(request))
    return subprocess.CompletedProcess(argv, code, out, "")

  for module in (kelso.cli.deploy, kelso.cli.remote):
    monkeypatch.setattr(module, "subprocess", SimpleNamespace(run=run))
  bundle = kelso_env.root / f"{APP}.klso"
  bundle.mkdir()
  (bundle / "manifest.toml").write_text(
    '[app]\nversion = "1.0"\nnetwork_mode = "open"\n\n[run.main]\nimage = "alpine"\n\n'
    '[volumes.src]\nkind = "app"\n\n[volumes.conf]\nkind = "app"\nsrc = "etc/app.toml"\n'
  )
  (bundle / "src").mkdir()
  (bundle / "etc").mkdir()
  (bundle / "etc" / "app.toml").touch()
  (bundle / "node_modules").mkdir()
  box.bundle = bundle
  return box


def test_first_deploy_copies_then_loads_and_starts(kelso_env, remote):
  done = kelso_env.run("deploy", str(remote.bundle), "box")
  assert done.returncode == 0, done.stderr
  dest = f"{ROOT}/repos/local/{APP}.klso"
  assert remote.calls[2][-1] == f"rm -rf {dest}"
  rsync = remote.calls[3]
  assert rsync[0] == "rsync" and "--delete" not in rsync
  assert rsync[-5:] == [
    "--relative",
    "manifest.toml",
    "src",
    "etc/app.toml",
    f"box:{dest}/",
  ]
  assert remote.cwds[3] == remote.bundle
  assert remote.calls[1][-1] == f"kelso status {APP} --json"
  assert remote.calls[4][-1] == f"kelso config {APP}@local --json"
  assert remote.calls[5][-1] == f"kelso start {APP}@local --human-yes --wait"
  assert len(remote.calls) == 6


NEEDS = [
  ConfigField("admin_pass", secret=True, desc="Password for the admin"),
  ConfigField("volume.media", desc="Where the media is", choices=("media", "nas")),
]


@pytest.mark.parametrize("tty", [False, True])
@pytest.mark.parametrize("updating,diff_code", [(False, 0), (True, 0), (True, 1)])
def test_deploy_lists_missing_settings_and_waits_for_redeploy(
  kelso_env, remote, tty, updating, diff_code
):
  remote.diff_code = diff_code
  if updating:
    remote.source = f"{ROOT}/repos/local/{APP}.klso"
  remote.fields = NEEDS
  done = kelso_env.run("deploy", str(remote.bundle), "box", tty=tty)
  assert done.returncode == 1
  action = "updated" if updating else "started"
  assert f"{APP} was copied to box but not {action}" in done.stderr
  assert "admin_pass (secret): Password for the admin" in done.stderr
  assert "volume.media: Where the media is One of: media, nas." in done.stderr
  assert f"kelso config {APP}@local --edit --host box" in done.stderr
  assert f"kelso config {APP}@local NAME=VALUE --host box" in done.stderr
  retry_action = "update" if updating else "start"
  assert done.stderr.rstrip().endswith(f"Once addressed, redeploy to {retry_action}.")
  expected = [f"kelso config {APP}@local --json"]
  if updating:
    expected.append(f"kelso diff {APP}")
    assert "-t" not in remote.calls[-1]
  assert [c[-1] for c in remote.calls[4:]] == expected

  saved = kelso_env.run("config", f"{APP}@local", "volume.media=nas", "--host", "box")
  assert saved.returncode == 0
  assert remote.calls[-1][-1] == f"kelso config {APP}@local volume.media=nas"
  remote.fields = []
  retry = kelso_env.run("deploy", str(remote.bundle), "box", tty=tty)
  assert retry.returncode == 0, retry.stderr
  assert ("-t" in remote.calls[-1]) == tty
  assert remote.calls[-1][-1] == (
    f"kelso update {APP} --start"
    if updating
    else f"kelso start {APP}@local --human-yes --wait"
  )


def test_config_can_fill_in_a_copied_bundle_before_first_start(kelso_env, remote):
  bundle = remote.bundle.rename(kelso_env.local_repo / remote.bundle.name)
  with (bundle / "manifest.toml").open("a") as manifest:
    manifest.write('\n[config]\ncity = { desc = "City to display" }\n')

  def missing():
    asked = kelso_env.run("config", f"{APP}@local", "--json")
    assert asked.returncode == 0, asked.stderr
    return json.loads(asked.stdout)["missing"]

  assert missing() == ["city"]
  for target in (APP, f"{APP}@local"):
    listed = kelso_env.run("config", target)
    assert listed.returncode == 0, listed.stderr
    assert "city" in listed.stdout
    assert not (kelso_env.root / f"conf/apps/{APP}.logtab").exists()
  saved = kelso_env.run("config", f"{APP}@local", "city=Denver")
  assert saved.returncode == 0, saved.stderr
  assert missing() == []


def test_config_host_runs_the_same_command_on_the_host(kelso_env, remote):
  done = kelso_env.run("config", APP, "route.main=web", "db_pass=-", "--host", "box")
  assert done.returncode == 0, done.stderr
  assert remote.calls == [
    [
      "ssh",
      "-o",
      "BatchMode=yes",
      "box",
      f"kelso config {APP} route.main=web db_pass=-",
    ]
  ]
  edit = kelso_env.run("config", APP, "--edit", "--host", "box", tty=True)
  assert edit.returncode == 0, edit.stderr
  assert remote.calls[-1][3] == "-t"
  assert remote.calls[-1][-1].endswith(f"kelso config {APP} --edit")


@pytest.mark.parametrize("approval", [[], ["--human-yes"]])
def test_deploy_to_a_loaded_app_updates_it(kelso_env, remote, approval):
  remote.source = f"{ROOT}/repos/local/{APP}.klso"
  done = kelso_env.run("deploy", str(remote.bundle), "box", "--no-backup", *approval)
  assert done.returncode == 0, done.stderr
  assert remote.calls[3][0] == "rsync"
  assert remote.calls[5][-1].split() == [
    "kelso",
    "update",
    APP,
    "--start",
    *approval,
    "--no-backup",
  ]


def test_deploy_refuses_a_volume_whose_files_are_missing(kelso_env, remote):
  (remote.bundle / "src").rmdir()
  done = kelso_env.run("deploy", str(remote.bundle), "box")
  assert done.returncode == 2
  assert "[volumes.src] names src" in done.stderr
  assert remote.calls == []


def test_deploy_refuses_a_host_on_an_older_release(kelso_env, remote):
  remote.version = "0.0.1 (abc1234)"
  done = kelso_env.run("deploy", str(remote.bundle), "box")
  assert done.returncode == 2
  assert "box runs kelso 0.0.1 (abc1234), older than" in done.stderr
  assert "kelso agent-help upgrade" in done.stderr
  assert not any(argv[0] == "rsync" for argv in remote.calls)


def test_deploy_goes_ahead_to_a_host_on_a_newer_release(kelso_env, remote):
  remote.version = "99.0.0"
  assert kelso_env.run("deploy", str(remote.bundle), "box").returncode == 0


def test_deploy_refuses_an_app_loaded_from_elsewhere(kelso_env, remote):
  remote.source = f"{ROOT}/repos/demos/{APP}.klso"
  done = kelso_env.run("deploy", str(remote.bundle), "box")
  assert done.returncode == 2
  assert f"box already has {APP} loaded from {remote.source}" in done.stderr
  assert len(remote.calls) == 2


def test_config_speaks_requests_and_responses_as_json(kelso_env):
  asked = kelso_env.run("config", "ports-demo", "--json")
  assert asked.returncode == 0, asked.stderr
  request = request_from_view(json.loads(asked.stdout))
  assert request.field("subdomain") is not None
  assert not (kelso_env.root / "conf/apps/ports-demo.logtab").exists()

  answer = json.dumps({"values": {"subdomain": "elsewhere"}})
  done = kelso_env.run("config", "ports-demo", "--json-response", input=answer)
  assert done.returncode == 0, done.stderr
  assert done.stdout == "Set subdomain\nAll required config is set\n"

  needs = kelso_env.run(
    "config", "basic-features", "--json-response", input='{"values": {}}'
  )
  assert needs.stdout == "No changes\nStill needs: admin_user\n"
  got = kelso_env.run("config", "ports-demo", "subdomain")
  assert got.stdout.strip() == "elsewhere"


def test_status_says_what_an_app_name_resolves_to(kelso_env):
  assert kelso_env.run("status", "upd-app").returncode == 1
  local = kelso_env.local_repo / "net.local.upd-app.klso"
  other = kelso_env.root / "more" / "net.more.upd-app.klso"
  for bundle in (local, other):
    bundle.mkdir(parents=True)
    (bundle / "manifest.toml").write_text(
      '[app]\nversion = "1.0"\nnetwork_mode = "open"\n\n[run.main]\nimage = "alpine"\n'
    )
  assert kelso_env.run("load", str(other)).returncode == 0

  shared = kelso_env.run("status", "upd-app")
  assert shared.returncode == 1
  assert "net.local.upd-app (repo local), net.more.upd-app (loaded)" in shared.stderr

  loaded = kelso_env.run("status", "net.more.upd-app")
  assert loaded.returncode == 0, loaded.stderr
  assert f"loaded from {other.resolve()}" in loaded.stdout
  by_repo = kelso_env.run("status", "upd-app@local")
  assert f"not loaded; `kelso start` loads it from {local} (repo local)" in (
    by_repo.stdout
  )
  as_json = kelso_env.run("status", "upd-app@local", "--json")
  resolved = json.loads(as_json.stdout)
  access = resolved.pop("access")
  assert resolved == {
    "app": "net.local.upd-app",
    "loaded": False,
    "bundle": str(local),
    "repo": "local",
    "dev": None,
    "status": None,
    "lists": [],
  }
  assert {p["category"] for p in access} == {"Host access", "Outbound", "Inbound"}


@pytest.mark.parametrize(
  ("target", "says"),
  [
    ("/nowhere/python3", "{link} is a link to /nowhere/python3, which is not there"),
    ("secret", "{link} links to {target}, outside the bundle. Remove the link"),
    ("unreadable", "kelso cannot read {link}: Permission denied. Make it readable"),
  ],
)
def test_loading_a_bundle_with_a_link_it_cannot_copy_says_which(
  kelso_env, remote, target, says
):
  if target == "secret":
    target = kelso_env.root / "host-secret"
    target.write_text("host secret")
  link = remote.bundle / "src" / "python3"
  if target == "unreadable":
    link.mkdir(mode=0)
  else:
    link.symlink_to(target)
  loaded = kelso_env.run("load", str(remote.bundle))
  if target == "unreadable":
    link.chmod(0o755)
  assert loaded.returncode != 0
  assert says.format(link=link, target=target) in loaded.stderr
  assert "Traceback" not in loaded.stderr
  assert not (kelso_env.run_root / APP).exists()
