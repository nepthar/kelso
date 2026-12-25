import asyncio

import pytest
from conftest import grant_account, revoke_account, set_network
from db import Access, Scope
from grant_view import GrantView
from policy import (
  Allow,
  AuthRequest,
  Deny,
  Grant,
  GrantKey,
  Level,
  Network,
  decide,
  grant_problem,
  host_policy,
)
from reach import NETWORK_NAMES, who_can

import apps

APP = "net.klso.media"
HOST = "media.example.com"
API, PASS = Level.API, Level.PASS
LAN, NET = Network.LAN, Network.INTERNET
JORDAN, PAT, SAM = 1, 2, 3
SIGN_IN = {
  "kind": "header",
  "accounts": ["Jordan"],
  "login_paths": ["/login"],
  "open_paths": ["/info"],
  "check": {"path": "/me", "headers": ["Authorization"], "query": []},
}
BROWSER = Allow({"Cookie": "a=1"})
CLIENT = Allow({"Cookie": ""})
CHECKED = Allow({"Cookie": ""}, check_token=True)


def anyone(scope, level):
  return Grant(APP, HOST, None, scope, level)


def account(aid, name=None, scope=Scope.ANY):
  return Grant(APP, HOST, aid, scope, PASS if name is None else Level.USER, name)


def came_to(grant):
  return grant and (grant.level, grant.app_account)


GRANTS = [account(JORDAN, "Jordan"), account(PAT)]


# ---- decide, from plain objects ----------------------------------------------


def make(
  grants=GRANTS,
  sign_in=SIGN_IN,
  local_off=False,
  internet_off=False,
  lan_grant=None,
  internet_grant=None,
  **access,
):
  for scope, level in ((Scope.LAN, lan_grant), (Scope.INTERNET, internet_grant)):
    if level:
      grants = [*grants, anyone(scope, level)]
  stored = apps.SignIn.stored(sign_in)
  route = apps.Route(HOST, "main", "", "http://localhost:1", "kelso", stored)
  app = apps.App(APP, {HOST: route})
  access = Access(**access)
  return host_policy(
    app, route, access, grants, local_off=local_off, internet_off=internet_off
  )


def signed_in(app_account):
  return Allow({"Cookie": "a=1"}, sign_in_as=app_account)


def ask(policy, network=LAN, account=None, uri="/", **request):
  path = policy.path_kind(uri)
  return decide(
    policy, AuthRequest(path, GrantKey(network, account), cookies="a=1", **request)
  )


def code(answer):
  match answer:
    case Deny(code):
      return code
    case Allow():
      return 200


@pytest.mark.parametrize("network, other", [(LAN, NET), (NET, LAN)])
@pytest.mark.parametrize(
  "grant, page, open_path, token",
  [
    (None, 403, 403, 403),
    (API, 401, CLIENT, CHECKED),
    (PASS, BROWSER, BROWSER, BROWSER),
  ],
)
def test_a_network_grant_is_for_its_own_network(
  network, other, grant, page, open_path, token
):
  field = "lan_grant" if network is LAN else "internet_grant"
  policy = make([], **{field: grant})

  def same(answer, expected):
    return expected in (answer, code(answer))

  assert same(ask(policy, network), page)
  for uri in ("/info", "/login"):
    for has_token in (False, True):
      answer = ask(policy, network, uri=uri, has_token=has_token)
      match answer:
        case Allow(headers, guess=guess):
          assert guess == (uri == "/login")
          answer = Allow(headers)
      assert same(answer, open_path)
  assert same(ask(policy, network, has_token=True), token)
  for uri in ("/", "/info"):
    assert code(ask(policy, other, uri=uri, has_token=True)) == 403


def test_signed_in_at_the_gateway_an_app_login_is_not_a_guess():
  assert ask(make(lan_grant=PASS), LAN, PAT, uri="/login") == BROWSER


def test_an_account_holds_its_own_grant_or_its_networks():
  policy = make(lan_grant=PASS, internet_grant=API)
  for network in Network:
    assert ask(policy, network, JORDAN) == signed_in("Jordan")
    # A client carrying its own token never gets the browser's identity too.
    assert ask(policy, network, JORDAN, has_token=True) == BROWSER
    # A grant with no app account: in, as no one.
    assert ask(policy, network, PAT) == BROWSER
  # Signed in with nothing here. Signing in again would not help.
  assert ask(policy, LAN, SAM) == BROWSER
  refused = ask(policy, NET, SAM)
  assert (
    refused.code == 403 and not refused.sign_in and "Your account" in refused.message
  )


def test_sign_in_is_offered_only_where_an_account_has_a_grant():
  offered = ask(make(), NET, web_navigating=True)
  assert offered.code == 401 and offered.sign_in
  # An app client cannot sign in at the gateway.
  assert ask(make(), NET, has_token=True).code == 401
  assert not ask(make(), NET, has_token=True).sign_in
  local = make([account(JORDAN, None, Scope.LAN)])
  assert ask(local, LAN).sign_in
  assert ask(local, NET).code == 403 and not ask(local, NET).sign_in
  for policy in (make([]), make([], internet_grant=API)):
    refused = ask(policy, NET, web_navigating=True)
    assert refused.code == 403 and "Access denied." in refused.message


@pytest.mark.parametrize(
  "policy, lan, internet",
  [
    (make(paused=True), 403, 403),
    (make([account(JORDAN, None, Scope.LAN)]), 200, 403),
    (make(local_off=True), 403, 200),
    (make(internet_off=True), 200, 403),
    (make([]), 403, 403),
  ],
)
def test_a_closed_network_has_no_grants_for_anyone(policy, lan, internet):
  for network, expected in ((LAN, lan), (NET, internet)):
    assert policy.open_on(network) == (expected == 200)
    answer = ask(policy, network, JORDAN)
    assert code(answer) == expected
    for refused in (answer, ask(policy, network), ask(policy, network, has_token=True)):
      match refused:
        case Deny(message=message, sign_in=sign_in) if expected == 403:
          assert "Access denied." in message and not sign_in


def test_a_browser_linked_as_someone_else_signs_in_again():
  policy = make(sign_in={**SIGN_IN, "kind": "session"})
  # Linked: the app already knows this browser by its own cookie.
  assert ask(policy, LAN, JORDAN, linked=True) == BROWSER
  for foreign in (False, True):
    again = ask(policy, LAN, JORDAN, foreign_credentials=foreign)
    assert again.code == 401 and again.sign_in
  # A header sign-in is sent afresh with every request.
  assert ask(make(), LAN, JORDAN) == signed_in("Jordan")


def test_foreign_credentials_are_refused_and_replaced_by_signing_in():
  for policy in (make(), make(lan_grant=PASS)):
    refused = ask(policy, LAN, foreign_credentials=True)
    assert refused.code == 401 and refused.sign_in
    # Signed in and still foreign, as with a token in the address: never a loop.
    again = ask(policy, LAN, JORDAN, linked=True, foreign_credentials=True)
    assert again.code == 401 and not again.sign_in
  alone = ask(make([], lan_grant=PASS), LAN, foreign_credentials=True)
  assert alone.code == 401 and not alone.sign_in


# ---- host_policy: what is saved, compiled ------------------------------------


def test_lost_capabilities_give_less_and_say_so():
  policy = make(sign_in={}, lan_grant=API)
  assert GrantKey(LAN, None) not in policy.grants
  assert came_to(policy.grant_for(GrantKey(LAN, JORDAN))) == (PASS, None)
  nothing = apps.SignIn.stored({})
  assert "does not declare an API" in grant_problem(nothing, anyone(Scope.LAN, API))
  assert "does not support automatic sign-in" in grant_problem(nothing, GRANTS[0])
  listed = apps.SignIn.stored({**SIGN_IN, "accounts": ["Pat"]})
  assert "does not list" in grant_problem(listed, GRANTS[0])


def test_a_grant_for_one_network_replaces_the_one_for_any():
  sign_in = {**SIGN_IN, "accounts": ["Alice", "Bob"]}
  saved = [account(PAT, "Bob", Scope.LAN), account(PAT, "Alice")]
  policy = make(saved, sign_in)
  assert ask(policy, LAN, PAT) == signed_in("Bob")
  assert ask(policy, NET, PAT) == signed_in("Alice")
  # Lost, it never falls back to the other identity.
  policy = make(saved, {**SIGN_IN, "accounts": ["Alice"]})
  assert ask(policy, LAN, PAT) == BROWSER
  assert ask(policy, NET, PAT) == signed_in("Alice")


# ---- Policy: built from the store --------------------------------------------


def register(store, host=HOST, app=APP, sign_in=SIGN_IN):
  store.put_route(host, app, "example.com", "localhost", 8080, "http", sign_in, "kelso")


@pytest.fixture
def media(gateway):
  register(gateway.store)
  aid = asyncio.run(gateway.store.add_domain_account("jordan", "Jordan", "password"))
  return gateway.policy, gateway.store, aid


def test_every_change_rebuilds_the_policy(media):
  policy, store, aid = media

  def visit(network=LAN, **request):
    return ask(policy.host(HOST), network, aid, **request)

  grant_account(policy, APP, HOST, aid, "Jordan")
  set_network(policy, APP, HOST, scope="lan", grant=API)
  store.connect()
  assert visit() == signed_in("Jordan")
  assert visit(NET) == signed_in("Jordan")
  store.set_paused(APP, HOST, True)
  assert visit().code == 403
  store.set_paused(APP, HOST, False)
  store.set_setting("local_off", "1")
  assert visit().code == 403 and visit(NET) == signed_in("Jordan")
  store.set_setting("local_off", "")
  store.set_setting("internet_off", "1")
  assert visit(NET).code == 403 and visit() == signed_in("Jordan")
  store.set_setting("internet_off", "")
  store.set_active(aid, False)
  assert GrantKey(LAN, aid) not in policy.host(HOST).grants
  assert not policy.host(HOST).offered
  store.set_active(aid, True)
  assert visit() == signed_in("Jordan") and policy.host(HOST).offered
  revoke_account(policy, APP, HOST, aid)
  assert visit().code == 403 and visit(uri="/info") == CLIENT
  set_network(policy, APP, HOST, scope="lan", grant=PASS)
  assert visit() == BROWSER
  assert came_to(policy.browses(APP, HOST, LAN)) == (PASS, None)
  assert policy.browses(APP, HOST, NET) is None
  store.put_domain("example.org", "token")
  store.choose_sign_in_domain("example.org")
  assert visit().code == 403


def test_grants_follow_the_app_and_hostname_pair(media):
  policy, store, aid = media
  view = GrantView(policy)
  grant_account(policy, APP, HOST, aid, "Jordan")
  sibling = "admin.example.com"
  register(store, sibling)
  assert not policy.browses(APP, sibling, LAN, aid)
  store.delete_route(HOST)
  assert policy.host(HOST) is None
  register(store, app="other.media")
  for owner in (APP, "other.media"):
    assert not policy.browses(owner, HOST, LAN, aid)
  [orphan] = view.orphans()
  assert (
    orphan[:3] == (APP, HOST, "other.media") and orphan.grants[-1][1].account == aid
  )
  register(store, sign_in={**SIGN_IN, "accounts": ["Pat"]})
  assert came_to(policy.browses(APP, HOST, LAN, aid)) == (PASS, None)
  assert view.broken() == [
    (
      HOST,
      aid,
      "jordan",
      "Any network · Jordan — This route does not list that app account.",
    )
  ]
  register(store)
  assert came_to(policy.browses(APP, HOST, LAN, aid)) == (Level.USER, "Jordan")
  assert not view.broken() and not view.orphans()
  store.delete_domain_account(aid)
  assert not policy.browses(APP, HOST, LAN, aid)


def test_invalid_grants(media):
  policy, store, aid = media
  with pytest.raises(ValueError):
    grant_account(policy, APP, HOST, aid, "Pat")
  with pytest.raises(ValueError):
    grant_account(policy, "other.media", HOST, aid)
  register(store, sign_in={})
  with pytest.raises(ValueError):
    set_network(policy, APP, HOST, scope="internet", grant=API)
  with pytest.raises(ValueError):
    grant_account(policy, APP, HOST, aid, "Jordan")


def test_a_warm_request_makes_no_queries(media):
  policy, store, aid = media
  grant_account(policy, APP, HOST, aid)
  assert ask(policy.host(HOST), LAN, aid) == BROWSER
  queries = []
  store._conn.set_trace_callback(queries.append)
  try:
    for _ in range(100):
      assert ask(policy.host(HOST), LAN, aid) == BROWSER
  finally:
    store._conn.set_trace_callback(None)
  assert not queries


@pytest.mark.parametrize("scope", [Scope.LAN, Scope.INTERNET])
@pytest.mark.parametrize("for_anyone", [True, False])
@pytest.mark.parametrize("op", ["create", "update", "delete"])
def test_a_test_says_what_the_operation_gives(media, scope, for_anyone, op):
  policy, store, aid = media
  view = GrantView(policy)
  set_network(policy, APP, HOST, scope="any", grant=API)
  grant_account(policy, APP, HOST, aid, "Jordan")
  who = None if for_anyone else aid
  gid = store.grant_like(APP, HOST, who, "any")["id"]
  g = Grant(APP, HOST, who, scope, PASS)
  before = policy.host(HOST)
  [said] = view.test(op, gid, g)
  assert policy.host(HOST) is before
  match op:
    case "create":
      policy.create(g)
    case "update":
      policy.update(gid, g)
    case "delete":
      policy.delete(gid)
  after, names = policy.host(HOST), view.names()
  networks = {name: network for network, name in NETWORK_NAMES.items()}
  assert said.sections
  for found in said.sections:
    assert found.who == who_can(after, networks[found.network], names)


def test_a_grant_is_saved_once_for_a_visitor_host_and_network(media):
  policy, store, aid = media
  g = policy.create(Grant(APP, HOST, aid, Scope.LAN, PASS))
  with pytest.raises(ValueError, match="already a grant"):
    policy.create(g)
  other = policy.create(g._replace(scope=Scope.INTERNET))
  with pytest.raises(ValueError, match="already a grant"):
    policy.update(other.id, g)
  # An update keeps the id and whoever the grant is for.
  moved = policy.update(g.id, g._replace(account=None, scope=Scope.ANY))
  assert moved == g._replace(scope=Scope.ANY) == policy.get(g.id)
  assert policy.delete(other.id) == other
  with pytest.raises(LookupError):
    policy.get(other.id)


def test_a_saved_grant_says_whether_it_does_what_it_says(media):
  policy, store, aid = media

  def states(account=aid):
    rows = GrantView(policy).rows(account)
    return {row.grant.scope: (row.state.label, row.state.note) for row in rows}

  grant_account(policy, APP, HOST, aid, "Jordan")
  assert states() == {"any": ("ok", "")}
  store.set_setting("internet_off", "1")
  assert states() == {
    "any": (
      "ok",
      "Works from the internet once Internet access is enabled.",
    )
  }
  store.set_setting("internet_off", "")
  store.set_setting("local_off", "1")
  assert states() == {
    "any": (
      "ok",
      "Works from the local network once Local access is enabled.",
    )
  }
  store.set_setting("local_off", "")

  register(store, sign_in={**SIGN_IN, "accounts": ["Jordan", "Pat"]})
  # One network's app account replaces the other only there.
  grant_account(policy, APP, HOST, aid, "Pat", scope="lan")
  note = (
    "From the local network, the grant over the local network as Pat applies instead."
  )
  assert states() == {"any": ("warning", note), "lan": ("ok", "")}
  # Two that come to the same do not overrule each other.
  grant_account(policy, APP, HOST, aid, "Jordan", scope="lan")
  assert states() == {"any": ("ok", ""), "lan": ("ok", "")}
  # Normal adds nothing to being signed in.
  grant_account(policy, APP, HOST, aid, None, scope="lan")
  note = "The grant over any network as Jordan applies instead."
  assert states() == {"any": ("ok", ""), "lan": ("warning", note)}
  revoke_account(policy, APP, HOST, aid, scope="lan")

  set_network(policy, APP, HOST, scope="lan", grant=PASS)
  set_network(policy, APP, HOST, scope="any", grant=API)
  assert states(None)["any"][0] == "warning" and states(None)["lan"] == ("ok", "")

  store.set_active(aid, False)
  assert states() == {"any": ("warning", "This account is deactivated.")}
  store.set_active(aid, True)
  store.set_paused(APP, HOST, True)
  assert states() == {"any": ("warning", "Takes effect once this host is resumed.")}
  store.set_paused(APP, HOST, False)
  register(store, sign_in={**SIGN_IN, "accounts": ["Pat"]})
  assert states()["any"][0] == "alert" and "does not list" in states()["any"][1]
  store.delete_route(HOST)
  assert states()["any"][0] == "alert" and "no route" in states()["any"][1]
