"""A client for kelso-fe's control socket: its stats and recent requests, and the rules pushed to it."""

import httpx2

TIMEOUT = 5
WAIT_MAX = 30


class Down(RuntimeError):
  """kelso-fe did not answer, or answered something this controller cannot use."""


class Refused(ValueError):
  """kelso-fe refused what it was sent (a 400); the message is its own `error`."""


class Fe:
  """kelso-fe at `socket_path`, or `transport` in its place, for tests."""

  def __init__(self, socket_path: str, transport=None):
    self.socket_path = socket_path
    self._client = httpx2.AsyncClient(
      transport=transport or httpx2.AsyncHTTPTransport(uds=socket_path),
      base_url="http://kelso-fe",
      timeout=TIMEOUT,
    )

  async def _ask(self, method: str, path: str, payload=None, **params) -> dict:
    timeout = params.pop("timeout", TIMEOUT)
    try:
      response = await self._client.request(
        method, path, json=payload, params=params or None, timeout=timeout
      )
      body = response.json()
    except (httpx2.TransportError, ValueError) as e:
      raise Down(f"kelso-fe is not answering on {self.socket_path}: {e}") from e
    if response.status_code == 400:
      raise Refused(body.get("error") or "kelso-fe refused it and gave no reason")
    if response.status_code != 200:
      raise Down(f"kelso-fe answered {response.status_code} to {method} {path}")
    return body

  async def stats(self) -> dict:
    return await self._ask("GET", "/v1/stats")

  async def recent(
    self,
    after: int | None = None,
    wait: int | None = None,
    started: str = "",
  ) -> dict:
    """Recorded requests past `after`, oldest first, with `started_at` and `reset`.

    With `wait` (seconds, and `after`), kelso-fe holds the answer until a
    request is recorded or `started` no longer matches its `started_at`.
    """
    params = {} if after is None else {"after": after}
    if started:
      params["started"] = started
    if wait and after is not None:
      wait = min(wait, WAIT_MAX)
      params |= {"wait": f"{wait}s", "timeout": wait + TIMEOUT}
    body = await self._ask("GET", "/v1/recent", **params)
    return {
      "entries": body["entries"],
      "started_at": body.get("started_at", ""),
      "reset": bool(body.get("reset", False)),
    }

  async def put_rules(self, rules: list[dict]) -> int:
    return (await self._ask("PUT", "/v1/conf_rules", {"rules": rules}))["rules"]

  async def test_rule(self, rule: dict) -> dict:
    """How `rule` would have matched the recent requests: tested, matched, seqs, ips."""
    return await self._ask("POST", "/v1/rules_test", {"rule": rule})

  async def close(self) -> None:
    await self._client.aclose()
