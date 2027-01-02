import asyncio
import http.client
import io
import socket

import dns.message
import dns.rcode
import dns.rrset
import lookups
import pytest
from conftest import ACME_ACCOUNT, ACME_DIRECTORY, CA, GOOD_CAA, look, set_network

ACCT = "https://acme-v02.api.letsencrypt.org/acme/acct/42"
GOOD = f'"letsencrypt.org; validationmethods=dns-01; accounturi={ACCT}"'
OK = {"records": [f"0 issue {GOOD}"]}
ZONE = {
  "ok.test": {"records": [f"0 issue {GOOD}", '0 iodef "mailto:a@ok.test"']},
  "deep.sub.climb.test": {},  # NOERROR, no CAA
  "climb.test": OK,
  "x.stop.test": {"records": ['0 issue "letsencrypt.org"']},
  "stop.test": OK,
  "nomethods.test": {"records": [f'0 issue "letsencrypt.org; accounturi={ACCT}"']},
  "http.test": {
    "records": [
      f'0 issue "letsencrypt.org; validationmethods=dns-01,http-01; accounturi={ACCT}"'
    ]
  },
  "otheracct.test": {
    "records": [
      '0 issue "letsencrypt.org; validationmethods=dns-01; accounturi=https://x/acct/1"'
    ]
  },
  "nobody.test": {"records": ['0 issue ";"']},
  "twoca.test": {
    "records": [
      f"0 issue {GOOD}",
      f'0 issue "pki.goog; validationmethods=dns-01; accounturi={ACCT}"',
    ]
  },
  "twoca-open.test": {"records": [f"0 issue {GOOD}", '0 issue "pki.goog"']},
  "wildonly.test": {"records": [f"0 issuewild {GOOD}"]},
  "wild.test": {"records": ['0 issue ";"', f"0 issuewild {GOOD}"]},
  "wildbad.test": {"records": [f"0 issue {GOOD}", '0 issuewild "letsencrypt.org"']},
  "wildopenissue.test": {"records": ['0 issue "pki.goog"', f"0 issuewild {GOOD}"]},
  "wildnoissuer.test": {"records": [f"0 issue {GOOD}", '0 issuewild ";"']},
  "dupmethods.test": {
    "records": [
      '0 issue "letsencrypt.org; validationmethods=http-01; '
      f'validationmethods=dns-01; accounturi={ACCT}"'
    ]
  },
  "dupaccount.test": {
    "records": [
      '0 issue "letsencrypt.org; accounturi=https://x/acct/9; '
      f'accounturi={ACCT}; validationmethods=dns-01"'
    ]
  },
  "uppertags.test": {
    "records": [
      f'0 issue "letsencrypt.org; ValidationMethods=dns-01; AccountURI={ACCT}"'
    ]
  },
  "servfail.test": {"unread": "192.0.2.53 answered SERVFAIL"},
  "critical.test": {"records": [f"0 issue {GOOD}", '128 tbs "x"']},
  "malformed.test": {"records": ['0 issue "letsencrypt.org; dns-01"']},
  "sub.servfailclimb.test": {},
  "servfailclimb.test": {"unread": "192.0.2.53 answered SERVFAIL"},
  "cname.ok.test": {"raw": [("cname.ok.test.", "CNAME", "relay.evil.test.")]},
  "dangling.ok.test": {
    "rcode": dns.rcode.NXDOMAIN,
    "raw": [("dangling.ok.test.", "CNAME", "missing.evil.test.")],
  },
  "dname.ok.test": {"raw": [("dname.ok.test.", "DNAME", "evil.test.")]},
  "wrongowner.test": {"raw": [("other.test.", "CAA", f"0 issue {GOOD}")]},
  "space-method.test": {
    "records": [
      f'0 issue "letsencrypt.org; validationmethods=dns-01, dns-01; accounturi={ACCT}"'
    ]
  },
  "alias.test": {
    "raw": [("alias.test.", "CNAME", "relay.test."), ("relay.test.", "A", "192.0.2.1")]
  },
  "relay.test": {
    "raw": [("relay.test.", "A", "203.0.113.1"), ("relay.test.", "AAAA", "2001:db8::1")]
  },
}


def zone(names: dict):
  async def ask(node, kind):
    answer = dns.message.make_response(dns.message.make_query(node, kind))
    found = names.get(node)
    if found is None:
      answer.set_rcode(dns.rcode.NXDOMAIN)
      return answer
    if "unread" in found:
      raise lookups.Unread(found["unread"])
    answer.set_rcode(found.get("rcode", dns.rcode.NOERROR))
    raw = [(f"{node}.", "CAA", r) for r in found.get("records", [])] + found.get(
      "raw", []
    )
    for owner, rdtype, rdata in raw:
      if kind == "CAA" or rdtype in (kind, "CNAME"):
        answer.answer.append(dns.rrset.from_text(owner, 300, "IN", rdtype, rdata))
    return answer

  return ask


@pytest.mark.parametrize(
  "name, want",
  [
    ("ok.test", ""),
    ("a.ok.test", ""),
    ("deep.sub.climb.test", ""),
    (
      "x.stop.test",
      'change x.stop.test. CAA 0 issue "letsencrypt.org" to x.stop.test. CAA 0 issue '
      f'"letsencrypt.org; validationmethods=dns-01; accounturi={ACCT}"',
    ),
    (
      "none.test",
      'add none.test. CAA 0 issue "letsencrypt.org; validationmethods=dns-01; '
      f'accounturi={ACCT}"',
    ),
    ("nomethods.test", "without dns-01"),
    ("http.test", "without dns-01"),
    ("otheracct.test", f"to an account other than {ACCT}"),
    ("nobody.test", "does not let letsencrypt.org issue"),
    (
      "twoca.test",
      "only letsencrypt.org is trusted to enforce validationmethods and accounturi; "
      'remove twoca.test. CAA 0 issue "pki.goog;',
    ),
    ("dupmethods.test", '"validationmethods" appears twice'),
    ("dupaccount.test", '"accounturi" appears twice'),
    ("uppertags.test", '"ValidationMethods" must be lowercase'),
    ("twoca-open.test", "lets pki.goog issue"),
    ("*.wildonly.test", 'no "issue" property'),
    ("*.wild.test", ""),
    ("a.wild.test", "does not let letsencrypt.org issue"),
    ("*.wildbad.test", 'change wildbad.test. CAA 0 issuewild "letsencrypt.org"'),
    ("a.wildbad.test", ""),
    ("*.wildopenissue.test", "lets pki.goog issue"),
    ("*.wildnoissuer.test", "add wildnoissuer.test. CAA 0 issuewild"),
    ("a.wildnoissuer.test", ""),
    ("servfail.test", "answered SERVFAIL"),
    ("sub.servfailclimb.test", "answered SERVFAIL"),
    ("critical.test", "unknown critical property"),
    ("cname.ok.test", "is a CNAME to relay.evil.test"),
    ("dangling.ok.test", "is a CNAME to missing.evil.test"),
    ("dname.ok.test", "is under a DNAME to evil.test"),
    ("wrongowner.test", "has no CAA record"),
    ("space-method.test", "without dns-01"),
    ("malformed.test", "cannot read"),
  ],
)
def test_caa_records_keep_certificates_to_the_gateway(name, want):
  try:
    asyncio.run(lookups.check_caa(zone(ZONE), name, "letsencrypt.org", ACCT))
    problem = ""
  except (lookups.Wrong, lookups.Unread) as e:
    problem = str(e)
  assert want in problem and bool(want) == bool(problem), problem


def test_the_record_it_asks_for_passes():
  record = lookups.record("example.test", "letsencrypt.org", ACCT)
  ask = zone({"example.test": {"records": [record.removeprefix("example.test. CAA ")]}})
  for name in ("example.test", "*.example.test", "a.b.example.test"):
    asyncio.run(lookups.check_caa(ask, name, "letsencrypt.org", ACCT))


def test_a_record_that_cannot_be_read_is_unknown_not_wrong():
  found = lookups.Lookups(ask=zone(ZONE), identity=lambda _: "letsencrypt.org")

  def state(name):
    question = ("caa", name, "letsencrypt.org", ACCT)
    asyncio.run(found.look([question]))
    return found._found[question]["state"]

  assert state("servfail.test") == "unknown"
  # An alias is the operator's to change, as a missing record is.
  assert state("cname.ok.test") == "wrong"
  assert state("none.test") == "wrong" and state("ok.test") == "ok"


def test_public_dns_tries_each_server_and_fails_closed(monkeypatch):
  monkeypatch.setattr(lookups, "SERVER_SECONDS", 0.2)

  class Server(asyncio.DatagramProtocol):
    def connection_made(self, transport):
      self.transport = transport

    def datagram_received(self, data, addr):
      query = dns.message.from_wire(data)
      answer = dns.message.make_response(query)
      if query.question[0].name.to_text() == "servfail.test.":
        answer.set_rcode(dns.rcode.SERVFAIL)
      self.transport.sendto(answer.to_wire(), addr)

  async def run():
    loop = asyncio.get_running_loop()
    silent = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    silent.bind(("127.0.0.1", 0))
    transport, _ = await loop.create_datagram_endpoint(
      Server, local_addr=("127.0.0.1", 0)
    )
    port = transport.get_extra_info("sockname")[1]
    try:
      answer = await lookups.ask_public("ok.test", "CAA", ["127.0.0.1"], port)
      assert answer.rcode() == dns.rcode.NOERROR
      with pytest.raises(lookups.Unread, match="answered SERVFAIL"):
        await lookups.ask_public("servfail.test", "CAA", ["127.0.0.1"], port)
      with pytest.raises(lookups.Unread, match="127.0.0.1: "):
        await lookups.ask_public(
          "ok.test", "CAA", ["127.0.0.1"], silent.getsockname()[1]
        )
    finally:
      transport.close()
      silent.close()

  asyncio.run(run())


def test_addresses_shown_follow_an_alias_and_the_lan_has_its_own_time():
  async def lan(name):
    await asyncio.sleep(60)

  found = lookups.Lookups(ask=zone(ZONE), lan=lan)
  asked = [("web", "alias.test"), ("web", "relay.test"), ("web", "none.test")]
  asyncio.run(found.look(asked))
  assert found._found[asked[0]]["addresses"] == ["192.0.2.1"]
  assert found._found[asked[1]]["addresses"] == ["203.0.113.1", "2001:db8::1"]
  assert found._found[asked[2]] == {"name": "none.test", "addresses": [], "error": ""}


def test_the_lan_lookup_does_not_wait_for_the_internet(monkeypatch):
  monkeypatch.setattr(lookups, "LAN_SECONDS", 0.05)
  monkeypatch.setattr(lookups, "ANSWER_SECONDS", 0.05)

  async def never(*_):
    await asyncio.sleep(60)

  async def lan(name):
    return ["10.0.0.7", "10.0.0.7"]

  found = lookups.Lookups(ask=never, lan=lan)
  asyncio.run(found.look([("web", "a.test"), ("lan", "a.test")]))
  assert found._found[("web", "a.test")]["error"] == "no answer in time"
  assert found._found[("lan", "a.test")]["addresses"] == ["10.0.0.7"]
  found = lookups.Lookups(ask=never, lan=never)
  asyncio.run(found.look([("lan", "a.test")]))
  assert found._found[("lan", "a.test")]["error"] == "no answer in time"


def test_an_answer_is_asked_again_in_a_minute_until_it_needs_nothing_then_hourly():
  names = {"example.test": {}}
  asked = []
  inner = zone(names)

  async def ask(node, kind):
    asked.append(node)
    return await inner(node, kind)

  found = lookups.Lookups(ask=ask)
  question = ("caa", "example.test", "letsencrypt.org", ACCT)
  asyncio.run(found.look([question], now=0))
  asyncio.run(found.look([question], now=59))
  assert asked == ["example.test", "test"]
  asyncio.run(found.look([question], now=60))
  assert len(asked) == 4 and found._found[question]["state"] == "wrong"
  names["example.test"] = OK
  asyncio.run(found.look([question], now=120))
  asyncio.run(found.look([question], now=120 + 3599))
  assert len(asked) == 5 and found._found[question]["state"] == "ok"
  asyncio.run(found.look([question], now=120 + 3600))
  assert len(asked) == 6
  # A question no longer asked is forgotten, so asking it again looks afresh.
  asyncio.run(found.look([], now=121 + 3600))
  assert not found._found and not found._due


def test_what_is_asked_follows_the_ca_and_the_account():
  found = lookups.Lookups(ask=zone({}), identity=lambda _: CA)
  status = {"acme_account": ACME_ACCOUNT, "acme_directory": ACME_DIRECTORY}
  probes = {"example.com": "home.example.com"}
  dns_only = [("web", "home.example.com"), ("lan", "home.example.com")]
  assert found.questions({"self_signed": True}, probes, []) == dns_only
  asked = found.questions(status, probes, ["a.example.com"])
  assert asked == [*dns_only, ("issuer", ACME_DIRECTORY)]
  # The CA's name is only not looked up yet: nothing is wrong.
  assert found.caa(status, "a.example.com") == {"state": "", "problem": ""}
  row = found.domain(status, "example.com", "home.example.com")
  assert row["caa_record"] == "" and row["web_dns"]["name"] == ""
  asyncio.run(found.look(asked))
  asked = found.questions(status, probes, ["a.example.com"])
  assert asked[3:] == [
    ("caa", "a.example.com", CA, ACME_ACCOUNT),
    ("caa", "example.com", CA, ACME_ACCOUNT),
  ]
  assert found.caa(status, "a.example.com") == {"state": "", "problem": ""}
  assert found.caa({"self_signed": True}, "a.example.com")["state"] == "ok"
  assert "no account with its CA yet" in found.caa({}, "a.example.com")["problem"]
  # A new account is another question, so what passed for the old one is gone.
  found._found[("caa", "a.example.com", CA, ACME_ACCOUNT)] = {
    "state": "ok",
    "problem": "",
  }
  assert found.caa(status, "a.example.com")["state"] == "ok"
  assert found.caa(status | {"acme_account": "other"}, "a.example.com")["state"] == ""


def test_a_cas_name_is_the_same_in_any_case(monkeypatch):
  directory = io.BytesIO(b'{"meta": {"caaIdentities": [" LetsEncrypt.org "]}}')
  monkeypatch.setattr(lookups.urllib.request, "urlopen", lambda *_, **__: directory)
  assert lookups.caa_identity(ACME_DIRECTORY) == "letsencrypt.org"
  value = lookups.caa_value("letsencrypt.org", ACCT)
  assert lookups.judge(value, "LetsEncrypt.org", ACCT)[0] is lookups.Verdict.OURS


def test_a_ca_that_names_no_caa_identity_is_said():
  def broken(directory):
    raise OSError("connection refused")

  def cut_off(directory):
    raise http.client.IncompleteRead(b"", 10)

  status = {"acme_account": ACME_ACCOUNT, "acme_directory": ACME_DIRECTORY}
  for identity, why in (
    (lambda _: "", "names no CAA identity"),
    (broken, "refused"),
    (cut_off, "IncompleteRead"),
  ):
    found = lookups.Lookups(ask=zone({}), identity=identity)
    asyncio.run(found.look(found.questions(status, {}, [])))
    caa = found.caa(status, "a.example.com")
    assert caa["state"] == "unknown" and why in caa["problem"]


def test_a_name_goes_to_the_relay_only_while_its_caa_record_passes(
  gateway, fake_frontend, fake_dns
):
  store = gateway.store
  store.put_route(
    "a.example.com", "a", "example.com", "10.0.0.5", 1, "http", None, "kelso"
  )
  set_network(gateway.policy, "a", "a.example.com", scope="any", grant="pass")
  store.set_setting("relay_address", "192.0.2.1:4443")
  fake_frontend.acme_account = ACME_ACCOUNT
  look(gateway)
  relay = fake_frontend.config["relay"]
  assert relay["names"] == [] and relay["address"] == "192.0.2.1:4443"
  # Still on the internet another way, such as through a web gateway.
  assert fake_frontend.config["hosts"][0]["internet"]
  fake_dns.caa = {"example.com": [GOOD_CAA]}
  look(gateway)
  assert fake_frontend.config["relay"]["names"] == []
  store.put_domain("example.com", "t", relay=True)
  look(gateway)
  assert fake_frontend.config["relay"]["names"] == ["a.example.com", "home.example.com"]
  # Nothing more is sent while nothing changes.
  sent = fake_frontend.config["revision"]
  look(gateway)
  assert fake_frontend.config["revision"] == sent
  fake_dns.caa = {"example.com": "1.1.1.1: timed out"}
  look(gateway)
  assert fake_frontend.config["relay"]["names"] == []
  fake_frontend.self_signed = True
  look(gateway)
  assert fake_frontend.config["relay"]["names"] == ["a.example.com", "home.example.com"]


def test_recheck_dns_only_looks_and_a_retry_needs_the_caa_record(
  gateway, admin, fake_frontend, fake_dns
):
  retry = ("POST", "/certificates/retry")
  fake_frontend.acme_account = ACME_ACCOUNT
  fake_frontend.certificates = [
    {"name": "*.example.com", "ready": False, "not_after": "", "error": "x"}
  ]
  look(gateway)
  page = admin.get("/admin/settings").text
  assert "does not try again by itself" in page
  assert "/admin/domains/recheck" in page and "/admin/domains/example.com/retry" in page

  # Answered already, so not due for an hour.
  fake_dns.asked.clear()
  asyncio.run(gateway.look_up())
  assert fake_dns.asked == []
  fake_frontend.calls.clear()
  pressed = admin.post("/admin/domains/recheck")
  assert pressed.status_code == 303 and fake_dns.asked
  assert retry not in fake_frontend.calls

  # The CA would refuse, and it allows few failures.
  refused = admin.post("/admin/domains/example.com/retry")
  assert refused.status_code == 409 and "CAA record is not in place" in refused.text
  assert retry not in fake_frontend.calls
  fake_dns.caa = {"example.com": [GOOD_CAA]}
  assert admin.post("/admin/domains/example.com/retry").status_code == 303
  assert retry in fake_frontend.calls
  assert admin.post("/admin/domains/other.test/retry").status_code == 404

  fake_frontend.down = True
  failed = admin.post("/admin/domains/example.com/retry")
  assert failed.status_code == 502 and "No certificate was asked for" in failed.text
