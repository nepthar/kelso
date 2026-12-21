import asyncio

import pytest
from db import Access, NetworkGrant
from policy import (
  AccountGrant,
  AliasFacts,
  DenyAdmissionResult,
  DenyReason,
  Facts,
  Grant,
  HostFacts,
  Level,
  Network,
  PassAdmissionResult,
  Request,
  TokenAdmissionResult,
  admit,
  build,
)

import apps

APP = "net.klso.media"
HOST = "media.example.com"
ALIAS = "watch.example.org"
API = NetworkGrant.API
PASS = NetworkGrant.PASS
LAN, NET = Network.LAN, Network.INTERNET
Pass, Deny, Token = PassAdmissionResult, DenyAdmissionResult, TokenAdmissionResult
NO_GRANT = DenyReason.NO_GRANT
JORDAN, PAT, SAM, GONE = 1, 2, 3, 9
SIGN_IN = {
  "kind": "session",
  "accounts": ["Jordan"],
  "login_paths": ["/login"],
  "open_paths": ["/info"],
  "check": {"path": "/me", "headers": ["Authorization"], "query": []},
}
STORED = apps.SignIn.stored(SIGN_IN)


# ---- build and admit, from plain facts ---------------------------------------


def facts(**access) -> Facts:
  return Facts(
    hosts={HOST: HostFacts(APP, STORED, True, Access(**access))},
    accounts={JORDAN, PAT, SAM},
    account_grants=[
      AccountGrant(APP, HOST, JORDAN, "Jordan"),
      AccountGrant(APP, HOST, PAT, None),
      AccountGrant(APP, HOST, GONE, None),
    ],
  )


def ask(f: Facts, network=LAN, account=None, **request):
  return admit(build(f), Request(HOST, network, account, **request))


@pytest.mark.parametrize("network", [LAN, NET])
@pytest.mark.parametrize("grant", [None, API, PASS])
def test_a_network_grant_is_for_its_own_network(network, grant):
  saved = {"lan_grant": grant} if network is LAN else {"internet_grant": grant}
  f = Facts(hosts={HOST: HostFacts(APP, STORED, True, Access(internet=True, **saved))})
  other = NET if network is LAN else LAN
  assert ask(f, other) == Deny(NO_GRANT)
  assert ask(f, other, open_path=True) == Deny(NO_GRANT)

  page = ask(f, network)
  open_path = ask(f, network, open_path=True)
  token = ask(f, network, token=True)
  if grant == PASS:
    assert page == open_path == token == Pass()
  elif grant == API:
    assert page == Deny(NO_GRANT)
    assert open_path == ask(f, network, open_path=True, token=True)
    assert open_path == Pass(browser=False)
    assert token == Token()
  else:
    assert page == open_path == token == Deny(NO_GRANT)


def test_an_account_holds_its_own_grant_and_its_network():
  f = facts(lan_grant=PASS, internet_grant=API, internet=True)
  # Its own grant wins a tie with the network's, and brings the identity.
  assert ask(f, LAN, JORDAN) == ask(f, NET, JORDAN) == Pass("Jordan")
  # A client carrying its own token never inherits a browser identity.
  assert ask(f, NET, JORDAN, token=True) == Pass()
  # A grant with no app account: in, as no one.
  assert ask(f, NET, PAT) == Pass()
  table = build(f)
  assert table.access(HOST, NET, PAT).via == "personal"
  # Signed in with nothing here: the network's grant, or sent to sign in.
  assert table.access(HOST, LAN, SAM).via == "Everyone on LAN"
  assert ask(f, LAN, SAM) == Pass()
  assert ask(f, NET, SAM) == Deny(NO_GRANT, auth_redirect=True)
  # An inactive account's grant is never compiled.
  assert (HOST, GONE) not in table.grants
  assert ask(f, NET, GONE) == Deny(NO_GRANT, auth_redirect=True)


def test_sign_in_is_offered_only_where_an_account_has_a_grant():
  f = facts(internet=True)
  assert ask(f, NET) == Deny(NO_GRANT, auth_redirect=True)
  f.account_grants.clear()
  assert ask(f, NET) == Deny(NO_GRANT)
  assert not build(f).sign_in_helps


def test_switches_close_a_host_whoever_asks():
  f = facts(lan_grant=PASS, internet_grant=PASS)
  assert ask(f, NET, JORDAN) == Deny(DenyReason.ROUTE_OFF)
  assert ask(f, LAN, JORDAN) == Pass("Jordan")
  f = facts(internet=True, paused=True)
  assert ask(f, LAN, JORDAN) == ask(f, NET, JORDAN) == Deny(DenyReason.PAUSED)
  f = facts(internet=True)
  assert ask(f, NET, JORDAN, locked_down=True) == Deny(DenyReason.LOCKDOWN)
  assert ask(f, LAN, JORDAN, locked_down=True) == Pass("Jordan")
  f.internet_off = True
  assert ask(f, NET, JORDAN) == Deny(DenyReason.INTERNET_OFF)
  assert admit(build(f), Request("nope.example.com", LAN)) == Deny(
    DenyReason.UNKNOWN_HOST
  )


def test_lost_capabilities_give_less_and_say_so():
  f = facts(lan_grant=API)
  f.hosts[HOST] = HostFacts(APP, apps.SignIn(), True, Access(lan_grant=API))
  table = build(f)
  assert (HOST, LAN) not in table.grants
  # Pass through stays. Only the identity is lost.
  assert table.grants[HOST, JORDAN] == Grant(Level.PASS, None, "personal")
  assert table.warnings == {
    (HOST, LAN): "This route no longer declares an API.",
    (HOST, JORDAN): "This route does not support automatic sign-in.",
  }
  renamed = apps.SignIn.stored({**SIGN_IN, "accounts": ["Pat"]})
  f.hosts[HOST] = HostFacts(APP, renamed, True, Access())
  assert build(f).warnings == {
    (HOST, JORDAN): "This route no longer lists that app account."
  }


def test_saved_grants_follow_the_app_and_hostname_pair():
  f = facts()
  f.hosts[HOST] = HostFacts("other.media", STORED, True, Access())
  assert not build(f).grants
  f.hosts = {}
  table = build(f)
  assert not table.grants and not table.hosts


def test_a_secondary_route_is_closed():
  f = Facts(hosts={ALIAS: HostFacts(APP, STORED, False, Access(lan_grant=PASS))})
  assert admit(build(f), Request(ALIAS, LAN)) == Deny(DenyReason.SECONDARY)


@pytest.mark.parametrize("network", [LAN, NET])
def test_an_alias_is_its_targets_public_site_or_nothing(network):
  f = facts(lan_grant=PASS, internet_grant=PASS, internet=True)
  f.aliases[ALIAS] = AliasFacts(APP, HOST, True)

  def visit(account=None):
    return admit(build(f), Request(ALIAS, network, account))

  # Never an account's grant, even its target's.
  assert visit() == visit(JORDAN) == Pass()
  assert build(f).hosts[ALIAS] == (APP, HOST)
  for grant in (API, None):
    f.hosts[HOST] = HostFacts(
      APP, STORED, True, Access(internet=True, lan_grant=PASS, internet_grant=grant)
    )
    assert visit(JORDAN) == Deny(DenyReason.PRIVATE_TARGET)
  public = Access(internet=True, internet_grant=PASS)
  f.hosts[HOST] = HostFacts(APP, STORED, True, public._replace(paused=True))
  assert visit() == Deny(DenyReason.PAUSED)
  f.hosts[HOST] = HostFacts("other.media", STORED, True, public)
  assert visit() == Deny(DenyReason.MISSING_OWNER)
  f.hosts[HOST] = HostFacts(APP, STORED, False, public)
  assert visit() == Deny(DenyReason.SECONDARY)
  f.hosts[HOST] = HostFacts(APP, STORED, True, public)
  assert visit() == Pass()
  f.aliases[ALIAS] = AliasFacts(APP, HOST, False)
  assert visit() == Deny(DenyReason.INACTIVE_ALIAS)


def test_an_alias_follows_its_targets_internet_switch():
  f = facts(internet_grant=PASS)
  f.aliases[ALIAS] = AliasFacts(APP, HOST, True)
  table = build(f)
  assert admit(table, Request(ALIAS, NET)) == Deny(DenyReason.ROUTE_OFF)
  assert admit(table, Request(ALIAS, LAN)) == Pass()


# ---- Policy: the same, built from the store ----------------------------------


def register(store, host=HOST, app=APP, sign_in=SIGN_IN):
  store.put_route(host, app, "example.com", "localhost", 8080, "http", sign_in, "kelso")


@pytest.fixture
def media(gateway):
  register(gateway.store)
  aid = asyncio.run(gateway.store.add_domain_account("jordan", "Jordan", "password"))
  return gateway.policy, gateway.store, aid


def test_every_change_rebuilds_the_table(media):
  policy, store, aid = media
  policy.grant_account(APP, HOST, aid, "Jordan")
  policy.set_network(APP, HOST, lan=True, grant=API)
  store.set_internet(APP, HOST, True)
  store.set_paused(APP, HOST, True)
  store.connect()

  def access(**request):
    return policy.admission(APP, HOST, lan=True, account=aid, **request)

  assert access() == Deny(DenyReason.PAUSED)
  store.set_paused(APP, HOST, False)
  assert access() == Pass("Jordan")
  assert access(token=True) == Pass()
  store.set_active(aid, False)
  assert access() == Deny(NO_GRANT) and access(open_path=True) == Pass(browser=False)
  store.set_active(aid, True)
  assert access() == Pass("Jordan")
  policy.revoke_account(APP, HOST, aid)
  assert access() == Deny(NO_GRANT) and access(token=True) == Token()
  policy.set_network(APP, HOST, lan=True, grant=PASS)
  assert access() == Pass()
  assert policy.browses(APP, HOST, lan=True) == Pass()
  assert policy.browses(APP, HOST, lan=False) is None


def test_owner_and_capability_changes(media):
  policy, store, aid = media
  policy.grant_account(APP, HOST, aid, "Jordan")
  policy.set_network(APP, HOST, lan=True, grant=API)
  sibling = "admin.example.com"
  register(store, sibling)

  def browses(app=APP, host=HOST, account=aid):
    return policy.browses(app, host, lan=True, account=account)

  assert not browses(host=sibling)
  store.delete_route(HOST)
  assert policy.admission(APP, HOST, lan=True, account=aid) == Deny(
    DenyReason.MISSING_OWNER
  )
  register(store, app="other.media")
  for owner in (APP, "other.media"):
    assert not browses(owner)
    assert not policy.browses(owner, HOST, lan=True, open_path=True)
  register(store, sign_in={**SIGN_IN, "accounts": ["Pat"]})
  assert browses() == Pass() and (HOST, aid) in policy.table.warnings
  register(store, sign_in={})
  assert not policy.browses(APP, HOST, lan=True, open_path=True)
  assert browses() == Pass()
  assert set(policy.table.warnings) == {(HOST, LAN), (HOST, aid)}
  register(store)
  assert browses() == Pass("Jordan") and not policy.table.warnings
  store.delete_domain_account(aid)
  assert not browses()
  store.forget_app(APP)
  assert not policy.browses(APP, HOST, lan=True, open_path=True)


def test_invalid_grants(media):
  policy, store, aid = media
  with pytest.raises(ValueError):
    policy.grant_account(APP, HOST, aid, "Pat")
  with pytest.raises(ValueError):
    policy.grant_account("other.media", HOST, aid)
  register(store, sign_in={})
  with pytest.raises(ValueError):
    policy.set_network(APP, HOST, lan=False, grant=API)
  with pytest.raises(ValueError):
    policy.grant_account(APP, HOST, aid, "Jordan")


@pytest.mark.parametrize("lan", [True, False])
def test_alias_requires_public_primary(media, lan):
  policy, store, aid = media
  store.put_domain("example.org", "token")
  policy.grant_account(APP, HOST, aid, "Jordan")
  policy.set_network(APP, HOST, lan=True, grant=PASS)
  store.set_internet(APP, HOST, True)
  for grant in (None, API):
    policy.set_network(APP, HOST, lan=False, grant=grant)
    with pytest.raises(ValueError):
      policy.add_alias(ALIAS, APP, HOST)
  policy.set_network(APP, HOST, lan=False, grant=PASS)
  with pytest.raises(ValueError):
    policy.add_alias("other.example.com", APP, HOST)
  policy.add_alias(ALIAS, APP, HOST)
  with pytest.raises(ValueError):
    policy.grant_account(APP, ALIAS, aid)
  store.connect()

  def visit():
    return policy.admission(APP, ALIAS, lan=lan, account=aid)

  assert visit() == Pass()
  for grant in (API, None):
    policy.set_network(APP, HOST, lan=False, grant=grant)
    assert visit() == Deny(DenyReason.PRIVATE_TARGET)
  policy.set_network(APP, HOST, lan=False, grant=PASS)
  assert visit() == Pass()
  store.delete_route(HOST)
  assert visit() == Deny(DenyReason.MISSING_OWNER)
  register(store, app="other.media")
  policy.set_network("other.media", HOST, lan=False, grant=PASS)
  assert visit() == Deny(DenyReason.MISSING_OWNER)
  register(store)
  assert visit() == Pass()
  store.set_sign_in_domain("example.org")
  assert isinstance(visit(), Deny)


def test_switches_and_warm_requests(media):
  policy, store, aid = media
  policy.grant_account(APP, HOST, aid)

  def visit(lan=False, locked=False):
    return policy.admission(APP, HOST, lan=lan, account=aid, locked_down=locked)

  assert visit() == Deny(DenyReason.ROUTE_OFF)
  store.set_internet(APP, HOST, True)
  assert visit(locked=True) == Deny(DenyReason.LOCKDOWN)
  store.set_setting("internet_off", "1")
  assert visit() == Deny(DenyReason.INTERNET_OFF)
  assert visit(lan=True, locked=True) == Pass()
  store.set_setting("internet_off", "")
  assert visit() == Pass()
  queries = []
  store._conn.set_trace_callback(queries.append)
  try:
    for _ in range(100):
      assert visit() == Pass()
  finally:
    store._conn.set_trace_callback(None)
  assert not queries


def test_alias_reserves_name_and_follows_target_switches(media, gateway):
  policy, store, _ = media
  store.put_domain("example.org", "token")
  policy.set_network(APP, HOST, lan=False, grant=PASS)
  policy.add_alias(ALIAS, APP, HOST)
  assert gateway.reserved(ALIAS)
  with pytest.raises(ValueError):
    policy.add_alias(ALIAS, APP, HOST)
  assert policy.admission(APP, ALIAS, lan=False) == Deny(DenyReason.ROUTE_OFF)
  assert policy.browses(APP, ALIAS, lan=True)
  store.set_internet(APP, HOST, True)
  assert policy.browses(APP, ALIAS, lan=False)
  store.set_paused(APP, HOST, True)
  assert not policy.browses(APP, ALIAS, lan=True)
  policy.delete_alias(ALIAS)
  assert not gateway.reserved(ALIAS)
  assert not policy.browses(APP, ALIAS, lan=True)


def test_no_implicit_expansion_of_app_grants(media):
  policy, store, aid = media
  store.q(
    "INSERT INTO grants (domain_account_id, app, app_account) VALUES (?, ?, ?)",
    aid,
    APP,
    "Jordan",
  )
  assert not policy.browses(APP, HOST, lan=True, account=aid)


def test_secondary_route_has_an_owner_but_needs_an_alias(media):
  policy, store, _ = media
  store.put_domain("example.org", "token")
  store.put_route(ALIAS, APP, "example.org", "localhost", 8080, "http", {}, "kelso")
  assert policy.admission(APP, ALIAS, lan=True) == Deny(DenyReason.SECONDARY)
  assert policy.admission("other.media", ALIAS, lan=True) == Deny(
    DenyReason.MISSING_OWNER
  )
  policy.set_network(APP, HOST, lan=False, grant=PASS)
  with pytest.raises(ValueError, match="unused hostname"):
    policy.add_alias(ALIAS, APP, HOST)
  store.delete_route(ALIAS)
  policy.add_alias(ALIAS, APP, HOST)
  assert policy.browses(APP, ALIAS, lan=True)
  store.put_route(ALIAS, APP, "example.org", "localhost", 8080, "http", {}, "kelso")
  assert policy.admission(APP, ALIAS, lan=True) == Deny(DenyReason.INACTIVE_ALIAS)
