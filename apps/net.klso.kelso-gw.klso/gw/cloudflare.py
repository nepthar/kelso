"""Cloudflare records for domain setup.
https://developers.cloudflare.com/api/resources/dns/subresources/records/
"""

import asyncio
import http.client
import json
import urllib.error
import urllib.request
from enum import StrEnum
from typing import NamedTuple
from urllib.parse import urlencode

from lookups import Property

API = "https://api.cloudflare.com/client/v4"
SECONDS = 15
PER_PAGE = 100
# The most a list of zones takes, unlike one of records.
ZONES_PER_PAGE = 50
PERMISSIONS = (
  "The domain's token needs the permissions Zone, Zone, Read and Zone, DNS, Edit "
  "for its zone. To turn off Universal SSL, add Zone, SSL and Certificates, Edit. "
  "Add domain replaces the token."
)


class Failed(Exception):
  """Why Cloudflare could not be asked or refused, for the operator to read."""


class Denied(Failed):
  pass


class UniversalSSL(StrEnum):
  ON = "on"
  OFF = "off"
  UNKNOWN = "unknown"


class Zone(NamedTuple):
  id: str
  name: str


MARK = "Managed by Kelso gateway"


class Address(NamedTuple):
  kind: str
  content: str
  id: str = ""
  proxied: bool = False
  comment: str = ""


class Listed(NamedTuple):
  id: str
  says: Property


def transport(method: str, path: str, token: str, body: dict | None):
  """The answer's HTTP status and body."""
  request = urllib.request.Request(
    API + path,
    method=method,
    data=None if body is None else json.dumps(body).encode(),
    headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
  )
  try:
    with urllib.request.urlopen(request, timeout=SECONDS) as response:
      return response.status, response.read(1 << 20)
  except urllib.error.HTTPError as e:
    with e:
      return e.code, e.read(1 << 20)


class Cloudflare:
  def __init__(self, token: str, transport=transport):
    self._token, self._transport = token, transport

  async def _call(self, method: str, path: str, body: dict | None = None) -> dict:
    try:
      status, raw = await asyncio.to_thread(
        self._transport, method, path, self._token, body
      )
    except (OSError, http.client.HTTPException) as e:
      raise Failed(f"Cloudflare could not be reached: {e or type(e).__name__}") from e
    except ValueError:
      # Its text quotes the header, and so the token.
      raise Failed(
        "The domain's Cloudflare token has characters no token has. Add domain "
        "replaces it."
      ) from None
    try:
      answer = json.loads(raw)
    except ValueError:
      answer = {}
    if status < 400 and answer.get("success"):
      return answer
    said = "; ".join(
      f"{e.get('message')} (code {e.get('code')})" for e in answer.get("errors") or []
    )
    problem = f"Cloudflare refused: {said or f'HTTP {status}'}."
    if status in (401, 403):
      raise Denied(f"{problem} {PERMISSIONS}")
    raise Failed(problem)

  async def zones(self) -> list[Zone]:
    """The active zones whose DNS records this token may change."""
    query = urlencode({"status": "active", "per_page": ZONES_PER_PAGE})
    found = (await self._call("GET", f"/zones?{query}"))["result"]
    zones = sorted(
      (
        Zone(z["id"], z["name"].lower())
        for z in found
        # Cloudflare lists a zone the token may only read, too.
        if "#dns_records:edit" in (z.get("permissions") or ())
      ),
      key=lambda z: z.name,
    )
    if not zones:
      raise Failed(
        "This token may change DNS records in no active Cloudflare zone. "
        "It needs the permissions Zone, Zone, Read and Zone, DNS, Edit."
      )
    return zones

  async def zone(self, domain: str) -> Zone:
    """The zone holding domain: its own, or a parent's."""
    name = domain
    while "." in name:
      query = urlencode({"name": name, "status": "active"})
      for found in (await self._call("GET", f"/zones?{query}"))["result"]:
        if found["name"].lower() == name:
          return Zone(found["id"], name)
      name = name.partition(".")[2]
    raise Failed(
      f"This token reaches no active Cloudflare zone holding {domain}. {PERMISSIONS}"
    )

  async def universal_ssl(self, zone: Zone) -> UniversalSSL:
    try:
      answer = await self._call("GET", f"/zones/{zone.id}/ssl/universal/settings")
    except Denied:
      return UniversalSSL.UNKNOWN
    match (answer.get("result") or {}).get("enabled"):
      case True:
        return UniversalSSL.ON
      case False:
        return UniversalSSL.OFF
      case _:
        raise Failed(f"Cloudflare did not report Universal SSL for {zone.name}.")

  async def disable_universal_ssl(self, zone: Zone) -> None:
    await self._call(
      "PATCH", f"/zones/{zone.id}/ssl/universal/settings", {"enabled": False}
    )

  async def caa(self, zone: Zone, domain: str) -> list[Listed]:
    query = urlencode({"type": "CAA", "name": domain, "per_page": PER_PAGE})
    found = (await self._call("GET", f"/zones/{zone.id}/dns_records?{query}"))["result"]
    if len(found) >= PER_PAGE:
      raise Failed(f"{domain} has too many CAA records to show here.")
    # What is listed may be deleted, so nothing else may slip in.
    return [
      Listed(
        r["id"],
        Property(int(r["data"]["flags"]), r["data"]["tag"].lower(), r["data"]["value"]),
      )
      for r in found
      if r["type"] == "CAA" and r["name"].lower() == domain
    ]

  async def addresses(self, zone: Zone, domain: str) -> list[Address]:
    name = f"*.{domain}"
    query = urlencode({"name": name, "per_page": PER_PAGE})
    found = (await self._call("GET", f"/zones/{zone.id}/dns_records?{query}"))["result"]
    if len(found) >= PER_PAGE:
      raise Failed(f"{name} has too many records to show here.")
    return [
      Address(r["type"], r["content"], r["id"], r["proxied"], r.get("comment") or "")
      for r in found
      if r["name"].lower() == name and r["type"] in ("A", "AAAA", "CNAME")
    ]

  async def write(
    self,
    zone: Zone,
    domain: str,
    ours: Property | None,
    *,
    add: bool,
    change: str | None,
    remove: list[str],
    addresses: list[Address],
  ) -> None:
    """All of it or none: Cloudflare runs a batch in one transaction."""
    record = {"type": "CAA", "name": domain, "data": ours and ours._asdict()}
    batch = {
      "deletes": [{"id": record} for record in remove],
      "patches": [{"id": change, **record}] if change else [],
      "posts": [{"ttl": 1, **record}] if add else [],
    }
    batch["posts"].extend(
      {
        "type": a.kind,
        "name": f"*.{domain}",
        "content": a.content,
        "proxied": False,
        "ttl": 1,
        "comment": MARK,
      }
      for a in addresses
    )
    await self._call(
      "POST",
      f"/zones/{zone.id}/dns_records/batch",
      {what: records for what, records in batch.items() if records},
    )
