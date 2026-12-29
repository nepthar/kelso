import asyncio
import http.client
import json
import re

import caa_setup
import cloudflare
import lookups
import pytest
from conftest import (
  ACME_ACCOUNT,
  CA,
  DNS_TOKEN,
  GOOD_CAA,
  look,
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
  assert acts(shown) == ["Add"] and fake_cloudflare.batches == []
  fake_dns.caa = {"example.com": [GOOD_CAA]}
  fake_dns.asked.clear()
  with caplog.at_level("INFO"):
    done = confirm(ready, shown)
  data = {"flags": 0, "tag": "issue", "value": GOOD_CAA}
  record = {"type": "CAA", "name": "example.com", "ttl": 1, "data": data}
  assert fake_cloudflare.batches == [{"posts": [record]}]
  assert "Public DNS already answers with the right records." in done.text
  assert f'CAA record set domain=example.com added=0 issue "{GOOD_CAA}"' in caplog.text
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
  fake_frontend.certificates = [
    {"name": "example.com", "ready": False, "issuer": "", "not_after": "", "error": "x"}
  ]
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
  assert "ACME account is not known yet" in admin.get(PAGE).text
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
  gateway.store.put_domain("example.com", "")
  assert "has no Cloudflare token" in ready.get(PAGE).text and asked == []
  gateway.store.put_domain("example.com", DNS_TOKEN)
  refused = ready.get(PAGE)
  assert refused.status_code == 400 and "connection refused" in refused.text
  assert acts(check_page(ready, PAGE)) == ["Add"]
  # Once known it is kept.
  assert ready.get(PAGE).status_code == 200 and len(asked) == 2
