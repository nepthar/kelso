import asyncio
import json
import threading
import time
from datetime import UTC, datetime
from pathlib import Path

import db
import pytest
import rules
from conftest import ADMIN_PASSWORD, client, run
from fake_fe import entry
from server import Config, Controller
from starlette.datastructures import FormData


def parse_sse(text: str) -> list[tuple[str, dict]]:
  events = []
  for block in text.strip().split("\n\n"):
    event, data = "", ""
    for line in block.splitlines():
      if line.startswith("event: "):
        event = line[7:]
      elif line.startswith("data: "):
        data = line[6:]
    if event:
      events.append((event, json.loads(data)))
  return events


NOW = datetime(2026, 12, 11, 14, 0, tzinfo=UTC)
HOSTILE = '<script>alert(1)</script>"><img src=x onerror=alert(2)>'


def form(*ticked, **values):
  base, _ = rules.form_from(None, "")
  items = [("on", t) for t in ticked] + list((base | values).items())
  return FormData(items)


def test_ip_and_path_are_ticked_by_default_unless_it_is_your_address():
  _, ticked = rules.form_from(entry(1), "127.0.0.1")
  assert ticked == {"ip", "path"}
  _, ticked = rules.form_from(entry(1, ip="127.0.0.1"), "127.0.0.1")
  assert ticked == {"path"}
  values, _ = rules.form_from(entry(1), "")
  assert (values["action"], values["mode"], values["expiry"]) == (
    "drop",
    "log_only",
    "1h",
  )


@pytest.mark.parametrize(
  "ticked, values, when",
  [
    (
      ("ip",),
      {"ip": "203.0.113.9"},
      [{"field": "ip", "op": "eq", "value": "203.0.113.9"}],
    ),
    (
      ("ip",),
      {"ip": "203.0.113.0/20"},
      [{"field": "ip", "op": "eq", "value": "203.0.112.0/20"}],
    ),
    (
      ("ip",),
      {"ip": "203.0.113.9", "ip_op": "net"},
      [{"field": "ip", "op": "in", "values": ["203.0.113.0/24"]}],
    ),
    (
      ("ip",),
      {"ip": "2001:db8:1:2::9", "ip_op": "net"},
      [{"field": "ip", "op": "in", "values": ["2001:db8:1::/48"]}],
    ),
    (
      ("host",),
      {"host": "photos.example.com"},
      [{"field": "host", "op": "eq", "value": "photos.example.com"}],
    ),
    (
      ("method",),
      {"method": "POST"},
      [{"field": "method", "op": "eq", "value": "POST"}],
    ),
    (
      ("path",),
      {"path": "/wp-login.php"},
      [{"field": "path", "op": "eq", "value": "/wp-login.php"}],
    ),
    (
      ("path",),
      {"path": "/wp-", "path_op": "prefix"},
      [{"field": "path", "op": "prefix", "value": "/wp-"}],
    ),
    (("query",), {"query": "a=1"}, [{"field": "query", "op": "eq", "value": "a=1"}]),
    (
      ("query",),
      {"query": "", "query_op": "missing"},
      [{"field": "query", "op": "missing"}],
    ),
    (
      ("ua",),
      {"ua": "python-requests", "ua_op": "contains"},
      [
        {
          "field": "header",
          "name": "User-Agent",
          "op": "contains",
          "value": "python-requests",
        }
      ],
    ),
    (
      ("ua",),
      {"ua": "", "ua_op": "missing"},
      [{"field": "header", "name": "User-Agent", "op": "missing"}],
    ),
    (
      ("lang",),
      {"lang": "en-GB", "lang_op": "missing"},
      [{"field": "header", "name": "Accept-Language", "op": "missing"}],
    ),
    (
      ("lang",),
      {"lang": "en-GB", "lang_op": "eq"},
      [{"field": "header", "name": "Accept-Language", "op": "eq", "value": "en-GB"}],
    ),
    (
      ("referer",),
      {"referer": "https://evil.test/"},
      [
        {
          "field": "header",
          "name": "Referer",
          "op": "eq",
          "value": "https://evil.test/",
        }
      ],
    ),
    (
      ("ip", "path"),
      {"ip": "203.0.113.9", "path": "/x"},
      [
        {"field": "ip", "op": "eq", "value": "203.0.113.9"},
        {"field": "path", "op": "eq", "value": "/x"},
      ],
    ),
  ],
)
def test_the_builder_form_becomes_rule_json(ticked, values, when):
  rule = rules.build(form(*ticked, **values), "r-1", NOW)
  assert rule == {
    "id": "r-1",
    "mode": "log_only",
    "action": "drop",
    "expires_at": "2026-12-11T15:00:00Z",
    "when": when,
  }


def test_the_builder_sets_action_mode_expiry_and_note():
  rule = rules.build(
    form(
      "path",
      path="/x",
      action="close",
      mode="enforce",
      expiry="permanent",
      note=" stuffing ",
    ),
    "r-1",
    NOW,
  )
  assert rule == {
    "id": "r-1",
    "mode": "enforce",
    "action": "close",
    "note": "stuffing",
    "when": [{"field": "path", "op": "eq", "value": "/x"}],
  }
  assert rules.build(form("path", path="/x", expiry="24h"), "r", NOW)["expires_at"] == (
    "2026-12-12T14:00:00Z"
  )


@pytest.mark.parametrize(
  "ticked, values, says",
  [
    ((), {}, "Tick at least one field"),
    (("ip",), {"ip": "nope"}, "is not an IP address or CIDR"),
    (("path",), {"path": ""}, "Path is ticked but empty"),
    (("ua",), {"ua": "", "ua_op": "contains"}, "User-Agent is ticked but empty"),
    (("path",), {"path": "/x", "path_op": "regex"}, "is not a way to match"),
    (("path",), {"path": "/x", "action": "explode"}, "Pick an action"),
    (("path",), {"path": "/x", "note": "n" * 201}, "at most 200"),
  ],
)
def test_the_builder_refuses_what_it_cannot_build(ticked, values, says):
  with pytest.raises(ValueError, match=says):
    rules.build(form(*ticked, **values), "r-1", NOW)


def test_a_rule_reads_as_a_sentence():
  rule = {
    "id": "r",
    "mode": "enforce",
    "action": "drop",
    "when": [
      {"field": "method", "op": "eq", "value": "POST"},
      {"field": "path", "op": "prefix", "value": "/wp-login.php"},
      {"field": "ip", "op": "in", "values": ["203.0.113.0/24"]},
    ],
  }
  assert rules.summary(rule) == "drop POST /wp-login.php* from 203.0.113.0/24"
  rule["action"] = "auth"
  rule["when"] = [
    {"field": "host", "op": "eq", "value": "shop.example.com"},
    {"field": "header", "name": "Accept-Language", "op": "missing"},
    {"field": "header", "name": "User-Agent", "op": "contains", "value": "curl"},
  ]
  assert rules.summary(rule) == (
    "require sign-in for requests on shop.example.com with no Accept-Language"
    ' with User-Agent contains "curl"'
  )


def test_expiry_in_words():
  def at(iso):
    return rules.expiry({"expires_at": iso}, NOW)

  assert rules.expiry({}, NOW) == ("permanent", False)
  assert at("2026-12-11T14:43:30Z") == ("in 43 minutes", False)
  assert at("2026-12-11T15:00:00Z") == ("in 1 hour", False)
  assert at("2026-12-12T16:00:00Z") == ("in 1 day", False)
  assert at("2026-12-11T14:00:30Z") == ("in under a minute", False)
  assert at("2026-12-11T14:00:00Z") == ("expired", True)
  assert at("2026-12-11T13:00:00Z") == ("expired", True)


def test_the_store_keeps_rules_in_order_across_a_reopen(tmp_path):
  path = tmp_path / "controller.db"
  db.migrate(path)
  store = db.Store(path)
  a = {
    "id": "r-a",
    "mode": "log_only",
    "action": "drop",
    "when": [{"field": "path", "op": "eq", "value": "/a"}],
  }
  b = {
    "id": "r-b",
    "mode": "enforce",
    "action": "close",
    "note": "n",
    "expires_at": "2026-12-11T15:00:00Z",
    "when": [{"field": "ip", "op": "in", "values": ["203.0.113.0/24"]}],
  }
  store.replace([a, b])
  created = dict(store._conn.execute("SELECT id, created_at FROM rules"))
  store.replace([b, a])
  store.close()
  again = db.Store(path)
  assert again.rules() == [b, a]
  assert dict(again._conn.execute("SELECT id, created_at FROM rules")) == created
  again.close()


def test_sign_in_is_needed_for_every_page_and_form(ctl):
  c = client(ctl)
  for path in ("/", "/live", "/rules", "/rules/new", "/rules/new?seq=2"):
    assert c.get(path).headers.get("location") == "/sign-in", path
  assert c.get("/live/stream").status_code == 401
  assert c.get("/live/stream?after=1&wait=10").status_code == 401
  assert c.get("/live/stats").status_code == 401
  for path in (
    "/rules",
    "/rules/test",
    "/rules/r-1/mode",
    "/rules/r-1/move",
    "/rules/r-1/delete",
    "/sign-out",
  ):
    assert (
      c.post(path, data={"on": "path", "path": "/x"}).headers.get("location")
      == "/sign-in"
    ), path
  assert c.post("/sign-in", data={"password": "nope"}).status_code == 401
  assert c.post("/sign-in", data={"password": ADMIN_PASSWORD}).status_code == 303
  assert c.get("/live").status_code == 200
  c.post("/sign-out")
  assert c.get("/live").status_code == 303


def test_a_form_from_another_site_is_refused(admin):
  assert (
    admin.post(
      "/rules", data={"on": "path"}, headers={"origin": "https://evil.test"}
    ).status_code
    == 403
  )


def test_live_shows_the_figures_and_the_stream_passes_after_through(admin, fake):
  page = admin.get("/live").text
  assert 'data-tile="dropped">17<' in page and "9.9 MB" in page
  assert admin.get("/live/stats").json()["tiles"]["dropped"] == ["17", "by IP policy"]
  fake.calls.clear()
  resp = admin.get("/live/stream?after=1&once=1")
  assert resp.headers["content-type"].startswith("text/event-stream")
  assert ("GET", "/v1/stats") not in fake.calls
  assert ("GET", "/v1/recent?after=1&wait=15s") in fake.calls
  ev, got = parse_sse(resp.text)[0]
  assert ev == "batch" and [e["seq"] for e in got["entries"]] == [2]
  assert got["entries"][0]["browser"] == "python-requests"
  first_ev, first_got = parse_sse(admin.get("/live/stream?once=1").text)[0]
  assert first_ev == "batch" and first_got["entries"][0]["browser"] == "Firefox"
  assert ("GET", "/v1/recent") in fake.calls


def test_the_stream_passes_wait_through_and_is_held_until_a_request_is_recorded(
  admin, fake
):
  started = time.monotonic()
  idle = admin.get("/live/stream?after=2&wait=1&once=1")
  assert idle.text == ": keepalive\n\n"
  assert time.monotonic() - started >= 0.9
  assert ("GET", "/v1/recent?after=2&wait=1s") in fake.calls
  # No `after`, no holding: the first ask gets the history at once.
  admin.get("/live/stream?wait=10&once=1")
  assert fake.calls[-1] == ("GET", "/v1/recent")
  assert admin.get("/live/stream?after=2&wait=31&once=1").status_code == 422

  threading.Timer(0.2, lambda: fake.add(path="/late")).start()
  started = time.monotonic()
  ev, held = parse_sse(admin.get("/live/stream?after=2&wait=10&once=1").text)[0]
  assert ev == "batch" and [e["path"] for e in held["entries"]] == ["/late"]
  assert time.monotonic() - started < 5


def test_a_stream_that_fails_emits_down_event(admin, fake):
  fake.down = True
  failed = admin.get("/live/stream?after=2&wait=10&once=1")
  assert failed.status_code == 200
  ev, body = parse_sse(failed.text)[0]
  assert ev == "down" and "not answering" in body["error"]


def test_a_cancelled_ask_hangs_up_on_kelso_fe(ctl, fake):
  async def go():
    asking = asyncio.create_task(ctl.fe.recent(2, wait=10))
    await asyncio.sleep(0.1)
    assert fake.holding == 1
    asking.cancel()
    await asyncio.gather(asking, return_exceptions=True)
    return fake.holding, fake.hung_up

  assert run(go()) == (0, 1)


def test_a_browser_that_leaves_the_live_page_hangs_up_on_kelso_fe(admin, ctl, fake):
  """Drives the app as uvicorn would, with the browser going away mid-stream."""
  cookie = "; ".join(f"{k}={v}" for k, v in admin.cookies.items())
  scope = {
    "type": "http",
    "asgi": {"version": "3.0"},
    "http_version": "1.1",
    "method": "GET",
    "scheme": "https",
    "server": ("fe.test", 443),
    "client": ("127.0.0.1", 1),
    "root_path": "",
    "path": "/live/stream",
    "raw_path": b"/live/stream",
    "query_string": b"after=2&wait=10",
    "headers": [(b"host", b"fe.test"), (b"cookie", cookie.encode())],
  }

  async def go():
    sent, left = [], asyncio.Event()

    async def receive():
      if not sent:
        sent.append("request")
        return {"type": "http.request", "body": b"", "more_body": False}
      await left.wait()
      return {"type": "http.disconnect"}

    async def send(message):
      sent.append(message)

    serving = asyncio.create_task(ctl.admin(scope, receive, send))
    await asyncio.sleep(0.2)
    assert fake.holding == 1
    left.set()
    await asyncio.wait_for(serving, 2)
    return fake.holding, fake.hung_up

  assert run(go()) == (0, 1)


def test_hostile_request_text_is_escaped(admin, fake):
  fake.entries.append(
    entry(
      3, path="/" + HOSTILE, user_agent=HOSTILE, referer=HOSTILE, host="x" + HOSTILE
    )
  )
  page = admin.get("/rules/new?seq=3").text
  assert HOSTILE not in page and "&lt;script&gt;" in page
  # The stream sends JSON over SSE, and live.js only ever sets textContent.
  assert (
    admin.get("/live/stream?once=1")
    .headers["content-type"]
    .startswith("text/event-stream")
  )
  live_js = (Path(__file__).parent.parent / "ctl/static/js/live.js").read_text()
  assert "innerHTML" not in live_js and "insertAdjacentHTML" not in live_js


def test_a_row_prefills_the_builder_and_the_dry_run_says_how_many(admin, fake):
  page = admin.get("/rules/new?seq=2").text
  assert 'value="ip" checked' in page and 'value="path" checked' in page
  assert 'value="ua" checked' not in page and "is in 203.0.113.0/24" in page
  data = {
    "on": ["ip", "path"],
    "ip": "203.0.113.9",
    "path": "/wp-login.php",
    "path_op": "eq",
    "action": "drop",
    "mode": "log_only",
    "expiry": "1h",
  }
  tried = admin.post(
    "/rules/test", data=data, headers={"x-forwarded-for": "198.51.100.1"}
  )
  assert (
    'Would match <b class="mono">412</b> of <span class="mono">1000</span>'
    in tried.text
  )
  assert fake.tested[-1]["when"][1] == {
    "field": "path",
    "op": "eq",
    "value": "/wp-login.php",
  }
  assert "came from your address" not in tried.text
  mine = admin.post("/rules/test", data=data, headers={"x-forwarded-for": "127.0.0.1"})
  assert "3 of the matching requests came from your address, 127.0.0.1." in mine.text
  assert not fake.puts


def test_adding_a_rule_pushes_the_whole_list_and_keeps_it(admin, ctl, fake):
  data = {
    "on": "path",
    "path": "/wp-login.php",
    "action": "drop",
    "mode": "log_only",
    "expiry": "permanent",
  }
  assert admin.post("/rules", data=data).headers["location"] == "/rules"
  data["path"] = "/.env"
  admin.post("/rules", data=data)
  assert [len(p) for p in fake.puts] == [1, 2]
  assert fake.puts[-1] == ctl.store.rules()
  page = admin.get("/rules").text
  assert "drop /wp-login.php" in page and "drop /.env" in page and "permanent" in page


def test_kelso_fes_refusal_is_shown_as_it_said_and_nothing_is_kept(admin, ctl, fake):
  fake.refuse = 'rule r-1: when[0]: regex "(": missing closing )'
  data = {
    "on": "path",
    "path": "/x",
    "action": "drop",
    "mode": "log_only",
    "expiry": "1h",
  }
  refused = admin.post("/rules", data=data)
  assert refused.status_code == 400
  assert "rule r-1: when[0]: regex &#34;(&#34;: missing closing )" in refused.text
  assert ctl.store.rules() == []
  tested = admin.post("/rules/test", data=data)
  assert tested.status_code == 400 and "missing closing" in tested.text


def test_modes_order_and_removal_push_each_change(admin, ctl, fake):
  for path in ("/a", "/b"):
    admin.post(
      "/rules",
      data={
        "on": "path",
        "path": path,
        "action": "drop",
        "mode": "log_only",
        "expiry": "1h",
      },
    )
  a, b = (r["id"] for r in ctl.store.rules())
  page = admin.get("/rules").text
  assert f'data-confirm="Enforce {a}? From now on kelso-fe will drop /a."' in page
  admin.post(f"/rules/{a}/mode", data={"mode": "enforce"})
  assert ctl.store.rules()[0]["mode"] == "enforce" == fake.puts[-1][0]["mode"]
  admin.post(f"/rules/{b}/move", data={"to": "up"})
  assert (
    [r["id"] for r in fake.puts[-1]] == [b, a] == [r["id"] for r in ctl.store.rules()]
  )
  admin.post(f"/rules/{b}/move", data={"to": "up"})
  admin.post(f"/rules/{a}/delete")
  assert [r["id"] for r in fake.puts[-1]] == [b] == [r["id"] for r in ctl.store.rules()]


def test_rules_are_pushed_again_when_kelso_fe_restarts_or_comes_back(ctl, fake):
  rule = {
    "id": "r-a",
    "mode": "log_only",
    "action": "drop",
    "when": [{"field": "path", "op": "eq", "value": "/a"}],
  }
  ctl.store.replace([rule])
  run(ctl.stats())
  run(ctl.stats())
  assert fake.puts == [[rule]]
  fake.started_at = "2026-12-11T15:00:00.000Z"
  run(ctl.stats())
  assert fake.puts == [[rule], [rule]]
  fake.down = True
  with pytest.raises(Exception, match="not answering"):
    run(ctl.stats())
  fake.down = False
  run(ctl.stats())
  assert len(fake.puts) == 3


def test_a_change_while_kelso_fe_is_down_is_kept_and_pushed_later(admin, ctl, fake):
  fake.down = True
  data = {
    "on": "path",
    "path": "/x",
    "action": "drop",
    "mode": "log_only",
    "expiry": "1h",
  }
  assert admin.post("/rules", data=data).status_code == 303
  assert len(ctl.store.rules()) == 1 and not fake.puts
  page = admin.get("/rules")
  assert page.status_code == 200 and "kelso-fe is not answering" in page.text
  assert "kelso-fe unreachable" in admin.get("/live").text
  assert admin.get("/live/stats").json()["error"]
  fake.down = False
  admin.get("/live")
  assert fake.puts == [ctl.store.rules()]


def test_the_theme_switch_is_kept(admin, ctl):
  assert (
    admin.post("/theme", data={"theme": "dark", "next": "/rules"}).headers["location"]
    == "/rules"
  )
  assert "/static/themes/dark.css?v=" in admin.get("/rules").text
  assert (
    admin.post("/theme", data={"theme": "x", "next": "//evil.test"}).headers["location"]
    == "/live"
  )


def test_the_stream_starts_over_when_kelso_fe_has_restarted(admin, fake):
  _, first = parse_sse(admin.get("/live/stream?once=1").text)[0]
  assert first["started_at"] == fake.started_at and not first["reset"]
  old = first["started_at"]
  fake.started_at = "2026-12-11T15:00:00.000Z"
  fake.entries = [entry(1, path="/after-restart")]
  ev, again = parse_sse(
    admin.get(f"/live/stream?after=2&wait=10&started={old}&once=1").text
  )[0]
  assert ev == "batch" and again["reset"] and again["started_at"] == fake.started_at
  assert [e["path"] for e in again["entries"]] == ["/after-restart"]
  same = admin.get(f"/live/stream?after=1&wait=1&started={fake.started_at}&once=1")
  assert same.text == ": keepalive\n\n"


def test_dev_mode_cookie_is_not_marked_secure(tmp_path, fake):
  db.migrate(tmp_path / "controller.db")
  ctl = Controller(
    Config(data_dir=tmp_path, admin_password=ADMIN_PASSWORD, dev_mode=True),
    fe_transport=fake.transport(),
  )
  try:
    c = client(ctl)
    resp = c.post("/sign-in", data={"password": ADMIN_PASSWORD})
    assert resp.status_code == 303
    cookie_hdr = resp.headers["set-cookie"]
    assert "kelso_fe_admin=" in cookie_hdr and "Secure" not in cookie_hdr
  finally:
    run(ctl.fe.close())
    ctl.close()


def test_concurrent_wrong_sign_ins_cannot_bypass_throttle(ctl):
  import httpx2

  async def go():
    async with httpx2.AsyncClient(
      transport=httpx2.ASGITransport(app=ctl.admin),
      base_url="https://fe.test",
      headers={"origin": "https://fe.test"},
    ) as c:
      responses = await asyncio.gather(
        *(c.post("/sign-in", data={"password": f"bad-{i}"}) for i in range(15))
      )
      return [r.status_code for r in responses]

  codes = run(go())
  assert codes.count(401) == 10 and codes.count(429) == 5


def test_concurrent_rule_mutations_do_not_drop_edits(ctl, fake):
  async def go():
    await asyncio.gather(
      *(
        ctl.mutate(
          lambda listed, i=i: (
            listed
            + [
              {
                "id": f"r-{i}",
                "mode": "log_only",
                "action": "drop",
                "when": [{"field": "path", "op": "eq", "value": f"/{i}"}],
              }
            ],
            None,
          )
        )
        for i in range(5)
      )
    )

  run(go())
  assert {r["id"] for r in ctl.store.rules()} == {f"r-{i}" for i in range(5)}
  assert len(fake.puts[-1]) == 5
