import asyncio
import http.client
import json
import re
import time

import caa_setup
import cloudflare
import lookups
import pytest
from conftest import (
  ACME_ACCOUNT,
  ADMIN_PASSWORD,
  CA,
  DNS_TOKEN,
  GOOD_CAA,
  look,
  set_up_domain,
)
from page_checks import check_page
from test_lookups import ACCT, ZONE

PAGE = "/admin/domains/example.com/caa"
OLD = GOOD_CAA.replace(ACME_ACCOUNT, "https://acme.test/acct/old")
ZONE_ID = cloudflare.Zone("z", "ok.test")


@pytest.fixture
def ready(gateway, admin, fake_frontend):
  fake_frontend.acme_account = ACME_ACCOUNT
  look(gateway)
  return admin


def confirm(admin, shown=None):
  shown = shown or check_page(admin, PAGE)
  digest = re.search(r'name="plan" value="([0-9a-f]+)"', shown.text).group(1)
  return admin.post(PAGE, data={"plan": digest})


def acts(page) -> list[str]:
  return re.findall(r'class="mark"></span>(Add|Change|Remove|Keep)<', page.text)


def passes(records, domain="ok.test") -> bool:
  try:
    for name in (domain, f"*.{domain}"):
      lookups.check_records(name, domain, records, "letsencrypt.org", ACCT)
  except lookups.Wrong:
    return False
  return True


@pytest.mark.parametrize(
  "records",
  [
    [],
    *(found["records"] for found in ZONE.values() if "records" in found),
    ['0 issue ";"', '0 issuewild ";"'],
    [
      '0 issue "letsencrypt.org; validationmethods=dns-01; accounturi=https://x/1"',
      '0 issue "letsencrypt.org; validationmethods=dns-01; accounturi=https://x/2"',
      '0 issuewild "letsencrypt.org; validationmethods=dns-01; accounturi=https://x/1"',
    ],
    ['0 tbs "x"', '0 iodef "mailto:a@ok.test"', '128 iodef "mailto:b@ok.test"'],
  ],
)
def test_a_plan_ends_in_records_the_check_takes_and_leaves_those_it_does(records):
  listed = []
  for i, text in enumerate(records):
    flags, tag, value = text.split(" ", 2)
    says = lookups.Property(int(flags), tag, json.loads(value))
    listed.append(cloudflare.Listed(str(i), says))
  plan = caa_setup.make_plan("ok.test", ZONE_ID, listed, "letsencrypt.org", ACCT)
  after = [r.says for r in plan.keep]
  if plan.add or plan.change:
    after.append(plan.ours)
  assert passes(after)
  assert plan.done == passes([r.says for r in listed])
  # Each one removed is one the check refuses beside what is left.
  assert not any(passes([*after, r.record.says]) for r in plan.remove)


def test_the_first_record_is_shown_then_added(ready, fake_cloudflare, fake_dns, caplog):
  shown = check_page(ready, PAGE)
  assert "CF Universal SSL: on" in shown.text
  assert acts(shown) == ["Add"] and fake_cloudflare.batches == []
  fake_dns.caa = {"example.com": [GOOD_CAA]}
  fake_dns.asked.clear()
  with caplog.at_level("INFO"):
    done = confirm(ready, shown)
  data = {"flags": 0, "tag": "issue", "value": GOOD_CAA}
  record = {"type": "CAA", "name": "example.com", "ttl": 1, "data": data}
  assert fake_cloudflare.ssl["example.com"]
  assert fake_cloudflare.batches == [{"posts": [record]}]
  assert "Public DNS already answers with the right records." in done.text
  assert f'DNS records set domain=example.com added=0 issue "{GOOD_CAA}"' in caplog.text
  assert DNS_TOKEN not in caplog.text and DNS_TOKEN not in done.text
  assert any(kind == "A" for _, kind in fake_dns.asked)

  # Pressed twice, it finds nothing left to do.
  again = confirm(ready, shown)
  assert "Nothing to change" in again.text and acts(again) == ["Keep"]
  assert len(fake_cloudflare.batches) == 1


def test_an_earlier_installs_record_is_changed_in_place(ready, fake_cloudflare):
  record = fake_cloudflare.put("example.com", OLD)
  shown = check_page(ready, PAGE)
  assert acts(shown) == ["Change"] and "acct/old" in shown.text
  confirm(ready, shown)
  data = {"flags": 0, "tag": "issue", "value": GOOD_CAA}
  patch = {"id": record, "type": "CAA", "name": "example.com", "data": data}
  assert fake_cloudflare.batches == [{"patches": [patch]}]


def test_the_record_shown_as_changed_is_the_one_changed_in_any_order(
  ready, fake_cloudflare
):
  first = fake_cloudflare.put("example.com", OLD)
  second = fake_cloudflare.put("example.com", OLD + "er")
  shown = check_page(ready, PAGE)
  assert acts(shown) == ["Change", "Remove"]
  fake_cloudflare.records = dict(reversed(fake_cloudflare.records.items()))
  assert "Changed in Cloudflare" in confirm(ready, shown).text
  [batch] = fake_cloudflare.batches
  assert [r["id"] for r in batch["patches"]] == [first]
  assert batch["deletes"] == [{"id": second}]


def test_a_public_record_that_differs_only_in_its_flags_is_extra():
  listed = [cloudflare.Listed("1", lookups.Property(0, "foo", "x"))]
  critical = lookups.Property(128, "foo", "x")
  ours = lookups.Property(0, "issue", lookups.caa_value("letsencrypt.org", ACCT))
  state = caa_setup.public_state(
    "ok.test", "ok.test", [ours, critical], listed, "letsencrypt.org", ACCT
  )
  assert state == (caa_setup.Public.EXTRA, [critical])


def test_records_for_other_cas_go_and_the_rest_stay(ready, fake_cloudflare):
  other = fake_cloudflare.put("example.com", "pki.goog; cansignhttpexchanges=yes")
  wild = fake_cloudflare.put("example.com", CA, "issuewild")
  fake_cloudflare.put("example.com", "mailto:a@example.com", "iodef")
  fake_cloudflare.put("www.example.com", "pki.goog")
  shown = check_page(ready, PAGE)
  assert acts(shown) == ["Add", "Remove", "Remove", "Keep"]
  assert shown.text.count("Another service may rely on it") == 2
  assert "cansignhttpexchanges=yes" in shown.text
  assert "www.example.com" not in shown.text
  confirm(ready, shown)
  [batch] = fake_cloudflare.batches
  assert batch["deletes"] == [{"id": other}, {"id": wild}]
  assert fake_cloudflare.says() == [
    'example.com 0 iodef "mailto:a@example.com"',
    f'example.com 0 issue "{GOOD_CAA}"',
    'www.example.com 0 issue "pki.goog"',
  ]


def test_records_changed_after_they_were_shown_are_shown_again(ready, fake_cloudflare):
  shown = check_page(ready, PAGE)
  fake_cloudflare.put("example.com", "pki.goog")
  stale = confirm(ready, shown)
  assert stale.status_code == 409 and "nothing was done" in stale.text
  assert acts(stale) == ["Add", "Remove"] and fake_cloudflare.batches == []
  assert confirm(ready, stale).status_code == 200
  assert len(fake_cloudflare.batches) == 1


def test_a_domain_in_a_parents_zone_leaves_the_parents_records(
  gateway, ready, fake_cloudflare, fake_dns
):
  gateway.store.put_domain("apps.home.test", "a-token")
  fake_cloudflare.zones = ("home.test",)
  fake_cloudflare.put("home.test", "pki.goog")
  fake_dns.caa = {"home.test": ["pki.goog"]}
  page = "/admin/domains/apps.home.test/caa"
  shown = check_page(ready, page)
  assert "In the Cloudflare zone home.test" in shown.text and acts(shown) == ["Add"]
  assert "follows the CAA records at home.test" in shown.text
  digest = re.search(r'name="plan" value="(\w+)"', shown.text).group(1)
  assert "Changed in Cloudflare" in ready.post(page, data={"plan": digest}).text
  assert fake_cloudflare.says() == [
    f'apps.home.test 0 issue "{GOOD_CAA}"',
    'home.test 0 issue "pki.goog"',
  ]


@pytest.mark.parametrize(
  "answers, want, never",
  [
    # The record just removed, which public DNS still has.
    (["pki.goog"], "can take a few minutes", "Universal SSL"),
    ([], "can take a few minutes", "Universal SSL"),
    ([GOOD_CAA, "ssl.com"], "Universal SSL is the likely cause", "few minutes"),
    ("timed out", "could not be checked", "Universal SSL"),
  ],
)
def test_what_public_dns_says_after_is_told_apart(
  ready, fake_cloudflare, fake_dns, answers, want, never
):
  fake_cloudflare.put("example.com", "pki.goog")
  fake_dns.caa = {"example.com": answers}
  done = confirm(ready)
  assert "Changed in Cloudflare" in done.text
  assert want in done.text and never not in done.text


def test_a_preview_asks_public_dns_only_for_what_it_shows(
  ready, fake_cloudflare, fake_dns
):
  fake_dns.cname = {"example.com": "elsewhere.test."}
  shown = check_page(ready, PAGE)
  assert acts(shown) == ["Add"] and 'name="plan"' in shown.text
  assert "is a CNAME to elsewhere.test" in shown.text
  fake_cloudflare.put("example.com", OLD)
  fake_dns.asked.clear()
  shown = check_page(ready, PAGE)
  assert acts(shown) == ["Change"] and "CNAME" not in shown.text
  assert fake_dns.asked == []


def test_a_failing_certificate_is_named_after_a_change(ready, fake_frontend, gateway):
  fake_frontend.certificates = [certificate("*.example.com", "x")]
  look(gateway)
  fake_frontend.calls.clear()
  assert "certificate is still failing" in confirm(ready).text
  assert ("POST", "/certificates/retry") not in fake_frontend.calls


@pytest.mark.parametrize(
  "refuses, want",
  [
    ((403, 10000, "Authentication error"), "Zone, DNS, Edit"),
    ((400, 9005, "Content for CAA record is invalid"), "invalid (code 9005)"),
  ],
)
def test_what_cloudflare_refuses_is_shown(ready, fake_cloudflare, refuses, want):
  shown = check_page(ready, PAGE)
  fake_cloudflare.refuses = refuses
  for refused in (ready.get(PAGE), confirm(ready, shown)):
    assert refused.status_code == 502
    assert refuses[2] in refused.text and want in refused.text


def test_a_token_that_reaches_no_zone_is_said(ready, fake_cloudflare):
  fake_cloudflare.zones = ("Example.com",)
  assert ready.get(PAGE).status_code == 200
  fake_cloudflare.zones = ()
  refused = ready.get(PAGE)
  assert refused.status_code == 502
  assert "no active Cloudflare zone holding example.com" in refused.text


@pytest.mark.parametrize(
  "problem, said",
  [
    (TimeoutError("timed out"), "timed out"),
    (http.client.BadStatusLine("nonsense"), "nonsense"),
    (http.client.IncompleteRead(b"half"), "IncompleteRead"),
  ],
)
def test_an_unreachable_cloudflare_is_said(problem, said):
  def down(*_):
    raise problem

  with pytest.raises(cloudflare.Failed, match=f"could not be reached: .*{said}"):
    asyncio.run(cloudflare.Cloudflare("t", down).zone("example.com"))


def test_a_malformed_token_is_said_without_it():
  # http.client checks the header before it connects.
  bad = cloudflare.Cloudflare("secret\ntoken")
  with pytest.raises(cloudflare.Failed) as failed:
    asyncio.run(bad.zone("example.com"))
  assert "secret" not in str(failed.value)


def test_where_there_is_no_ca_account_or_token_it_says_why(
  gateway, admin, fake_frontend
):
  look(gateway)
  assert "has no account with its CA yet" in admin.get(PAGE).text
  assert PAGE not in admin.get("/admin/settings").text
  fake_frontend.acme_account = ACME_ACCOUNT
  look(gateway)
  assert PAGE in admin.get("/admin/settings").text
  gateway.store.put_domain("example.com", "")
  assert "has no Cloudflare token" in admin.get(PAGE).text
  fake_frontend.self_signed = True
  look(gateway)
  refused = admin.get(PAGE)
  assert refused.status_code == 400 and "self-signed" in refused.text
  assert PAGE not in admin.get("/admin/settings").text
  assert admin.get("/admin/domains/other.test/caa").status_code == 404


def test_the_ca_is_asked_for_its_name_last_and_again_after_a_failure(gateway, ready):
  asked, answers = [], [OSError("connection refused"), CA]

  def identity(directory):
    asked.append(directory)
    answer = answers.pop(0)
    if answer != CA:
      raise answer
    return answer

  gateway.lookups._identity = identity
  gateway.lookups._found.clear()
  gateway.store.put_domain("example.com", "")
  assert "has no Cloudflare token" in ready.get(PAGE).text and asked == []
  gateway.store.put_domain("example.com", DNS_TOKEN)
  refused = ready.get(PAGE)
  assert refused.status_code == 400 and "connection refused" in refused.text
  assert acts(check_page(ready, PAGE)) == ["Add"]
  # Once known it is kept.
  assert ready.get(PAGE).status_code == 200 and len(asked) == 2


def certificate(name, error=""):
  return {"name": name, "ready": not error, "not_after": "", "error": error}


def test_add_domain_sets_the_record_then_waits_for_the_certificate(
  ready, gateway, fake_frontend, fake_cloudflare
):
  store = gateway.store
  fake_cloudflare.zones = ("example.com", "other.org")
  step = ready.post("/admin/domains/token", data={"token": "tok-2"})
  page = step.headers["location"]
  # A name is chosen before anything is shown.
  assert "press OK" not in check_page(ready, page).text
  shown = check_page(ready, f"{page}?zone=other.org&check=true")
  assert acts(shown) == ["Add"] and "tok-2" not in shown.text
  assert fake_cloudflare.batches == [] and not gateway.setting_up

  added = set_up_domain(ready, "other.org", token="tok-2")
  assert added.status_code == 303
  assert [b["posts"][0]["name"] for b in fake_cloudflare.batches] == ["other.org"]
  # Its certificate is asked for, and nothing is routed under it meanwhile.
  assert (
    gateway.setting_up["other.org"].token == "tok-2"
    and "other.org" not in store.domains
  )
  assert {"name": "other.org", "dns_token": "tok-2"} in fake_frontend.config["domains"]
  waiting = check_page(ready, "/admin/settings").text
  assert "This should only take a few minutes" in waiting
  again = set_up_domain(ready, "other.org", token="tok-2")
  assert again.status_code == 400 and "being set up already" in again.text

  fake_frontend.certificates = [certificate("*.other.org")]
  asyncio.run(gateway.sync_frontend())
  assert store.domains["other.org"].token == "tok-2" and not gateway.setting_up
  # Chosen again, a domain that is here only has its token replaced.
  assert set_up_domain(ready, "other.org", token="tok-3").status_code == 303
  assert store.domains["other.org"].token == "tok-3" and not gateway.setting_up


def test_a_domain_whose_certificate_is_refused_is_not_added(
  ready, gateway, fake_frontend, fake_cloudflare
):
  assert set_up_domain(ready, "example.com", "lab").status_code == 303
  held, waiting = certificate("*.example.com"), certificate("*.lab.example.com")
  fake_frontend.certificates = [held, waiting | {"ready": False}]
  asyncio.run(gateway.sync_frontend())
  # Only its own row waits, not that of the domain above it.
  assert ready.get("/admin/settings").text.count("For *.lab.example.com") == 1
  fake_frontend.certificates = [certificate("*.lab.example.com", "CAA forbids it")]
  asyncio.run(gateway.sync_frontend())
  assert not gateway.setting_up and "lab.example.com" not in gateway.store.domains
  assert [d["name"] for d in fake_frontend.config["domains"]] == ["example.com"]
  # The record stays for the next try.
  assert fake_cloudflare.says() == [f'lab.example.com 0 issue "{GOOD_CAA}"']
  # The reason stays while another waits.
  assert set_up_domain(ready, "example.com", "dev").status_code == 303
  for _ in range(2):
    assert "lab.example.com was not added" in ready.get("/admin/settings").text
  ready.post("/admin/domains/delete", data={"name": "dev.example.com"})
  said = ready.get("/admin/settings").text
  assert "lab.example.com was not added" in said and "CAA forbids it" in said
  assert "was not added" not in ready.get("/admin/settings").text
  # Remove gives up on one still waiting.
  assert set_up_domain(ready, "example.com", "lab").status_code == 303
  ready.post("/admin/domains/delete", data={"name": "lab.example.com"})
  assert not gateway.setting_up
  assert [d["name"] for d in fake_frontend.config["domains"]] == ["example.com"]


def test_a_name_reserved_while_it_waited_is_not_added(
  ready, gateway, fake_frontend, fake_cloudflare
):
  ready.post("/admin/domains/delete", data={"name": "example.com"})
  fake_cloudflare.zones = ("other.org",)
  for prefix in ("", "home"):
    assert set_up_domain(ready, "other.org", prefix).status_code == 303
  # The first domain added is the sign-in domain, and home. its sign-in host.
  names = ("*.other.org", "*.home.other.org")
  fake_frontend.certificates = [certificate(name) for name in names]
  asyncio.run(gateway.sync_frontend())
  assert not gateway.setting_up and list(gateway.store.domains) == ["other.org"]
  said = ready.get("/admin/settings").text
  assert "home.other.org was not added" in said and "became the sign-in host" in said


def test_an_add_domain_step_is_done_once(ready, gateway, fake_cloudflare, monkeypatch):
  def offered():
    step = ready.post("/admin/domains/token", data={"token": DNS_TOKEN})
    return step.headers["location"]

  page, chosen = offered(), {"zone": "example.com", "prefix": "lab"}
  shown = check_page(ready, f"{page}?zone=example.com&prefix=lab&check=true")
  digest = re.search(r'name="plan" value="(\w+)"', shown.text).group(1)
  second = []

  def pressed_again(*asked):
    answer = fake_cloudflare.transport(*asked)
    if not second:
      second.append(None)
      second[0] = ready.post(page, data=chosen | {"plan": digest})
    return answer

  # The second press is done in full after the first has read the records.
  monkeypatch.setattr(
    gateway, "cloudflare", lambda token: cloudflare.Cloudflare(token, pressed_again)
  )
  first = ready.post(page, data=chosen | {"plan": digest})
  assert [first.status_code, second[0].status_code] == [303, 409]
  late = ready.post(page, data=chosen | {"plan": digest})
  assert late.status_code == 410 and "used already" in late.text
  assert len(fake_cloudflare.batches) == 1

  page = offered()
  assert ready.get(page).status_code == 200
  with monkeypatch.context() as later:
    ends = time.time() + 601
    later.setattr(time, "time", lambda: ends)
    assert ready.get(page).status_code == 410
  page = offered()
  ready.post("/admin/sign-out")
  ready.post("/admin/sign-in", data={"password": ADMIN_PASSWORD})
  assert ready.get(page).status_code == 410


def test_add_domain_says_what_is_wrong_with_a_token_or_a_choice(
  ready, gateway, fake_frontend, fake_cloudflare
):
  fake_cloudflare.zones = ()
  refused = set_up_domain(ready, "example.com")
  assert refused.status_code == 400 and "no active Cloudflare zone" in refused.text
  # Given ids in the other order from names.
  fake_cloudflare.zones = ("a.test", "b.test", "example.com")
  fake_cloudflare.read_only = ("b.test",)
  zones = asyncio.run(gateway.cloudflare(DNS_TOKEN).zones())
  assert [z.name for z in zones] == ["a.test", "example.com"]
  fake_cloudflare.zones = fake_cloudflare.read_only = ("example.com",)
  refused = set_up_domain(ready, "example.com")
  assert refused.status_code == 400
  assert "may change DNS records in no active Cloudflare zone" in refused.text
  fake_cloudflare.read_only = ()
  assert ready.get("/admin/domains/new/never-offered").status_code == 410
  step = ready.post("/admin/domains/token", data={"token": DNS_TOKEN})
  page = step.headers["location"]
  stale = ready.post(page, data={"zone": "example.com", "prefix": "lab", "plan": "old"})
  assert stale.status_code == 409 and fake_cloudflare.batches == []
  other = ready.get(f"{page}?zone=other.org&check=true")
  assert "Choose one of the token" in other.text
  # A CAA record names the account, so there is no adding a domain before it.
  fake_frontend.acme_account = ""
  look(gateway)
  early = set_up_domain(ready, "example.com", "lab")
  assert early.status_code == 400 and "no account with its CA yet" in early.text


RELAY = "/admin/settings/relay"
SWITCH = "/admin/domains/example.com/relay"
IPS = {"address": "192.0.2.7", "ipv6": "2001:db8::7"}


def agree(admin, path, fields, page=None):
  if page is None:
    page = admin.post(path, data=fields)
  digest = re.search(r'name="plan" value="(\w+)"', page.text).group(1)
  return admin.post(path, data=fields | {"plan": digest})


def test_switch_previews_wildcards_and_withdraws_only_our_addresses(
  ready, gateway, fake_cloudflare, fake_dns, fake_frontend, monkeypatch
):
  cf = fake_cloudflare
  wildcard = "*.example.com"
  own = dict(name="example.com", type="A", content="192.0.2.6", proxied=False)
  cf.addresses = {
    "root": own,
    "ipv4": own | {"name": wildcard, "content": IPS["address"]},
    "old": own
    | {"name": wildcard, "type": "AAAA", "content": "2001:db8::5", "proxied": True},
  }
  assert ready.post(SWITCH, data={"enabled": "true"}).status_code == 400
  assert ready.post(RELAY, data=IPS).is_redirect
  assert fake_frontend.config["relay"]["ipv6"] == IPS["ipv6"]
  on = {"enabled": "true"}
  shown = ready.post(SWITCH, data=on)
  assert "CF Universal SSL: on" in shown.text and cf.ssl["example.com"]
  assert "Cloudflare Tunnel" in shown.text
  assert "Proxied" in shown.text and "2001:db8::5" in shown.text
  assert "*.example.com AAAA 2001:db8::7" in shown.text and not cf.batches
  cf.addresses["old"]["content"] = "2001:db8::4"
  stale = agree(ready, SWITCH, on, shown)
  assert (
    stale.status_code == 409
    and not cf.batches
    and not gateway.store.relays("example.com")
  )
  assert agree(ready, SWITCH, on, stale).is_redirect
  assert gateway.store.relays("example.com") and not cf.ssl["example.com"]
  [batch] = cf.batches
  assert batch["deletes"] == [{"id": "old"}]
  [added] = batch["posts"]
  assert added["comment"] == cloudflare.MARK and added["proxied"] is False
  ready.post("/admin/domains/recheck")
  assert "Not set up" in ready.get("/admin/settings").text
  fake_dns.web = {"home.example.com": list(IPS.values())}
  ready.post("/admin/domains/recheck")
  assert "Not set up" not in ready.get("/admin/settings").text

  async def partial(name, kind):
    if kind == "AAAA":
      raise lookups.Unread("timeout")
    return await fake_dns.ask(name, kind)

  with monkeypatch.context() as broken:
    broken.setattr(gateway.lookups, "_ask", partial)
    ready.post("/admin/domains/recheck")
    page = ready.get("/admin/settings")
    assert "Lookup failed" in page.text and "Not set up" not in page.text
  fake_dns.web["home.example.com"].append("192.0.2.10")
  ready.post("/admin/domains/recheck")
  assert "Not set up" in ready.get("/admin/settings").text
  assert len(cf.batches) == 1
  cf.addresses["edited"] = added | {"content": "2001:db8::2"}
  assert agree(ready, SWITCH, {"enabled": "false"}).is_redirect
  assert not gateway.store.relays("example.com") and not cf.ssl["example.com"]
  assert set(cf.addresses) == {"root", "ipv4", "edited"} and cf.addresses["root"] == own
  assert not cf.records


def test_add_rewrite_change_and_remove_share_the_dns_plan(
  ready, gateway, fake_cloudflare, fake_frontend
):
  cf = fake_cloudflare
  store = gateway.store
  step = ready.post("/admin/domains/token", data={"token": DNS_TOKEN})
  assert "Use Relay?" not in ready.get(step.headers["location"]).text
  assert ready.post(RELAY, data=IPS).is_redirect
  named = ready.get(step.headers["location"]).text
  assert "Use Relay?" in named and 'name="plan"' not in named
  lab = {"zone": "example.com", "prefix": "lab", "check": "true"}
  preview = ready.get(step.headers["location"], params=lab | {"relay": "true"})
  assert 'name="prefix" value="lab"' in preview.text and "<select" not in preview.text
  assert "CF Universal SSL: on" in preview.text and cf.ssl["example.com"]
  assert set_up_domain(ready, "example.com", "lab", relay=True).is_redirect
  assert not cf.ssl["example.com"]
  [batch] = cf.batches
  assert {r["type"] for r in batch["posts"]} == {"CAA", "A", "AAAA"}
  fake_frontend.certificates = [certificate("*.lab.example.com")]
  asyncio.run(gateway.sync_frontend())
  assert store.domains["lab.example.com"].relay
  again = ready.post("/admin/domains/token", data={"token": DNS_TOKEN})
  kept = ready.get(again.headers["location"], params=lab).text
  assert "keeps its relay setting" in kept and "Replaces the one kept" in kept
  digest = re.search(r'name="plan" value="([0-9a-f]+)"', kept).group(1)
  typed = {"zone": "example.com", "prefix": "other", "plan": digest}
  unseen = ready.post(again.headers["location"], data=typed)
  assert unseen.status_code == 409 and "Set up other.example.com" in unseen.text
  assert "other.example.com" not in gateway.setting_up
  assert agree(ready, SWITCH, {"enabled": "true"}).is_redirect
  key = next(k for k, r in cf.addresses.items() if r["name"] == "*.example.com")
  cf.addresses[key]["content"] = "192.0.2.99"
  shown = check_page(ready, PAGE)
  assert "192.0.2.99" in shown.text
  assert "Changed in Cloudflare" in confirm(ready, shown).text
  assert {r["type"] for r in cf.batches[-1]["posts"]} == {"CAA", "A"}
  new = {"address": "192.0.2.10:4443"}
  before = len(cf.batches)
  cf.ssl["example.com"] = True
  shown = ready.post(RELAY, data=new)
  assert "Universal SSL" not in shown.text
  assert "*.lab.example.com" in shown.text and "*.example.com" in shown.text
  assert store.settings["relay_address"] == "192.0.2.7:43010"
  list(cf.addresses.values())[0]["comment"] = "changed"
  stale = agree(ready, RELAY, new, shown)
  assert stale.status_code == 409 and len(cf.batches) == before
  assert agree(ready, RELAY, new, stale).is_redirect
  assert (
    store.settings["relay_address"] == new["address"]
    and not store.settings["relay_ipv6"]
  )
  assert sorted(r["content"] for r in cf.addresses.values()) == ["192.0.2.10"] * 2
  path, fields = "/admin/domains/delete", {"name": "lab.example.com"}
  shown = ready.post(path, data=fields)
  assert "CAA record stays" in shown.text and "lab.example.com" in store.domains
  assert agree(ready, path, fields, shown).is_redirect
  assert "lab.example.com" not in store.domains
  assert [r["name"] for r in cf.addresses.values()] == ["*.example.com"]
  assert len(cf.records) == 2 and cf.ssl["example.com"]


def test_rewrite_confirms_ssl_even_when_dns_already_matches(ready, fake_cloudflare):
  cf = fake_cloudflare
  assert ready.post(RELAY, data=IPS).is_redirect
  assert agree(ready, SWITCH, {"enabled": "true"}).is_redirect
  shown = check_page(ready, PAGE)
  assert "CF Universal SSL: off" in shown.text
  cf.ssl["example.com"] = True
  stale = confirm(ready, shown)
  assert stale.status_code == 409 and cf.ssl["example.com"]
  assert "CF Universal SSL: on" in stale.text and "Turn off" in stale.text
  assert "Turned off" in confirm(ready, stale).text
  assert not cf.ssl["example.com"] and len(cf.batches) == 2
  cf.ssl["example.com"] = True
  assert "Turned off" in confirm(ready).text
  assert not cf.ssl["example.com"] and len(cf.batches) == 2


def test_dns_only_token_leaves_ssl_to_the_operator(
  ready, gateway, fake_cloudflare, fake_dns
):
  assert ready.post(RELAY, data=IPS).is_redirect
  gateway.store.put_domain("example.com", "dns-only", relay=False)
  assert agree(ready, SWITCH, {"enabled": "true"}).is_redirect
  shown = check_page(ready, PAGE)
  assert "CF Universal SSL: unknown" in shown.text
  assert "/example.com/ssl-tls/edge-certificates" in shown.text
  fake_dns.caa = {"example.com": [GOOD_CAA, "ssl.com"]}
  done = confirm(ready, shown)
  assert fake_cloudflare.ssl["example.com"] and fake_cloudflare.records
  assert "Universal SSL is the likely cause" in done.text
  assert "replace the token" in done.text


def test_ssl_outage_does_not_look_like_a_dns_only_token(
  ready, gateway, fake_cloudflare
):
  def outage(method, path, token, body):
    if path.endswith("/ssl/universal/settings"):
      return 503, "{}"
    return fake_cloudflare.transport(method, path, token, body)

  gateway.cloudflare = lambda token: cloudflare.Cloudflare(token, outage)
  page = ready.get(PAGE)
  assert page.status_code == 502 and "HTTP 503" in page.text


def test_ssl_refusal_after_dns_names_the_remaining_step(
  ready, gateway, fake_cloudflare
):
  assert ready.post(RELAY, data=IPS).is_redirect
  gateway.store.put_domain("example.com", "ssl-read", relay=False)
  on = {"enabled": "true"}
  refused = agree(ready, SWITCH, on)
  assert refused.status_code == 502
  assert (
    "DNS records are in place" in refused.text and "Edge Certificates" in refused.text
  )
  assert not gateway.store.relays("example.com") and fake_cloudflare.ssl["example.com"]
  fake_cloudflare.ssl["example.com"] = False
  assert agree(ready, SWITCH, on).is_redirect
  assert gateway.store.relays("example.com") and len(fake_cloudflare.batches) == 1


def test_retry_a_relay_address_change_after_one_zone_refuses(
  ready, gateway, fake_cloudflare, monkeypatch
):
  assert ready.post(RELAY, data=IPS).is_redirect
  cf = fake_cloudflare
  cf.zones = ("example.com", "other.org", "third.net")
  for name in cf.zones:
    gateway.store.put_domain(name, DNS_TOKEN, relay=True)

  def refuse_second(method, path, token, body):
    if method == "POST" and "other.org" in path:
      raise cloudflare.Failed("write refused")
    return cf.transport(method, path, token, body)

  new = {"address": "192.0.2.33:1234", "ipv6": "2001:db8::33", "limit": "9"}
  with monkeypatch.context() as failed:
    failed.setattr(
      gateway, "cloudflare", lambda token: cloudflare.Cloudflare(token, refuse_second)
    )
    page = agree(ready, RELAY, new)
  assert page.status_code == 502 and "other.org: write refused" in page.text
  assert "DNS changed for example.com" in page.text
  assert all(f'value="{value}"' in page.text for value in new.values())
  assert gateway.store.settings["relay_ipv6"] == IPS["ipv6"]
  assert agree(ready, RELAY, new).is_redirect
  assert len(cf.batches) == 3
  assert gateway.store.settings["relay_ipv6"] == new["ipv6"]
  cf.refuses = (403, 9000, "no access")
  assert ready.post(RELAY, data=new | {"address": "192.0.2.33:1235"}).is_redirect


def test_cloudflare_call_redacts_invalid_token_and_reports_transport_errors():
  secret = "bad-token\r\nX-Injected: 1"

  def bad_header(method, path, token, body):
    raise ValueError(f"Invalid header value {token!r}")

  with pytest.raises(cloudflare.Failed) as raised:
    asyncio.run(cloudflare.Cloudflare(secret, bad_header).zones())
  assert secret not in str(raised.value)
  assert "characters no token has" in str(raised.value)

  def unreachable(method, path, token, body):
    raise OSError("network down")

  with pytest.raises(cloudflare.Failed, match="could not be reached: network down"):
    asyncio.run(cloudflare.Cloudflare("tok", unreachable).zones())


def test_cloudflare_http_transport_reads_ok_errors_and_caps_body(monkeypatch):
  import http.server
  import threading

  seen = []

  class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
      seen.append((self.path, self.headers.get("Authorization")))
      if self.path == "/ok":
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b'{"success": true, "result": []}')
      elif self.path == "/err":
        self.send_response(403)
        self.end_headers()
        self.wfile.write(
          b'{"success": false, "errors": [{"code": 1, "message": "no"}]}'
        )
      else:
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"x" * ((1 << 20) + 128))

    def log_message(self, *args):
      pass

  srv = http.server.HTTPServer(("127.0.0.1", 0), Handler)
  thread = threading.Thread(target=srv.serve_forever, daemon=True)
  thread.start()
  try:
    monkeypatch.setattr(cloudflare, "API", f"http://127.0.0.1:{srv.server_port}")
    status, body = cloudflare.transport("GET", "/ok", "tok-1", None)
    assert status == 200 and b'"success": true' in body
    status, body = cloudflare.transport("GET", "/err", "tok-1", None)
    assert status == 403 and b'"message": "no"' in body
    status, body = cloudflare.transport("GET", "/big", "tok-1", None)
    assert status == 200 and len(body) == 1 << 20
    assert seen[0] == ("/ok", "Bearer tok-1")
  finally:
    srv.shutdown()
    srv.server_close()


def test_self_signed_switch_address_and_removal_never_call_cloudflare(
  ready, gateway, fake_frontend, fake_cloudflare
):
  fake_frontend.self_signed = True
  look(gateway)
  fake_cloudflare.refuses = (403, 9000, "no access")
  assert ready.post(RELAY, data=IPS).is_redirect
  for enabled in (True, False, True):
    assert ready.post(SWITCH, data={"enabled": str(enabled)}).is_redirect
    assert gateway.store.relays("example.com") == enabled
  assert ready.post(RELAY, data={"address": "192.0.2.33"}).is_redirect
  assert ready.post("/admin/domains/delete", data={"name": "example.com"}).is_redirect
  assert not gateway.store.domains and not fake_cloudflare.batches
