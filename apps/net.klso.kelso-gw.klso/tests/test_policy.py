import asyncio

import pytest
from db import Access, NetworkGrant
from policy import (
  AccountGrant,
  AliasFacts,
  Closed,
  Deny,
  Facts,
  Grant,
  HostFacts,
  Level,
  Network,
  Pass,
  PassIfTokenValid,
  SignIn,
  Visitor,
  access,
  authorize,
  build,
)

import apps

APP = "net.klso.media"
HOST = "media.example.com"
ALIAS = "watch.example.org"
API = NetworkGrant.API
PASS = NetworkGrant.PASS
LAN, NET = Network.LAN, Network.INTERNET
JORDAN, PAT, SAM, GONE = 1, 2, 3, 9
SIGN_IN = {
  "kind": "session",
  "accounts": ["Jordan"],
  "login_paths": ["/login"],
  "open_paths": ["/info"],
  "check": {"path": "/me", "headers": ["Authorization"], "query": []},
}
STORED = apps.SignIn.stored(SIGN_IN)


# ---- build, access and authorize, from plain facts ---------------------------------------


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


# Both steps, as a request takes them: why the host is closed, else what the
# visitor is allowed.
def ask(f, network=LAN, account=None, *, host=HOST, locked_down=False, **request):
  return answer(build(f), host, network, account, locked_down, **request)


def answer(
  table, host, network, account, locked_down, kind=apps.PathKind.SIGN_IN, token=False
):
  who = Visitor(network, account, token)
  shut = access(table, host, network, locked_down)
  return shut or authorize(table, host, who, kind)


def asks(policy, app, host, *, lan, account=None, locked_down=False, **request):
  network = LAN if lan else NET
  who = Visitor(network, account, request.pop("token", False))
  shut = policy.closed(app, host, network, locked_down)
  return shut or policy.authorize(host, who, request.get("kind", apps.PathKind.SIGN_IN))


@pytest.mark.parametrize("network", [LAN, NET])
@pytest.mark.parametrize("grant", [None, API, PASS])
def test_a_network_grant_is_for_its_own_network(network, grant):
  saved = {"lan_grant": grant} if network is LAN else {"internet_grant": grant}
  f = Facts(hosts={HOST: HostFacts(APP, STORED, True, Access(internet=True, **saved))})
  other = NET if network is LAN else LAN
  assert ask(f, other) == Closed.NO_GRANTS
  assert ask(f, other, kind=apps.PathKind.OPEN) == Closed.NO_GRANTS

  page = ask(f, network)
  open_path = ask(f, network, kind=apps.PathKind.OPEN)
  token = ask(f, network, token=True)
  if grant == PASS:
    assert page == open_path == token == Pass()
  elif grant == API:
    assert page == Deny()
    assert open_path == ask(f, network, kind=apps.PathKind.OPEN, token=True)
    assert open_path == Pass(forward_cookies=False)
    assert token == PassIfTokenValid()
  else:
    assert page == open_path == token == Closed.NO_GRANTS


def test_an_account_holds_its_own_grant_and_its_network():
  f = facts(lan_grant=PASS, internet_grant=API, internet=True)
  # Its own grant wins a tie with the network's, and brings the identity.
  assert ask(f, LAN, JORDAN) == ask(f, NET, JORDAN) == Pass("Jordan")
  # A client carrying its own token never inherits a browser identity.
  assert ask(f, NET, JORDAN, token=True) == Pass()
  # A grant with no app account: in, as no one.
  assert ask(f, NET, PAT) == Pass()
  table = build(f)
  assert table.host(HOST, NET).grant_for(PAT).via == "personal"
  # Signed in with nothing here: the network's grant, or denied. Signing in
  # again would not help.
  assert table.host(HOST, LAN).grant_for(SAM).via == "Everyone on LAN"
  assert ask(f, LAN, SAM) == Pass()
  assert ask(f, NET, SAM) == Deny(signed_in=True)
  # An inactive account's grant is never compiled.
  assert GONE not in table.host(HOST, NET).accounts
  assert ask(f, NET, GONE) == SignIn()
  assert ask(f, NET, GONE, token=True) == PassIfTokenValid()


def test_sign_in_is_offered_only_where_an_account_has_a_grant():
  f = facts(internet=True)
  assert ask(f, NET) == SignIn()
  assert ask(f, NET, token=True) == Deny()
  assert ask(f, NET, GONE) == SignIn()
  assert ask(f, NET, GONE, token=True) == Deny()
  f.account_grants.clear()
  assert ask(f, NET) == Closed.NO_GRANTS
  assert not build(f).host(HOST, NET).sign_in_helps


def test_switches_close_a_host_whoever_asks():
  f = facts(lan_grant=PASS, internet_grant=PASS)
  assert ask(f, NET, JORDAN) == Closed.ROUTE_OFF
  assert ask(f, LAN, JORDAN) == Pass("Jordan")
  # The steps are separate: a closed host changes nothing about the visitor.
  assert authorize(build(f), HOST, Visitor(NET, JORDAN)) == Pass("Jordan")
  f = facts(internet=True, paused=True)
  assert ask(f, LAN, JORDAN) == ask(f, NET, JORDAN) == Closed.PAUSED
  f = facts(internet=True)
  assert ask(f, NET, JORDAN, locked_down=True) == Closed.LOCKDOWN
  assert ask(f, LAN, JORDAN, locked_down=True) == Pass("Jordan")
  f.internet_off = True
  assert ask(f, NET, JORDAN) == Closed.INTERNET_OFF
  assert ask(f, host="nope.example.com") == Closed.UNKNOWN_HOST


def test_lost_capabilities_give_less_and_say_so():
  f = facts(lan_grant=API)
  f.hosts[HOST] = HostFacts(APP, apps.SignIn(), True, Access(lan_grant=API))
  table = build(f)
  hp = table.host(HOST, LAN)
  assert hp.anyone.level == Level.NONE
  assert hp.grant_for(JORDAN) == Grant(Level.PASS, None, "personal")
  assert hp.network_warning == "This route no longer declares an API."
  assert "does not support automatic sign-in" in hp.warnings[JORDAN][0]
  renamed = apps.SignIn.stored({**SIGN_IN, "accounts": ["Pat"]})
  f.hosts[HOST] = HostFacts(APP, renamed, True, Access())
  assert "no longer lists" in build(f).host(HOST, LAN).warnings[JORDAN][0]


def test_missing_local_identity_never_substitutes_another_user():
  f = facts(internet=True)
  f.account_grants.append(AccountGrant(APP, HOST, JORDAN, "old_bob", "lan"))
  assert ask(f, LAN, JORDAN) == Pass()
  assert ask(f, NET, JORDAN) == Pass("Jordan")
  assert "Local · old_bob" in build(f).host(HOST, LAN).warnings[JORDAN][0]


def test_saved_grants_follow_the_app_and_hostname_pair():
  f = facts()
  f.hosts[HOST] = HostFacts("other.media", STORED, True, Access())
  assert not build(f).host(HOST, LAN).has_grants
  f.hosts = {}
  table = build(f)
  assert not table.hosts


def test_a_secondary_route_is_closed():
  f = Facts(hosts={ALIAS: HostFacts(APP, STORED, False, Access(lan_grant=PASS))})
  assert ask(f, host=ALIAS) == Closed.SECONDARY


@pytest.mark.parametrize("network", [LAN, NET])
def test_an_alias_is_its_targets_public_site_or_nothing(network):
  f = facts(lan_grant=PASS, internet_grant=PASS, internet=True)
  f.aliases[ALIAS] = AliasFacts(APP, HOST, True)

  def visit(account=None):
    return ask(f, network, account, host=ALIAS)

  # Never an account's grant, even its target's.
  assert visit() == visit(JORDAN) == Pass()
  assert build(f).host(ALIAS, network).target == HOST
  for grant in (API, None):
    f.hosts[HOST] = HostFacts(
      APP, STORED, True, Access(internet=True, lan_grant=PASS, internet_grant=grant)
    )
    assert visit(JORDAN) == Closed.PRIVATE_TARGET
  public = Access(internet=True, internet_grant=PASS)
  f.hosts[HOST] = HostFacts(APP, STORED, True, public._replace(paused=True))
  assert visit() == Closed.PAUSED
  f.hosts[HOST] = HostFacts("other.media", STORED, True, public)
  assert visit() == Closed.MISSING_OWNER
  f.hosts[HOST] = HostFacts(APP, STORED, False, public)
  assert visit() == Closed.SECONDARY
  f.hosts[HOST] = HostFacts(APP, STORED, True, public)
  assert visit() == Pass()
  f.aliases[ALIAS] = AliasFacts(APP, HOST, False)
  assert visit() == Closed.INACTIVE_ALIAS


def test_an_alias_follows_its_targets_internet_switch():
  f = facts(internet_grant=PASS)
  f.aliases[ALIAS] = AliasFacts(APP, HOST, True)
  table = build(f)
  assert access(table, ALIAS, NET) == Closed.ROUTE_OFF
  assert answer(table, ALIAS, LAN, None, False) == Pass()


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
  policy.set_network(APP, HOST, scope="lan", grant=API)
  store.set_internet(APP, HOST, True)
  store.set_paused(APP, HOST, True)
  store.connect()

  def access(**request):
    return asks(policy, APP, HOST, lan=True, account=aid, **request)

  assert access() == Closed.PAUSED
  store.set_paused(APP, HOST, False)
  assert access() == Pass("Jordan")
  assert access(token=True) == Pass()
  store.set_active(aid, False)
  assert access() == Deny() and access(kind=apps.PathKind.OPEN) == Pass(
    forward_cookies=False
  )
  store.set_active(aid, True)
  assert access() == Pass("Jordan")
  store.revoke_account(APP, HOST, aid)
  assert access() == Deny(signed_in=True) and access(token=True) == PassIfTokenValid()
  policy.set_network(APP, HOST, scope="lan", grant=PASS)
  assert access() == Pass()
  assert policy.browses(APP, HOST, network=Network.LAN) == Pass()
  assert policy.browses(APP, HOST, network=Network.INTERNET) is None


def test_owner_and_capability_changes(media):
  policy, store, aid = media
  policy.grant_account(APP, HOST, aid, "Jordan")
  policy.set_network(APP, HOST, scope="lan", grant=API)
  sibling = "admin.example.com"
  register(store, sibling)

  def browses(app=APP, host=HOST, account=aid):
    return policy.browses(app, host, network=Network.LAN, account=account)

  assert not browses(host=sibling)
  store.delete_route(HOST)
  assert asks(policy, APP, HOST, lan=True, account=aid) == Closed.MISSING_OWNER
  register(store, app="other.media")
  for owner in (APP, "other.media"):
    assert not browses(owner)
    expected = Closed.MISSING_OWNER if owner == APP else Closed.NO_GRANTS
    assert asks(policy, owner, HOST, lan=True, kind=apps.PathKind.OPEN) == expected
  register(store, sign_in={**SIGN_IN, "accounts": ["Pat"]})
  assert browses() == Pass() and policy.effective(APP, HOST, LAN, aid)[2]
  register(store, sign_in={})
  assert asks(policy, APP, HOST, lan=True, kind=apps.PathKind.OPEN) == SignIn()
  assert browses() == Pass()
  assert len(policy.effective(APP, HOST, LAN, aid)[2]) == 2
  register(store)
  assert browses() == Pass("Jordan") and not policy.effective(APP, HOST, LAN, aid)[2]
  store.delete_domain_account(aid)
  assert not browses()
  store.forget_app(APP)
  assert not policy.browses(APP, HOST, LAN)


def test_invalid_grants(media):
  policy, store, aid = media
  with pytest.raises(ValueError):
    policy.grant_account(APP, HOST, aid, "Pat")
  with pytest.raises(ValueError):
    policy.grant_account("other.media", HOST, aid)
  register(store, sign_in={})
  with pytest.raises(ValueError):
    policy.set_network(APP, HOST, scope="internet", grant=API)
  with pytest.raises(ValueError):
    policy.grant_account(APP, HOST, aid, "Jordan")


@pytest.mark.parametrize("lan", [True, False])
def test_alias_requires_public_primary(media, lan):
  policy, store, aid = media
  store.put_domain("example.org", "token")
  policy.grant_account(APP, HOST, aid, "Jordan")
  policy.set_network(APP, HOST, scope="lan", grant=PASS)
  store.set_internet(APP, HOST, True)
  for grant in (None, API):
    policy.set_network(APP, HOST, scope="internet", grant=grant)
    with pytest.raises(ValueError):
      policy.add_alias(ALIAS, APP, HOST)
  policy.set_network(APP, HOST, scope="internet", grant=PASS)
  with pytest.raises(ValueError):
    policy.add_alias("other.example.com", APP, HOST)
  policy.add_alias(ALIAS, APP, HOST)
  with pytest.raises(ValueError):
    policy.grant_account(APP, ALIAS, aid)
  store.connect()

  def visit():
    return asks(policy, APP, ALIAS, lan=lan, account=aid)

  assert visit() == Pass()
  for grant in (API, None):
    policy.set_network(APP, HOST, scope="internet", grant=grant)
    assert visit() == Closed.PRIVATE_TARGET
  policy.set_network(APP, HOST, scope="internet", grant=PASS)
  assert visit() == Pass()
  store.delete_route(HOST)
  assert visit() == Closed.MISSING_OWNER
  register(store, app="other.media")
  policy.set_network("other.media", HOST, scope="internet", grant=PASS)
  assert visit() == Closed.MISSING_OWNER
  register(store)
  assert visit() == Pass()
  store.set_sign_in_domain("example.org")
  assert visit() == Closed.INACTIVE_ALIAS


def test_switches_and_warm_requests(media):
  policy, store, aid = media
  policy.grant_account(APP, HOST, aid)

  def visit(lan=False, locked=False):
    return asks(policy, APP, HOST, lan=lan, account=aid, locked_down=locked)

  assert visit() == Closed.ROUTE_OFF
  store.set_internet(APP, HOST, True)
  assert visit(locked=True) == Closed.LOCKDOWN
  store.set_setting("internet_off", "1")
  assert visit() == Closed.INTERNET_OFF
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
  policy.set_network(APP, HOST, scope="internet", grant=PASS)
  policy.add_alias(ALIAS, APP, HOST)
  assert gateway.reserved(ALIAS)
  with pytest.raises(ValueError):
    policy.add_alias(ALIAS, APP, HOST)
  assert asks(policy, APP, ALIAS, lan=False) == Closed.ROUTE_OFF
  assert policy.browses(APP, ALIAS, network=Network.LAN)
  store.set_internet(APP, HOST, True)
  assert policy.browses(APP, ALIAS, network=Network.INTERNET)
  store.set_paused(APP, HOST, True)
  assert not policy.browses(APP, ALIAS, network=Network.LAN)
  store.delete_alias(ALIAS)
  assert not gateway.reserved(ALIAS)
  assert not policy.browses(APP, ALIAS, network=Network.LAN)


def test_secondary_route_has_an_owner_but_needs_an_alias(media):
  policy, store, _ = media
  store.put_domain("example.org", "token")
  store.put_route(ALIAS, APP, "example.org", "localhost", 8080, "http", {}, "kelso")
  assert asks(policy, APP, ALIAS, lan=True) == Closed.SECONDARY
  assert asks(policy, "other.media", ALIAS, lan=True) == Closed.MISSING_OWNER
  policy.set_network(APP, HOST, scope="internet", grant=PASS)
  with pytest.raises(ValueError, match="unused hostname"):
    policy.add_alias(ALIAS, APP, HOST)
  store.delete_route(ALIAS)
  policy.add_alias(ALIAS, APP, HOST)
  assert policy.browses(APP, ALIAS, network=Network.LAN)
  store.put_route(ALIAS, APP, "example.org", "localhost", 8080, "http", {}, "kelso")
  assert asks(policy, APP, ALIAS, lan=True) == Closed.INACTIVE_ALIAS


def test_personal_scope_is_compiled_before_requests(media):
  policy, store, aid = media
  register(store, sign_in={**SIGN_IN, "accounts": ["Alice", "Bob"]})
  store.set_internet(APP, HOST, True)
  policy.grant_account(APP, HOST, aid, "Bob", scope="lan")
  policy.grant_account(APP, HOST, aid, "Alice")
  store.connect()
  assert policy.browses(APP, HOST, network=Network.LAN, account=aid) == Pass("Bob")
  assert policy.browses(APP, HOST, network=Network.INTERNET, account=aid) == Pass(
    "Alice"
  )
  store.revoke_account(APP, HOST, aid, scope="lan")
  assert policy.browses(APP, HOST, network=Network.LAN, account=aid) == Pass("Alice")
  policy.grant_account(APP, HOST, aid, scope="internet")
  store.revoke_account(APP, HOST, aid)
  assert asks(policy, APP, HOST, lan=True) == Closed.NO_GRANTS
  assert asks(policy, APP, HOST, lan=False) == SignIn()
  assert asks(policy, APP, HOST, lan=False, account=aid) == Pass()


def test_anyone_on_any_network_is_additive(media):
  policy, store, aid = media
  store.set_internet(APP, HOST, True)
  policy.set_network(APP, HOST, scope="any", grant=API)
  policy.set_network(APP, HOST, scope="lan", grant=PASS)
  store.connect()
  assert asks(policy, APP, HOST, lan=True, account=aid) == Pass()
  assert asks(policy, APP, HOST, lan=False, account=aid) == Deny(signed_in=True)
  assert asks(policy, APP, HOST, lan=False, kind=apps.PathKind.OPEN) == Pass(
    forward_cookies=False
  )
