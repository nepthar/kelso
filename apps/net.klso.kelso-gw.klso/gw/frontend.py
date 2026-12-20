"""The frontend is the proxy unit in front of this one. This module sends it the
whole desired state and reads back its status, recent requests and counts.
"""

import http.client
import json
import select
import threading

CONTROL = ("proxy", 8003)
# The frontend sets it on every request through 443. A route whose upstream is
# the gateway itself would otherwise publish the admin page there.
PUBLIC_HEADER = "X-Kelso-Gw-Public"
# The frontend's admin listener sets it to the link key: the admin service
# answers nothing without it.
ADMIN_HEADER = "X-Kelso-Gw-Admin"
# lan or internet, decided by the frontend on every request it sends here.
ORIGIN_HEADER = "X-Kelso-Gw-Origin"
# On an answer to the frontend, which takes it off. "1": this may be a guess, so
# it counts toward a lockdown: a login path, a wrong password or a token the app
# refuses. "0": a lockdown refused it, so it counts nowhere.
LOGIN_HEADER = "X-Kelso-Gw-Login"
COUNT_HEADER = "X-Kelso-Gw-Count"
# Where Cloudflare Tunnel puts the visitor's address.
CONNECTOR_ADDRESS = "CF-Connecting-IP"


class Unreachable(RuntimeError): ...


class Refused(RuntimeError): ...


def config_document(
  loaded_apps,
  access,
  domains: dict[str, str],
  sign_in_domain: str,
  auth_host: str,
  settings: dict,
  connectors,
  rules: list[dict],
  lockdowns: dict[str, str],
  carried=lambda name: False,
) -> dict:
  """`carried` is whether the relay may be sent a name: lookups decides."""
  hosts = []
  for app in loaded_apps.values():
    for route in app.routes.values():
      # Stored before the sign-in host took this name: the sign-in host wins.
      if route.host == auth_host:
        continue
      allowed = access(app.id, route.host)
      sign_in = route.sign_in
      hosts.append(
        {
          "host": route.host,
          "app": app.id,
          "paused": allowed.paused,
          "upstream": route.upstream,
          "ask": allowed.auth or bool(sign_in.login_paths),
          "auth": allowed.auth,
          "take": list(sign_in.header_names),
          # The operator's one switch for the whole internet overrides each host's.
          "internet": allowed.internet and not settings.get("internet_off"),
        }
      )
  hosts.sort(key=lambda h: h["host"])
  relay = relay_document(settings)
  if relay:
    relay["names"] = [name for name in offered(hosts, auth_host) if carried(name)]
  return {
    "domains": [
      {"name": name, "dns_token": token} for name, token in sorted(domains.items())
    ],
    "auth_host": auth_host,
    "direct_internet": bool(settings.get("direct_internet"))
    and not settings.get("internet_off"),
    "hosts": hosts,
    "relay": relay,
    "connectors": [
      {
        "name": c["name"],
        "server_name": f"{c['label']}.{sign_in_domain}",
        "address_header": CONNECTOR_ADDRESS,
      }
      for c in connectors
      if sign_in_domain
    ],
    "rules": rules,
    "lockdowns": lockdowns,
  }


def offered(hosts: list[dict], auth_host: str) -> list[str]:
  """The names served to the internet: hosts with Internet on, and the
  sign-in host when one of them uses it."""
  names = {h["host"] for h in hosts if h["internet"]}
  if any(h["internet"] and h["auth"] for h in hosts):
    names.add(auth_host)
  return sorted(names)


def relay_document(settings: dict) -> dict | None:
  address = settings.get("relay_address")
  if not address:
    return None
  relay = {"address": address, "key": settings["relay_key"]}
  if settings.get("relay_limit"):
    relay["limit"] = int(settings["relay_limit"])
  return relay


class Frontend:
  """Blocking: call from a worker thread, and `push` from one at a time."""

  def __init__(self, link_key: str, *, transport=None):
    self._link_key = link_key
    self._worker = threading.local()
    self._transport = transport
    self.revision = 0
    # The revision it took last, and its instance then; None until known.
    self.applied: int | None = None
    self.instance: str | None = None
    # Why the last push failed, for the operator; empty when it took.
    self.error = ""
    # A change it has not had, because it did not answer.
    self.undelivered = False
    # The instance that refused the last push: sending it again gets the same.
    self.refused_by: str | None = None
    self.status: dict | None = None
    self.unreachable = ""
    self.ack = ""

  def _http(self, method, path, payload):
    # Workers run concurrently. Each can reuse its own keep-alive connection.
    headers = {"Authorization": f"Bearer {self._link_key}"}
    body = None
    if payload is not None:
      body = json.dumps(payload).encode()
      headers["Content-Type"] = "application/json"
    conn = getattr(self._worker, "conn", None)
    if conn is None:
      conn = self._worker.conn = http.client.HTTPConnection(*CONTROL, timeout=5)
    # No response is outstanding. Readability here usually means idle EOF.
    if conn.sock is not None and select.select([conn.sock], [], [], 0)[0]:
      conn.close()
    # A peer can still close between the check and the write. Never replay
    # /drain: denial counts are consumed even if the response is lost.
    retry = conn.sock is not None and (
      method in ("GET", "PUT") or (method, path) == ("POST", "/rules/preview")
    )
    while True:
      try:
        conn.request(method, path, body=body, headers=headers)
        response = conn.getresponse()
        return response.status, json.loads(response.read() or b"{}")
      except (BrokenPipeError, ConnectionResetError, http.client.RemoteDisconnected):
        conn.close()
        if not retry:
          raise
        retry = False
      except (OSError, http.client.HTTPException, ValueError):
        conn.close()
        raise

  def call(self, method: str, path: str, payload=None) -> dict:
    try:
      if self._transport is not None:
        status, body = self._transport(method, path, payload)
      else:
        status, body = self._http(method, path, payload)
    except (OSError, http.client.HTTPException, ValueError) as e:
      raise Unreachable(f"the frontend did not answer: {e}") from e
    if status == 401:
      raise Refused(
        "the frontend does not take this unit's link key; run `kelso restart kelso-gw`"
      )
    if status >= 400:
      raise Refused(body.get("error") or f"the frontend answered {status}")
    return body

  # `resync` is a push of what the frontend should already have, not a change.
  def push(self, desired: dict, resync: bool = False) -> str:
    self.revision += 1
    try:
      taken = self.call("PUT", "/config", {"revision": self.revision} | desired)
    except Refused as e:
      self.error = f"Saved, but the frontend refused it and keeps what it had: {e}"
      self.undelivered = False
      self.refused_by = (self.status or {}).get("instance")
    except Unreachable as e:
      self.undelivered, self.refused_by = True, None
      if resync:
        self.unreachable = str(e)
        return ""
      self.error = f"Saved, but {e}. It gets the change when it answers again."
    else:
      self.applied, self.instance, self.error = taken["revision"], None, ""
      self.undelivered, self.refused_by = False, None
    return self.error

  def refresh_status(self) -> dict | None:
    try:
      status = self.call("GET", "/status")
    except (Unreachable, Refused) as e:
      self.unreachable = str(e)
      return None
    self.status, self.unreachable = status, ""
    # The frontend outlives a restart of this unit: never send it a revision
    # it has seen.
    self.revision = max(self.revision, status.get("revision") or 0)
    return status

  def stale(self) -> bool:
    status = self.refresh_status()
    if status is None or status.get("instance") == self.refused_by:
      return False
    if (
      self.undelivered or self.applied is None or status.get("revision") != self.applied
    ):
      return True
    self.instance = self.instance or status.get("instance")
    return status.get("instance") != self.instance

  def drain(self) -> dict:
    return self.call("POST", "/drain", {"ack": self.ack})

  # A cursor is "" or the one the last call returned. It names the instance:
  # a restarted frontend numbers its requests from 1 again.
  def recent(self, cursor: str, show: str = "all") -> tuple[dict, str]:
    instance, _, after = cursor.partition(":")
    found = self.call("GET", f"/recent?show={show}&after={after or 0}")
    if found["instance"] != instance:
      if int(after or 0):
        found = self.call("GET", f"/recent?show={show}&after=0")
      after = 0
    last = max((r["id"] for r in found["requests"]), default=int(after or 0))
    return found, f"{found['instance']}:{last}"
