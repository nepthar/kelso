import json

import pytest

from kelso.lib import kproxy
from kelso.lib.net import domain_rows
from kelso.lib.run_layout import AssignedPort
from kelso.lib.shell import shell_command
from tests.conftest import spec_of
from tests.test_restricted import RESTRICTED, _write

APP = "restricted-demo"


def _rules(kelso_env) -> str:
  return (kelso_env.run_root / APP / "kproxy" / "rules.txt").read_text()


def _kproxy_answers(kelso_env, answers: dict) -> None:
  path = kelso_env.docker_state.with_name("fake-kproxy.json")
  path.write_text(json.dumps({APP: answers}))


def _admin_calls(kelso_env) -> list[list[str]]:
  calls = kelso_env.docker_calls()
  return [c[8:] for c in calls if c[:4] == ["compose", "exec", "-T", "kproxy"]]


def test_rules_json_is_the_rules_file_in_long_form():
  text = kproxy.rules_text(
    ["tmdb.org"],
    {"nas": "10.0.0.5:5000"},
    [AssignedPort("main", "main", 41000, 8080, "tcp")],
    default="ask",
    denied=["ads.example.com"],
  )
  assert kproxy.rules_json(text) == {
    "default": "ask",
    "rules": [
      {"kind": "http", "port": 80, "name": "*.ads.example.com", "verdict": "deny"},
      {"kind": "http", "port": 80, "name": "*.tmdb.org", "verdict": "allow"},
      {
        "kind": "http",
        "port": 80,
        "name": "nas",
        "verdict": "allow",
        "dest": "10.0.0.5:5000",
      },
      {"kind": "tls", "port": 443, "name": "*.ads.example.com", "verdict": "deny"},
      {"kind": "tls", "port": 443, "name": "*.tmdb.org", "verdict": "allow"},
      {
        "kind": "tcp",
        "port": kproxy.ingress_port(0),
        "ingress": True,
        "name": "main",
        "verdict": "allow",
        "dest": "main:8080",
      },
    ],
  }


def test_decisions_are_kept_and_written_into_the_rules(kelso_env):
  _write(kelso_env, RESTRICTED)
  assert kelso_env.run("load", APP).returncode == 0

  allowed = kelso_env.run("net", APP, "allow", "Image.TMDB.org.")
  assert allowed.returncode == 0, allowed.stderr
  assert "allowed image.tmdb.org and its subdomains" in allowed.stdout
  assert kelso_env.run("net", APP, "deny", "weather.com").returncode == 0
  assert _admin_calls(kelso_env) == []

  assert kelso_env.run("load", APP).returncode == 0
  rules = _rules(kelso_env)
  assert "https *.image.tmdb.org\n" in rules
  assert "https *.weather.com deny\n" in rules
  assert "https *.weather.com\n" not in rules
  assert "https *.api.weather.com\n" in rules

  card = kelso_env.run("status", APP, "--all").stdout
  assert "Allowed by you: image.tmdb.org" in card
  assert "Denied by you: weather.com" in card
  assert "weather: api.weather.com\n" in card

  assert kelso_env.run("net", APP, "forget", "weather.com").returncode == 0
  assert kelso_env.run("load", APP).returncode == 0
  assert "https *.weather.com\n" in _rules(kelso_env)
  card = kelso_env.run("status", APP, "--all").stdout
  assert "Denied by you" not in card
  assert "weather: api.weather.com, Weather.COM." in card


def test_a_saved_allow_can_be_the_only_way_out(kelso_env):
  _write(
    kelso_env,
    """\
[app]
version = "1"
network_mode = "restrict"

[run.main]
image = "alpine:3.20"
""",
  )
  assert kelso_env.run("load", APP).returncode == 0
  assert kelso_env.run("net", APP, "allow", "example.org").returncode == 0
  assert kelso_env.run("load", APP).returncode == 0
  assert "https *.example.org\n" in _rules(kelso_env)
  card = kelso_env.run("status", APP, "--all").stdout
  assert "Allowed by you: example.org" in card
  assert "no outbound network access" not in card

  assert kelso_env.run("net", APP, "forget", "example.org").returncode == 0
  assert "no outbound network access" in kelso_env.run("status", APP, "--all").stdout


def test_saved_denials_apply_in_watch_but_not_open(kelso_env):
  _write(kelso_env, RESTRICTED)
  assert kelso_env.run("load", APP).returncode == 0
  assert kelso_env.run("net", APP, "deny", "fonts.gstatic.com").returncode == 0
  assert kelso_env.run("config", APP, "network.mode=watch").returncode == 0
  card = kelso_env.run("status", APP, "--all").stdout
  assert "Denied by you: fonts.gstatic.com" in card
  assert "fonts: fonts.gstatic.com" not in card
  assert "reaches anything" not in card

  assert kelso_env.run("config", APP, "network.mode=open").returncode == 0
  card = kelso_env.run("status", APP, "--all").stdout
  assert "fonts.gstatic.com" not in card
  shown = kelso_env.run("net", APP)
  assert "Your decisions apply once it is" in shown.stdout
  assert "denied by you" in shown.stdout


def test_a_decision_reaches_a_running_kproxy_at_once(kelso_env):
  _write(kelso_env, RESTRICTED)
  assert kelso_env.run("start", APP).returncode == 0

  assert kelso_env.run("net", APP, "allow", "tmdb.org").returncode == 0
  (call,) = _admin_calls(kelso_env)
  assert call[:2] == ["PUT", "/rules"]
  body = json.loads(call[2])
  assert body["default"] == "deny"
  assert {"kind": "tls", "port": 443, "name": "*.tmdb.org", "verdict": "allow"} in body[
    "rules"
  ]


def test_net_shows_pending_and_traffic_by_domain(kelso_env):
  _write(kelso_env, RESTRICTED)
  assert kelso_env.run("config", APP, "network.mode=ask").returncode == 0
  assert kelso_env.run("start", APP).returncode == 0
  assert kelso_env.run("net", APP, "deny", "ads.example.com").returncode == 0
  _kproxy_answers(
    kelso_env,
    {
      "GET /pending": [
        {
          "kind": "http",
          "port": 80,
          "domain": "tmdb.org",
          "hosts": {"cdn.tmdb.org": {}},
        },
        {
          "kind": "tls",
          "port": 443,
          "domain": "tmdb.org",
          "hosts": {"image.tmdb.org": {}},
        },
      ],
      "GET /stats": {
        "weather.com": {
          "https": {
            "conns": 3,
            "allowed": 3,
            "denied": 0,
            "bytes_in": 2048,
            "bytes_out": 100,
            "last_seen": "2026-11-15T20:31:02.5Z",
          },
        },
        "other_denied": {"https": {"conns": 2, "denied": 2}},
        "main": {"ingress tcp :20000": {"conns": 9}},
      },
    },
  )

  shown = kelso_env.run("net", APP)
  assert shown.returncode == 0, shown.stderr
  out = shown.stdout
  assert "ask — unlisted hosts wait for your approval" in out
  assert "tmdb.org  cdn.tmdb.org, image.tmdb.org" in out
  assert "Traffic since kproxy started:" in out
  assert "other_denied counts invalid or missing host names" in out
  assert f"kelso net {APP} allow|deny tmdb.org" in out
  lines = {line.split()[0]: line for line in out.splitlines() if line.strip()}
  assert "listed (weather)" in lines["weather.com"]
  assert "2026-11-15 20:31:02" in lines["weather.com"]
  assert "denied by you" in lines["ads.example.com"]
  assert "main" not in lines

  ps = kelso_env.run("ps")
  assert f"1 domain waiting: kelso net {APP}" in ps.stdout


def test_an_open_app_has_nothing_to_show(kelso_env):
  _write(
    kelso_env, RESTRICTED.replace('network_mode = "restrict"', 'network_mode = "open"')
  )
  assert kelso_env.run("start", APP).returncode == 0
  shown = kelso_env.run("net", APP)
  assert shown.returncode == 0
  assert f"kelso config {APP} network.mode=watch" in shown.stdout
  assert _admin_calls(kelso_env) == []


def test_a_bad_domain_or_half_a_decision_is_refused(kelso_env):
  _write(kelso_env, RESTRICTED)
  assert kelso_env.run("load", APP).returncode == 0
  assert "is not a domain name" in kelso_env.run("net", APP, "allow", "1.2.3.4").stderr
  assert "Give both" in kelso_env.run("net", APP, "allow").stderr


LAST_RUN = {
  "stats": {
    "weather.com": {"https": {"conns": 2, "allowed": 2, "bytes_in": 10}},
    "example-site.org": {"https": {"conns": 1, "allowed": 1, "bytes_in": 5}},
    "nas": {"http": {"conns": 1, "allowed": 1, "bytes_in": 7}},
    "main": {"ingress tcp :20000": {"conns": 4}},
  },
  "pending": [
    {"kind": "http", "port": 80, "domain": "held.net", "hosts": {"held.net": {}}},
    {"kind": "tls", "port": 443, "domain": "held.net", "hosts": {"held.net": {}}},
  ],
}


def _client():
  from fastapi.testclient import TestClient

  from kelso.daemon.api import create_app
  from kelso.daemon.jobs import JobRunner

  return TestClient(create_app(JobRunner()))


def test_traffic_uses_the_most_specific_rule_in_either_order(tmp_path):
  spec = spec_of(tmp_path, RESTRICTED)
  choices = {"weather.com": "deny", "local.weather.com": "allow"}
  stats = {name: {"https": {}} for name in ("a.local.weather.com", "b.api.weather.com")}
  for decisions in (choices, dict(reversed(choices.items()))):
    rows = {r["domain"]: r for r in domain_rows(spec, stats, [], decisions)}
    assert rows["weather.com"]["verdict"] == "deny"
    assert rows["a.local.weather.com"]["decided_as"] == "local.weather.com"
    assert rows["a.local.weather.com"]["verdict"] == "allow"
    assert rows["a.local.weather.com"]["listed"] == "weather"
    assert rows["b.api.weather.com"]["verdict"] is None
    assert rows["b.api.weather.com"]["listed"] == "weather"


def test_the_api_lists_domains_and_decides_several_at_once(kelso_env):
  _write(kelso_env, RESTRICTED)
  assert kelso_env.run("config", APP, "network.mode=ask").returncode == 0
  assert kelso_env.run("start", APP).returncode == 0
  assert kelso_env.run("net", APP, "deny", "weather.com").returncode == 0
  _kproxy_answers(
    kelso_env,
    {
      "GET /pending": [{"domain": "tmdb.org", "hosts": {"image.tmdb.org": {}}}],
      "GET /stats": {"api.weather.com": {"https": {"conns": 2, "denied": 2}}},
    },
  )
  client = _client()

  view = client.get(f"/apps/{APP}/net").json()
  assert (view["network_mode"], view["manifest_mode"]) == ("ask", "restrict")
  assert view["source"] == "live"
  rows = {r["domain"]: r for r in view["rows"]}
  assert set(rows) == {
    "api.weather.com",
    "weather.com",
    "fonts.gstatic.com",
    "tmdb.org",
  }
  assert rows["api.weather.com"]["verdict"] is None
  assert rows["api.weather.com"]["decided_as"] is None
  assert rows["weather.com"]["verdict"] == "deny"
  shown = kelso_env.run("net", APP).stdout
  assert "listed (weather)" in next(
    line for line in shown.splitlines() if line.strip().startswith("api.weather.com ")
  )
  assert rows["api.weather.com"]["listed"] == "weather"
  assert rows["api.weather.com"]["refused"] == 2
  assert rows["tmdb.org"]["waiting"] and rows["tmdb.org"]["hosts"] == ["image.tmdb.org"]
  assert rows["fonts.gstatic.com"]["verdict"] is None

  before = len(_admin_calls(kelso_env))
  decided = client.post(
    f"/apps/{APP}/net", json={"decisions": {"tmdb.org": "allow", "weather.com": None}}
  )
  assert decided.status_code == 200, decided.text
  puts = [c for c in _admin_calls(kelso_env)[before:] if c[:2] == ["PUT", "/rules"]]
  assert len(puts) == 1
  rows = {r["domain"]: r for r in decided.json()["rows"]}
  assert rows["tmdb.org"]["verdict"] == "allow"
  assert rows["api.weather.com"]["verdict"] is None

  refused = client.post(f"/apps/{APP}/net", json={"decisions": {"a.com": "maybe"}})
  assert refused.status_code == 400
  assert kelso_env.run("net", APP).stdout.count("allowed by you") == 1


def test_a_stopped_app_shows_its_last_run(kelso_env):
  _write(kelso_env, RESTRICTED)
  assert kelso_env.run("load", APP).returncode == 0
  path = kelso_env.run_root / APP / "kproxy" / kproxy.STATS_FILE
  path.write_text(json.dumps(LAST_RUN))
  view = _client().get(f"/apps/{APP}/net").json()
  assert view["source"] == "last_run"
  rows = {r["domain"]: r for r in view["rows"]}
  assert rows["example-site.org"]["conns"] == 1
  assert "held.net" not in rows
  assert "main" not in rows
  assert view["waiting_at_stop"] == ["held.net"]

  shown = kelso_env.run("net", APP)
  assert shown.returncode == 0, shown.stderr
  assert "Traffic in its last run:" in shown.stdout
  assert "Still waiting when it stopped: held.net" in shown.stdout
  assert "Waiting for you" not in shown.stdout
  assert 'example_site = { kind = "web", hosts = ["example-site.org"] }' in shown.stdout
  assert "weather = {" not in shown.stdout
  assert _admin_calls(kelso_env) == []


def test_an_app_whose_kproxy_exited_is_treated_as_having_no_proxy(kelso_env):
  _write(kelso_env, RESTRICTED)
  assert kelso_env.run("start", APP).returncode == 0
  units = json.loads(kelso_env.docker_state.read_text())
  assert {u["run_unit"] for u in units} == {"main", "kproxy"}
  kelso_env.set_containers(
    [
      {**u, "state": "exited", "status": "Exited (0) 1 minute ago"}
      if u["run_unit"] == "kproxy"
      else u
      for u in units
    ]
  )

  assert "degraded" in kelso_env.run("ps").stdout
  view = _client().get(f"/apps/{APP}/net")
  assert view.status_code == 200
  assert view.json()["source"] is None
  assert kelso_env.run("net", APP, "allow", "tmdb.org").returncode == 0
  assert _admin_calls(kelso_env) == []

  status = kelso_env.run("status", APP).stdout
  assert "kproxy: Exited (0) 1 minute ago" in status

  with pytest.raises(ValueError, match="kproxy is not running.*running units: main$"):
    shell_command(APP, "kproxy", kelso_env.ctx())


def test_the_network_mode_is_an_app_option(kelso_env):
  from kelso.lib.configflow import ConfigResponse
  from kelso.lib.configflow.app import app_config_request
  from kelso.lib.kelso import KelsoCtx
  from kelso.operations.config import apply_app_config

  _write(kelso_env, RESTRICTED)
  assert kelso_env.run("load", APP).returncode == 0
  c: KelsoCtx = kelso_env.ctx()
  spec = c.require_loaded_spec(c.resolve_app_id(APP))
  field = app_config_request(spec, c).field("network.mode")
  assert field is not None and field.section == "option"
  assert (field.value, field.choices) == (
    "restrict",
    ("open", "restrict", "ask", "watch"),
  )

  apply_app_config(spec, ConfigResponse(values={"network.mode": "watch"}), c)
  assert c.app_store(spec.app).get_network_mode() == "watch"
  apply_app_config(spec, ConfigResponse(values={"network.mode": "restrict"}), c)
  assert c.app_store(spec.app).get_network_mode() is None


def test_every_compose_placeholder_is_set_after_the_mode_changes(kelso_env):
  from kelso.lib.compose import compose_env

  _write(kelso_env, RESTRICTED)
  assert kelso_env.run("load", APP).returncode == 0
  assert kelso_env.run("config", APP, "network.mode=open").returncode == 0
  c = kelso_env.ctx()
  env = compose_env(c.resolve_app_id(APP), c)
  assert env[kproxy.RULES_ENV] == ""
