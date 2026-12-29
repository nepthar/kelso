import asyncio
import re
import time

import pytest
import rules
from conftest import by_admin_port
from page_checks import check_page
from starlette.testclient import TestClient
from test_requests import recent

WP = {"addresses": ["203.0.113.0/24"], "path": "/wp-", "methods": ["POST"]}


def internet(path, client="203.0.113.7", status=404, method="GET"):
  return recent(path, "internet", "relay", client) | {
    "status": status,
    "method": method,
    "user_agent": "Mozilla/5.0 sqlmap",
  }


@pytest.fixture
def traffic(fake_frontend):
  fake_frontend.requests = [
    internet("/wp-login.php", method="POST"),
    internet("/wp-admin/", "203.0.113.8", 200, "POST"),
    internet("/recipes", status=200),
    recent("/wp-login.php"),
  ]
  return fake_frontend


def _token(gateway, scope):
  key = gateway.store.add_token(f"t-{scope}", "", scope)
  return TestClient(
    gateway.admin,
    base_url="https://gw.test",
    follow_redirects=False,
    headers={"authorization": f"Bearer {key}"} | by_admin_port(gateway),
  )


@pytest.mark.parametrize(
  "when, normalised, summary",
  [
    (
      WP | {"hosts": ["Photos.Example.com", "photos.example.com."], "path_is": ""},
      WP | {"hosts": ["photos.example.com"], "path_is": "prefix"},
      "Block POST to paths starting /wp- on photos.example.com from 203.0.113.0/24,"
      " for visitors from the internet",
    ),
    (
      {"addresses": ["203.0.113.7", " 2001:db8::1 ", "198.51.100.9/24", "203.0.113.7"]},
      {"addresses": ["203.0.113.7/32", "2001:db8::/64", "198.51.100.0/24"]},
      "Block requests from 203.0.113.7/32, 2001:db8::/64 or 198.51.100.0/24,"
      " for visitors from the internet",
    ),
    (
      {"addresses": ["2001:db8::1/128", "2001:db8::/32", "::ffff:203.0.113.7"]},
      {"addresses": ["2001:db8::1/128", "2001:db8::/32", "203.0.113.7/32"]},
      "Block requests from 2001:db8::1/128, 2001:db8::/32 or 203.0.113.7/32,"
      " for visitors from the internet",
    ),
    (
      {"addresses": ["::ffff:203.0.113.7/128", "203.0.113.7", "::ffff:10.0.0.0/104"]},
      {"addresses": ["203.0.113.7/32", "10.0.0.0/8"]},
      "Block requests from 203.0.113.7/32 or 10.0.0.0/8, for visitors from the internet",
    ),
    (
      {"methods": ["put", "delete"], "user_agent": "sqlmap", "hosts": []},
      {"methods": ["PUT", "DELETE"], "user_agent": "sqlmap"},
      'Block PUT or DELETE requests with a user agent containing "sqlmap",'
      " for visitors from the internet",
    ),
    (
      {"path": "/.env", "path_is": "exact", "hosts": list("abcde")},
      {"path": "/.env", "path_is": "exact", "hosts": list("abcde")},
      "Block requests to /.env on a, b or 3 more, for visitors from the internet",
    ),
    (
      {"path": "/Caf%C3%A9%3F", "path_is": "exact"},
      {"path": "/Caf%C3%A9%3F", "path_is": "exact"},
      "Block requests to /Caf%C3%A9%3F, for visitors from the internet",
    ),
  ],
)
def test_a_rule_is_normalised_and_said_in_one_sentence(when, normalised, summary):
  assert rules.normalise(when) == normalised
  assert rules.summary(normalised) == summary


@pytest.mark.parametrize(
  "when, problem",
  [
    ({}, "at least one condition"),
    ({"methods": [], "path": ""}, "at least one condition"),
    ({"query": "x"}, "no condition query"),
    ({"addresses": ["203.0.113.300"]}, "203.0.113.300 is not an address"),
    ({"addresses": ["fe80::1%eth0"]}, "not an address"),
    ({"addresses": ["fe80::1%eth0/128"]}, "not an address"),
    ({"addresses": [f"10.0.{i // 256}.{i % 256}" for i in range(257)]}, "256"),
    ({"hosts": ["a b"]}, "not a host name"),
    ({"methods": ["GET;"]}, "not a method"),
    ({"path": "wp-login"}, "starts with /"),
    ({"path": "/x\x01"}, "control characters"),
    ({"path": "/x\x7f"}, "control characters"),
    ({"path": "/" + "a" * 200}, "at most 200"),
    ({"path": "/wp-login.php?action=register"}, "no query"),
    ({"path": "/admin#x"}, "more than one path"),
    ({"path": "/cgi-bin/.%2e/.%2e/"}, "more than one path"),
    ({"path": "/%2541"}, "more than one path"),
    ({"path": "/%77p-login.php"}, "more than one path"),
    ({"path": "//wp-login.php"}, "more than one path"),
    ({"path": "/a%2Fb"}, "more than one path"),
    ({"path": "/a%5cb"}, "more than one path"),
    ({"path": "/x%00"}, "more than one path"),
    ({"path": "/%ff"}, "more than one path"),
    ({"path": "/x%zz"}, "more than one path"),
    ({"path_is": "exact"}, "goes with a path"),
    ({"path": "/a", "path_is": "regex"}, "prefix or exact"),
    ({"addresses": "203.0.113.7"}, "a list"),
    ("POST", "object"),
  ],
)
def test_a_bad_rule_is_refused_in_words(when, problem):
  with pytest.raises(ValueError, match=problem):
    rules.normalise(when)


def test_a_rule_is_previewed_added_sent_and_ended(gateway, api, traffic):
  found = api.post("/api/rules/preview", json={"when": WP})
  assert found.status_code == 200
  seen = found.json()
  assert seen | {"sample": None} == {
    "examined": 3,
    "oldest": "2026-12-15T10:00:00Z",
    "matched": 2,
    "answered": 1,
    "addresses": 2,
    "hosts": {"a.example.com": 2},
    "sample": None,
    "summary": rules.summary(rules.normalise(WP)),
    "hint": "",
  }
  assert [r["path"] for r in seen["sample"]] == ["/wp-admin/", "/wp-login.php"]
  traffic.requests[0]["status"] = 403
  denied = api.post("/api/rules/preview", json={"when": WP, "show": "denied"}).json()
  assert (denied["examined"], denied["matched"]) == (1, 1)
  assert gateway.store.q("SELECT * FROM rules") == []

  added = api.post("/api/rules", json={"when": WP, "note": " scanner "})
  assert added.status_code == 201
  rule = added.json()
  assert rule["preview"]["matched"] == 2
  assert rule["note"] == "scanner" and rule["created_by"] == "kelso"
  assert rule["state"] == "active" and rule["ended_at"] is None
  expires = rules.rfc3339(time.time() + 3600)
  assert rule["expires_at"][:15] == expires[:15]
  assert traffic.config["rules"] == [
    {"id": rule["id"], "when": rules.normalise(WP), "expires_at": rule["expires_at"]}
  ]

  traffic.rules = [{"id": rule["id"], "hits": 4, "last": "2026-12-15T10:01:00Z"}]
  gateway.frontend.stale()
  [listed] = api.get("/api/rules").json()["rules"]
  assert (listed["hits"], listed["taken"]) == (4, True)

  ended = api.post(f"/api/rules/{rule['id']}/end")
  assert ended.status_code == 200
  assert ended.json()["state"] == "ended" and ended.json()["ended_by"] == "kelso"
  assert ended.json()["hits"] == 4
  assert ended.json()["last"] == "2026-12-15T10:01:00Z"
  assert traffic.config["rules"] == []
  # The relay's last drops arrive once the rule is gone, and the frontend
  # still lists it for a while.
  traffic.rules = [{"id": rule["id"], "hits": 6, "last": "2026-12-15T10:02:00Z"}]
  gateway.frontend.stale()
  rules.settle(gateway)
  [listed] = api.get("/api/rules").json()["rules"]
  assert (listed["state"], listed["hits"]) == ("ended", 6)
  assert listed["last"] == "2026-12-15T10:02:00Z"
  again = api.post(f"/api/rules/{rule['id']}/end")
  assert again.status_code == 409 and "already ended" in again.json()["error"]
  assert api.post("/api/rules/r-nope/end").status_code == 404


def test_a_rule_that_expires_unused_keeps_a_count_of_zero(gateway, api, traffic):
  rule = api.post("/api/rules", json={"when": WP}).json()
  gateway.store.q(
    "UPDATE rules SET expires_at = ? WHERE id = ?", time.time() - 5, rule["id"]
  )
  traffic.rules = [{"id": rule["id"], "hits": 0, "last": None}]
  gateway.frontend.stale()
  rules.settle(gateway)
  [row] = gateway.store.q("SELECT previous_hits FROM rules WHERE id = ?", rule["id"])
  assert row["previous_hits"] == 0


@pytest.mark.parametrize(
  "address, explained",
  [
    ("2001:db8::1", True),
    ("2001:db8::/64", True),
    ("2001:db8::1/128", False),
    ("203.0.113.7", False),
  ],
)
def test_a_preview_explains_a_64(api, traffic, address, explained):
  when = {"addresses": [address]}
  for seen in (
    api.post("/api/rules/preview", json={"when": when}).json(),
    api.post("/api/rules", json={"when": when}).json()["preview"],
  ):
    assert ("/128" in seen["hint"]) == explained


def test_a_rule_the_frontend_refuses_or_cannot_check_is_not_stored(
  gateway, api, fake_frontend
):
  fake_frontend.refusal = "rule r-?: path_is must be prefix or exact"
  refused = api.post("/api/rules", json={"when": WP})
  assert refused.status_code == 400 and "path_is" in refused.json()["error"]
  fake_frontend.refusal, fake_frontend.down = "", True
  down = api.post("/api/rules", json={"when": WP})
  assert down.status_code == 502
  assert down.json()["error"].startswith("Nothing was blocked: the frontend did not")
  assert api.post("/api/rules", json={"when": {}}).status_code == 400
  bad = api.post("/api/rules", json={"when": WP, "lasts": "2h"})
  assert bad.status_code == 400 and "forever" in bad.json()["error"]
  assert gateway.store.q("SELECT * FROM rules") == []


def test_a_rule_stored_but_not_taken_says_so(gateway, api, fake_frontend):
  fake_frontend.config_refusal = "201 rules is more than the limit of 200"
  added = api.post("/api/rules", json={"when": WP})
  assert added.status_code == 201
  rule = added.json()
  assert rule["id"].startswith("r-") and "limit of 200" in rule["problem"]
  assert rule["taken"] is False
  fake_frontend.config_refusal = ""
  gateway.frontend.stale()
  taken = api.post("/api/rules", json={"when": WP}).json()
  assert "problem" not in taken and taken["taken"] is True
  fake_frontend.down = True
  ended = api.post(f"/api/rules/{taken['id']}/end")
  assert ended.status_code == 200 and "did not answer" in ended.json()["problem"]


def test_two_adds_at_once_keep_to_the_limit(gateway, monkeypatch):
  async def slow_preview(gw, when):
    await asyncio.sleep(0.05)
    return {}

  monkeypatch.setattr(rules, "MOST_ACTIVE", 1)
  monkeypatch.setattr(rules, "preview", slow_preview)

  async def both():
    return await asyncio.gather(
      *(rules.add(gateway, WP, "", "1h", "kelso") for _ in range(2)),
      return_exceptions=True,
    )

  outcomes = asyncio.run(both())
  assert sorted(type(o).__name__ for o in outcomes) == ["ValueError", "tuple"]
  assert len(gateway.store.q("SELECT * FROM rules")) == 1


def test_expired_and_ended_rules_are_kept_newest_first_up_to_a_limit(
  gateway, api, fake_frontend, monkeypatch
):
  monkeypatch.setattr(rules, "KEEP_ENDED", 2)
  ids = [
    api.post("/api/rules", json={"when": {"path": f"/{n}"}}).json()["id"]
    for n in range(4)
  ]
  forever = api.post("/api/rules", json={"when": {"path": "/x"}, "lasts": "forever"})
  assert forever.json()["expires_at"] is None
  gateway.store.q(
    "UPDATE rules SET expires_at = ? WHERE id = ?", time.time() - 5, ids[0]
  )
  for rid in ids[1:3]:
    api.post(f"/api/rules/{rid}/end")
  states = [(r["id"], r["state"]) for r in api.get("/api/rules").json()["rules"]]
  assert states == [
    (forever.json()["id"], "active"),
    (ids[3], "active"),
    (ids[2], "ended"),
    (ids[1], "ended"),
  ]
  assert [r["id"] for r in fake_frontend.config["rules"]] == [ids[3], states[0][0]]


@pytest.mark.parametrize(
  "scope, allowed",
  [
    ("routes", {"GET /api/routes"}),
    ("look", {"GET /api/requests", "GET /api/rules", "POST /api/rules/preview"}),
    (
      "rules",
      {
        "GET /api/requests",
        "GET /api/rules",
        "POST /api/rules/preview",
        "POST /api/rules",
      },
    ),
  ],
)
def test_a_token_does_only_what_its_scope_allows(gateway, traffic, scope, allowed):
  client = _token(gateway, scope)
  for call in (
    "GET /api/routes",
    "GET /api/requests",
    "GET /api/rules",
    "POST /api/rules/preview",
    "POST /api/rules",
  ):
    method, path = call.split()
    answer = client.request(method, path, json={"when": WP})
    assert (answer.status_code < 400) == (call in allowed), call
    if call not in allowed:
      assert answer.status_code == 403
      assert "scope" in answer.json()["error"]


def test_requests_are_filtered_before_limiting(gateway, api, traffic):
  traffic.requests[1]["rule"] = "r-1"

  def ask(**params):
    found = api.get("/api/requests", params=params).json()
    assert set(found) == {"requests"}
    return found["requests"]

  rows = traffic.requests
  assert ask() == rows
  assert ask(limit=2) == rows[-2:]
  assert ask(host="A.example.com", limit=2) == rows[-2:]
  assert ask(address="203.0.113.0/24") == rows[:3]
  assert ask(address="203.0.113.8", limit=1) == [rows[1]]
  assert ask(blocked=1, limit=1) == [rows[1]]
  assert ask(host="b.example.com") == []
  assert api.get("/api/requests", params={"address": "nope"}).status_code == 400
  assert api.get("/api/requests", params={"limit": 0}).status_code == 422


def test_the_admin_blocks_from_a_request_and_ends_it_on_the_pages(
  gateway, admin, traffic
):
  hostile = "/<script>alert(1)</script>"
  form = {"addresses": "203.0.113.7, 203.0.113.8", "path": hostile, "path_is": "exact"}
  found = admin.post("/admin/rules/test", data=form)
  assert found.status_code == 200 and found.json()["matched"] == 0
  refused = admin.post("/admin/rules/test", data={"path": "nope"}).json()
  assert "starts with /" in refused["error"] and not refused["ready"]

  added = admin.post("/admin/rules", data=form | {"note": "<b>bots</b>", "lasts": "7d"})
  assert added.status_code == 303 and added.headers["location"] == "/admin/rules"
  [rule] = gateway.store.q("SELECT * FROM rules")
  assert rule["created_by"] == "admin"
  assert rule["expires_at"] == pytest.approx(time.time() + 7 * 86400, abs=5)
  page = check_page(admin, "/admin/rules").text
  assert hostile not in page and "&lt;script&gt;" in page
  assert "<b>bots</b>" not in page and "&lt;b&gt;bots&lt;/b&gt;" in page
  assert 'id="rule-form"' in page and 'name="methods" value=""' in page

  tried = admin.post("/admin/rules/test", data={"addresses": "203.0.113.7"}).json()
  assert tried["ready"] and tried["examined"] == len(tried["rows"])
  assert tried["matched"] == sum(r["match"] for r in tried["rows"]) > 0
  assert all(r["met"] == ["addresses"] for r in tried["rows"] if r["match"])
  half = admin.post("/admin/rules/test", data={"addresses": "203.0."}).json()
  assert not half["ready"] and "not an address" in half["error"]
  assert len(half["rows"]) == tried["examined"] and not half["matched"]
  assert not admin.post("/admin/rules/test", data={}).json()["ready"]
  # Only the newest hundred are listed, and the counts are of those.
  traffic.requests *= 60
  many = admin.post("/admin/rules/test", data={"addresses": "203.0.113.7"}).json()
  assert many["examined"] == len(many["rows"]) == 100
  assert many["matched"] == sum(r["match"] for r in many["rows"])

  bad = admin.post("/admin/rules", data={"methods": "GET;", "note": "x"})
  assert bad.status_code == 400 and "not a method" in bad.text
  assert 'name="methods" value="GET;"' in bad.text

  assert admin.post(f"/admin/rules/{rule['id']}/end").status_code == 303
  assert admin.post(f"/admin/rules/{rule['id']}/end").status_code == 409
  page = check_page(admin, "/admin/rules").text
  assert '<tr class="ended">' in page and rule["id"] in page


def test_a_token_is_made_with_what_it_may_do(gateway, admin):
  assert (
    admin.post("/admin/tokens", data={"name": "a", "scope": "look"}).status_code == 303
  )
  assert {t["name"]: t["scope"] for t in gateway.store.tokens()} == {
    "a": "look",
    "kelso": "all",
  }
  assert (
    admin.post("/admin/tokens", data={"name": "b", "scope": "all"}).status_code == 400
  )
  far = {"name": "c", "scope": "rules", "address": "kelso@host.example.com"}
  assert admin.post("/admin/tokens", data=far).status_code == 400
  assert "see live requests and rules" in admin.get("/admin/settings").text


@pytest.mark.parametrize("lasts", rules.LASTS)
def test_admin_edits_and_reapplies_rules(gateway, admin, traffic, lasts):
  form = {"path": "/old", "path_is": "exact", "lasts": lasts, "note": "original"}
  assert admin.post("/admin/rules", data=form).status_code == 303
  [original] = rules.listed(gateway)
  [expires] = re.findall('data-expires="(.*?)"', admin.get("/admin/rules").text)
  left = {"1h": "in 59 minutes", "24h": "in 23 hours", "7d": "in 6 days"}
  assert expires.split(", ")[-1] == left.get(lasts, "")
  url = "/admin/rules/" + original["id"]
  assert admin.post(url + "/reapply").status_code == 409
  assert (
    admin.post(url + "/edit", data={"path": "bad", "lasts": "keep"}).status_code == 400
  )
  assert rules.listed(gateway)[0]["when"] == original["when"]
  changed = {
    "hosts": "a.example.com, b.example.com",
    "methods": "get",
    "lasts": "keep",
    "note": "updated",
  }
  assert (
    admin.post(
      url + "/edit", data={"path": "/old", "path_is": "exact", "note": "label"}
    ).status_code
    == 303
  )
  [same] = rules.listed(gateway)
  assert same["id"] == original["id"] and same["expires_at"] == original["expires_at"]
  assert admin.post(url + "/edit", data=changed).status_code == 303
  [edited, saved] = rules.listed(gateway)
  assert saved["id"] == original["id"] and saved["state"] == "ended"
  assert edited["id"] != original["id"]
  url = "/admin/rules/" + edited["id"]
  assert edited["expires_at"] == original["expires_at"]
  assert edited["when"] == {
    "hosts": ["a.example.com", "b.example.com"],
    "methods": ["GET"],
  }
  assert traffic.config["rules"][0]["when"] == edited["when"]
  if lasts == "24h":
    gateway.store.q(
      "UPDATE rules SET expires_at = ? WHERE id = ?", time.time() - 1, edited["id"]
    )
  else:
    assert admin.post(url + "/end").status_code == 303
  assert admin.post(url + "/edit", data=changed).status_code == 409
  assert admin.post(url + "/reapply").status_code == 303
  assert admin.post(url + "/reapply").status_code == 409
  new, *ended = rules.listed(gateway)
  [previous] = [r for r in ended if r["id"] == edited["id"]]
  assert previous["state"] != "active"
  assert new["id"] != previous["id"] and new["state"] == "active"
  assert new["when"] == edited["when"] and new["note"] == "updated"
  [row] = gateway.store.q("SELECT * FROM rules WHERE id = ?", new["id"])
  if lasts == "forever":
    assert row["expires_at"] is None
  else:
    assert row["expires_at"] - row["created"] == pytest.approx(rules.LASTS[lasts])
  assert (
    admin.post(
      "/admin/rules/" + new["id"] + "/edit", data=changed | {"lasts": "7d"}
    ).status_code
    == 303
  )
  assert rules.listed(gateway)[0]["lasts"] == "7d"


def test_edit_preserves_history_and_checks_state_before_preview(
  gateway, admin, api, traffic
):
  original = api.post("/api/rules", json={"when": WP, "lasts": "forever"}).json()
  rid = original["id"]
  traffic.rules = [{"id": rid, "hits": 8, "last": "2026-12-15T10:01:00Z"}]
  gateway.frontend.refresh_status()
  url = f"/admin/rules/{rid}/edit"
  form = {"path": "/new"}
  traffic.down = True
  assert admin.post("/admin/rules/missing/edit", data=form).status_code == 404
  assert "The rule was not changed" in admin.post(url, data=form).text
  traffic.down = False
  assert admin.post(url, data=form).status_code == 303
  new, old = rules.listed(gateway)
  assert (
    old["created_by"] == "kelso" and old["ended_by"] == "admin" and old["hits"] == 8
  )
  assert new["created_by"] == "admin" and new["hits"] == 0 and new["expires_at"] is None
  assert new["id"] != rid and old["id"] == rid
  traffic.down = True
  assert admin.post(url, data=form).status_code == 409


def test_edit_during_expiry_does_not_replace_rule(gateway, admin, traffic):
  assert admin.post("/admin/rules", data={"path": "/here"}).status_code == 303
  [r] = rules.listed(gateway)
  gateway.store.q("UPDATE rules SET expires_at = ?", time.time() + 0.5)
  assert (
    admin.post(f"/admin/rules/{r['id']}/edit", data={"path": "/there"}).status_code
    == 409
  )
  [left] = rules.listed(gateway)
  assert left["when"] == r["when"]
