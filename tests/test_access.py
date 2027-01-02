import tomllib
from pathlib import Path

from kelso.lib.access import access_card, format_access_card
from kelso.lib.apps import AppID
from kelso.lib.spec import AppSpec


def _spec(tmp_path: Path, toml: str) -> AppSpec:
  path = tmp_path / "manifest.toml"
  path.write_text(toml)
  return AppSpec.from_file(path, AppID("net.test.sample"))


def _rows(spec: AppSpec) -> list[tuple[str, str, str]]:
  return [(p.level, p.category, p.summary) for p in access_card(spec)]


def test_a_restricted_app_lists_only_what_it_can_reach(tmp_path):
  spec = _spec(
    tmp_path,
    """\
[app]
version = "1.0"
network_mode = "restrict"

[config]
ag_host = { desc = "AdGuard address" }
token = { secret = true, default = "auto" }

[volumes]
state = { kind = "data" }

[connections]
adguard = { kind = "http", address = "${ag_host}" }
updates = { kind = "web", hosts = ["api.example.com"] }

[commands]
ping = { cmd = "true", run_unit = "main" }

[cron]
nightly = { schedule = "0 3 * * *", command = "ping" }

[run.main]
image = "python:3.12"
volumes = { state = "/data" }
routes = { main = { port = "8099" } }
compose = { pids_limit = 256, cap_drop = ["ALL"] }
""",
  )

  assert _rows(spec) == [
    ("info", "Host access", "none"),
    ("info", "Outbound", "restrict — listed destinations only"),
    ("info", "Inbound", "main: route through kelso"),
  ]
  outbound = access_card(spec)[1]
  assert outbound.details == ("adguard: ${ag_host}", "updates: api.example.com")


def test_items_sort_by_level_and_keep_category_order_within_one(tmp_path):
  spec = _spec(
    tmp_path,
    """\
[app]
version = "1.0"
network_mode = "open"

[volumes]
media = { kind = "host", readonly = true }
drop = { kind = "host" }

[connections]
docker = { kind = "docker.admin" }

[run.main]
image = "alpine"
volumes = { media = "/media", drop = "/drop" }
routes = { admin = { port = "8443", scheme = "https", admin = true } }
ports = { stun = { port = "3478:3478/udp" }, sync = { port = "8384" } }
compose = { privileged = true }
""",
  )

  assert _rows(spec) == [
    ("danger", "Host access", "docker → the docker daemon: full control of the host"),
    (
      "danger",
      "Host access",
      "main: privileged = true (docker option kelso doesn't check)",
    ),
    ("caution", "Host access", "drop: not bound yet (read/write)"),
    ("caution", "Outbound", "open — reaches any internet or LAN host, unlogged"),
    ("caution", "Inbound", "stun: main:3478/udp on host port 3478"),
    ("caution", "Inbound", "sync: main:8384/tcp"),
    ("info", "Host access", "media: not bound yet (read-only)"),
    ("info", "Inbound", "admin: route through kelso, admin"),
  ]


def test_host_networking_is_danger_both_ways(tmp_path):
  spec = _spec(
    tmp_path,
    """\
[app]
version = "1.0"
network_mode = "host"

[run.main]
image = "alpine"
""",
  )

  assert _rows(spec)[:2] == [
    ("danger", "Outbound", "host — shares the host's network and ports"),
    ("danger", "Inbound", "any port on the host (host network)"),
  ]


def test_an_address_the_app_chose_is_its_own_danger_item(tmp_path):
  spec = _spec(
    tmp_path,
    """\
[app]
version = "1.0"
network_mode = "restrict"

[connections]
lan = { kind = "http", address = "192.168.1.1:80" }

[run.main]
image = "alpine"
""",
  )

  assert _rows(spec) == [
    ("danger", "Outbound", "lan: 192.168.1.1:80 (chosen by app)"),
    ("info", "Host access", "none"),
    ("info", "Outbound", "restrict — listed destinations only"),
    ("info", "Inbound", "none"),
  ]


def test_format_access_card_and_status_bundle(kelso_env, tmp_path):
  bundle = tmp_path / "net.test.card.klso.md"
  bundle.write_text(
    """\
# Card test

```toml klso_path="manifest.toml"
[app]
version = "0.1"
network_mode = "restrict"

[run.main]
image = "alpine:3.20"
routes = { main = { port = "8080" } }
```
"""
  )

  shown = kelso_env.run("status", str(bundle), "--all")
  assert shown.returncode == 0, shown.stderr
  assert "Access Card" in shown.stdout
  assert "[info]  Outbound     restrict — no outbound network access" in shown.stdout
  assert "[info]  Host access  none" in shown.stdout

  card = format_access_card(
    access_card(
      _spec(
        tmp_path,
        '[app]\nversion = "1"\nnetwork_mode = "open"\n[run.main]\nimage = "a"\n',
      )
    )
  )
  assert card.splitlines() == [
    "Access Card",
    "  [caution]  Outbound     open — reaches any internet or LAN host, unlogged",
    "  [info]     Host access  none",
    "  [info]     Inbound      none",
  ]


def test_the_card_reads_the_operators_saved_settings(kelso_env, tmp_path):
  bundle = tmp_path / "net.test.saved.klso.md"
  bundle.write_text(
    """\
# Saved

```toml klso_path="manifest.toml"
[app]
version = "0.1"
network_mode = "open"

[volumes]
media = { kind = "host", readonly = true }

[run.main]
image = "alpine:3.20"
volumes = { media = "/media" }
```
"""
  )
  assert kelso_env.run("load", str(bundle)).returncode == 0
  assert kelso_env.run("config", "net.test.saved", "network.mode=watch").returncode == 0

  shown = kelso_env.run("status", "net.test.saved", "--all")
  assert shown.returncode == 0, shown.stderr
  assert (
    "watch — reaches anything; kelso logs every host (set by you; manifest: open)"
    in (shown.stdout)
  )


def test_status_lists_ports_once_with_the_host_port_kelso_picked(kelso_env, tmp_path):
  bundle = tmp_path / "net.test.picked.klso.md"
  bundle.write_text(
    """\
# Picked

```toml klso_path="manifest.toml"
[app]
version = "0.1"
network_mode = "open"

[run.main]
image = "alpine:3.20"
ports = { sync = { port = "8384" } }
```
"""
  )
  assert kelso_env.run("load", str(bundle)).returncode == 0
  db = kelso_env.ctx().kelso_db
  picked = db.list_ports("net.test.picked")["sync"]["host_port"]

  shown = kelso_env.run("status", "net.test.picked", "--all")
  assert shown.returncode == 0, shown.stderr
  assert f"sync: main:8384/tcp on host port {picked}" in shown.stdout
  assert "Ports:" not in shown.stdout
  assert "Access Card" not in kelso_env.run("status", "net.test.picked").stdout


def test_status_all_needs_an_app(kelso_env):
  shown = kelso_env.run("status", "--all")
  assert shown.returncode != 0
  assert "--all needs an APP" in shown.stderr


def test_every_source_names_a_key_the_manifest_has(tmp_path):
  restrict = """\
[app]
version = "1.0"
network_mode = "restrict"

[volumes]
media = { kind = "host" }

[connections]
admin = { kind = "kelso.admin" }
lan = { kind = "http", address = "192.168.1.1:80" }

[run.main]
image = "alpine"
volumes = { media = "/media" }
connections = ["admin"]
compose = { privileged = true }
ports = { dns = { port = "53/udp" } }
"""
  host = '[app]\nversion = "1.0"\nnetwork_mode = "host"\n[run.main]\nimage = "alpine"\n'
  found = set()
  for text in (restrict, host):
    manifest = tomllib.loads(text)
    for item in access_card(_spec(tmp_path, text)):
      at = manifest
      for key in item.source:
        at = at[key]
      found.add(item.source)
  assert found == {
    (),
    ("app", "network_mode"),
    ("volumes", "media"),
    ("connections", "admin"),
    ("connections", "lan"),
    ("run", "main", "compose", "privileged"),
    ("run", "main", "ports", "dns"),
  }


def test_a_route_view_names_the_parts_of_sign_in_it_declares():
  from kelso.lib.manifest import SignInEntry, sign_in_of
  from kelso.lib.views import _sign_in_parts

  def parts(**entry):
    return _sign_in_parts(sign_in_of(SignInEntry(**entry)))

  assert _sign_in_parts(None) == []
  assert parts(user_header="X-User") == ["web"]
  # Immich's shape: paths past the gateway, and no sign-in through it.
  assert parts(open_paths=["/api/"], login_paths=["/api/auth/login"]) == [
    "login_paths",
    "open_paths",
  ]
  everything = parts(
    user_header="X-User",
    open_paths=["/public"],
    login_paths=["/login"],
    check={"path": "/me", "headers": ["X-Token"]},
  )
  assert everything == ["web", "client", "login_paths", "open_paths"]
