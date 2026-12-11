"""A kelso-fe that answers the control API from canned data and records what it is sent.

It does not match rules: `test_answer` is what rules_test says, whatever is asked.
It is an ASGI app, so the controller's client reaches it through httpx2's
ASGITransport, in the same task: cancelling the client cancels the fake.
"""

import asyncio
import json
import time
from urllib.parse import parse_qsl

import httpx2

FIREFOX = (
  "Mozilla/5.0 (Macintosh; Intel Mac OS X 14.5; rv:132.0) Gecko/20100101 Firefox/132.0"
)


def entry(seq, **over):
  return {
    "seq": seq,
    "time": "2026-12-11T14:03:07.412Z",
    "ip": "203.0.113.9",
    "host": "photos.example.com",
    "method": "POST",
    "path": "/wp-login.php",
    "query": "",
    "status": 403,
    "duration_ms": 0.21,
    "user_agent": "python-requests/2.31",
    "accept_language": "",
    "referer": "",
    "rule_id": "",
    "rule_action": "",
    "rule_mode": "",
  } | over


class FakeFe:
  def __init__(self):
    self.down = False
    self.refuse = ""
    self.calls: list[tuple[str, str]] = []
    self.puts: list[list[dict]] = []
    self.tested: list[dict] = []
    self.holding = 0
    self.hung_up = 0
    self.entries = [
      entry(
        1,
        ip="192.168.1.40",
        method="GET",
        path="/",
        status=200,
        user_agent=FIREFOX,
        accept_language="en-GB",
        rule_id="",
      ),
      entry(2, rule_id="r-3f9a", rule_action="drop", rule_mode="enforce"),
    ]
    self.started_at = "2026-12-11T14:02:11.123Z"
    self.test_answer = {
      "tested": 1000,
      "matched": 412,
      "seqs": [2],
      "ips": {"203.0.113.9": 400, "127.0.0.1": 3},
    }

  def stats(self):
    rules = self.puts[-1] if self.puts else []
    return {
      "active_conns": 3,
      "total_conns": 1841,
      "refused_conns": 2,
      "dropped": 17,
      "forced_auth": 1,
      "bytes_in": 123456,
      "bytes_out": 9876543,
      "routes": 4,
      "ip_lists": {"allow": 1, "drop": 0, "auth": 0},
      "relay": {"addr": "", "connected": False},
      "started_at": self.started_at,
      "rules": [
        {
          "id": r["id"],
          "mode": r["mode"],
          "action": r["action"],
          "hits": 7,
          "expired": False,
        }
        for r in rules
      ],
    }

  def transport(self):
    return httpx2.ASGITransport(app=self)

  def add(self, **over):
    """Records one more request, as a live one finishing would."""
    self.entries.append(entry(self.entries[-1]["seq"] + 1, **over))

  async def _recent(self, query):
    after = int(query.get("after", "0"))
    wait = float(query.get("wait", "0s").rstrip("s"))
    started = query.get("started", "")
    reset = bool(started) and started != self.started_at
    if reset:
      after = 0
      wait = 0.0
    deadline = time.monotonic() + wait
    self.holding += 1
    try:
      while (
        not any(e["seq"] > after for e in self.entries) and time.monotonic() < deadline
      ):
        await asyncio.sleep(0.01)
    except asyncio.CancelledError:
      self.hung_up += 1
      raise
    finally:
      self.holding -= 1
    return 200, {
      "entries": [dict(e) for e in self.entries if e["seq"] > after],
      "started_at": self.started_at,
      "reset": reset,
    }

  async def answer(self, method, path, query, payload):
    if self.down:
      raise httpx2.ConnectError("[Errno 61] Connection refused")
    if self.refuse and method != "GET":
      return 400, {"error": self.refuse}
    if (method, path) == ("GET", "/v1/stats"):
      return 200, self.stats()
    if (method, path) == ("GET", "/v1/recent"):
      return await self._recent(query)
    if (method, path) == ("PUT", "/v1/conf_rules"):
      self.puts.append(payload["rules"])
      return 200, {"rules": len(payload["rules"])}
    if (method, path) == ("POST", "/v1/rules_test"):
      self.tested.append(payload["rule"])
      return 200, self.test_answer
    return 404, {"error": "not found"}

  async def __call__(self, scope, receive, send):
    body = b""
    while (message := await receive())["type"] == "http.request":
      body += message.get("body", b"")
      if not message.get("more_body"):
        break
    path, raw = scope["path"], scope["query_string"].decode()
    self.calls.append((scope["method"], path + (f"?{raw}" if raw else "")))
    query = dict(parse_qsl(raw, keep_blank_values=True))
    status, answer = await self.answer(
      scope["method"], path, query, json.loads(body or b"null")
    )
    await send(
      {
        "type": "http.response.start",
        "status": status,
        "headers": [(b"content-type", b"application/json")],
      }
    )
    await send({"type": "http.response.body", "body": json.dumps(answer).encode()})
