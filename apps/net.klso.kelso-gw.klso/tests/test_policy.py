import asyncio

import pytest
from db import NetworkGrant
from policy import Action, Block, Grants, HostStatus, Token, Visitor, resolve

import apps

APP = "net.klso.media"
HOST = "media.example.com"
ALIAS = "watch.example.org"
API = NetworkGrant.API
PASS = NetworkGrant.PASS
PRIVATE = apps.PathKind.SIGN_IN
SIGN_IN = {
  "kind": "session",
  "accounts": ["Jordan"],
  "login_paths": ["/login"],
  "open_paths": ["/info"],
  "check": {"path": "/me", "headers": ["Authorization"], "query": []},
}


def register(store, host=HOST, app=APP, sign_in=SIGN_IN):
  store.put_route(host, app, "example.com", "localhost", 8080, "http", sign_in, "kelso")


@pytest.fixture
def media(gateway):
  register(gateway.store)
  aid = asyncio.run(gateway.store.add_domain_account("jordan", "Jordan", "password"))
  return gateway.policy, gateway.store, aid


@pytest.mark.parametrize("lan", [True, False])
@pytest.mark.parametrize("grant", [None, API, PASS])
def test_network(lan, grant):
  grants = Grants(lan=grant) if lan else Grants(internet=grant)
  sign_in = apps.SignIn.stored(SIGN_IN)
  status = HostStatus(sign_in=sign_in)
  assert not resolve(status, grants, Visitor(lan=not lan)).api
  for signed_in in (True, False):
    visitor = Visitor(lan=lan, account=1 if signed_in else None)
    p = resolve(status, grants, visitor)
    assert p.browser == (grant == PASS)
    assert p.api == bool(grant)
    for path in ("/login", "/info"):
      for token in Token:
        action = p.request(sign_in.path_kind(path), token=token)
        assert (action == Action.PASS) == bool(grant)
        assert action != Action.CHECK_TOKEN
    assert (p.request(PRIVATE, token=Token.VALID) == Action.PASS) == bool(grant)
    assert p.request(PRIVATE, token=Token.INVALID) == (
      Action.PASS if grant == PASS else Action.UNAUTHORIZED
    )
    assert (
      p.request(PRIVATE, token=Token.UNCHECKED)
      == {
        PASS: Action.PASS,
        API: Action.CHECK_TOKEN,
        None: Action.UNAUTHORIZED,
      }[grant]
    )
    if grant == PASS:
      assert p.request(PRIVATE) == Action.PASS
    elif signed_in:
      assert p.request(PRIVATE, navigating=True) == Action.FORBIDDEN
    else:
      assert p.request(PRIVATE, navigating=True) == Action.SIGN_IN
      assert p.request(PRIVATE) == Action.UNAUTHORIZED


def test_overlapping_sources_and_revocation(media):
  policy, store, aid = media
  family = policy.add_group("Family")
  friends = policy.add_group("Friends")
  for group in (family, friends):
    policy.set_member(group, aid, True)
    policy.set_group_grant(APP, HOST, group, True)
  policy.grant_account(APP, HOST, aid, "Jordan")
  policy.set_network(APP, HOST, lan=True, grant=API)
  store.set_internet(APP, HOST, True)
  store.set_paused(APP, HOST, True)
  store.connect()

  def access():
    return policy.permissions(APP, HOST, lan=True, account=aid)

  assert not access().api
  assert access().request(PRIVATE, token=Token.VALID) == Action.PAUSED
  store.set_paused(APP, HOST, False)
  assert access().groups == ("Family", "Friends")
  assert access().app_account == "Jordan"
  assert access().request(PRIVATE) == Action.APP_ACCOUNT
  for token in (Token.UNCHECKED, Token.VALID, Token.INVALID):
    assert access().request(PRIVATE, token=token) == Action.PASS
  store.set_active(aid, False)
  assert access().api and not access().browser and not access().signed_in
  store.set_active(aid, True)
  policy.revoke_account(APP, HOST, aid)
  assert access().request(PRIVATE) == Action.PASS
  policy.set_member(friends, aid, False)
  assert access().groups == ("Family",)
  policy.delete_group(family)
  assert not access().browser and access().api
  policy.set_network(APP, HOST, lan=True, grant=PASS)
  policy.grant_account(APP, HOST, aid)
  policy.revoke_account(APP, HOST, aid)
  assert access().browser and not access().personal


def test_owner_and_capability_changes(media):
  policy, store, aid = media
  policy.grant_account(APP, HOST, aid, "Jordan")
  policy.set_network(APP, HOST, lan=True, grant=API)
  sibling = "admin.example.com"
  register(store, sibling)
  assert not policy.permissions(APP, sibling, lan=True, account=aid).browser
  store.delete_route(HOST)
  assert not policy.permissions(APP, HOST, lan=True, account=aid).api
  register(store, app="other.media")
  for owner in (APP, "other.media"):
    assert not policy.permissions(owner, HOST, lan=True, account=aid).api
  register(store, sign_in={**SIGN_IN, "accounts": ["Pat"]})
  p = policy.permissions(APP, HOST, lan=True, account=aid)
  assert p.personal and p.fallbacks and p.request(PRIVATE) == Action.PASS
  register(store, sign_in={})
  assert not policy.permissions(APP, HOST, lan=True).api
  p = policy.permissions(APP, HOST, lan=True, account=aid)
  assert p.browser
  assert p.fallbacks == (
    "This route no longer declares an API.",
    "This route does not support automatic sign-in.",
  )
  register(store)
  assert policy.permissions(APP, HOST, lan=True, account=aid).app_account == "Jordan"
  store.delete_domain_account(aid)
  assert not policy.permissions(APP, HOST, lan=True, account=aid).browser
  store.forget_app(APP)
  assert not policy.permissions(APP, HOST, lan=True).api


def test_invalid_grants(media):
  policy, store, aid = media
  with pytest.raises(ValueError):
    policy.add_group(" Everyone On LAN ")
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
    return policy.permissions(APP, ALIAS, lan=lan, account=aid).request(
      PRIVATE, navigating=True
    )

  assert visit() == Action.PASS
  assert policy.grants(APP, ALIAS) == Grants(lan=PASS, internet=PASS)
  for grant in (API, None):
    policy.set_network(APP, HOST, lan=False, grant=grant)
    assert visit() == Action.FORBIDDEN
    assert policy.grants(APP, ALIAS) == Grants()
  policy.set_network(APP, HOST, lan=False, grant=PASS)
  assert visit() == Action.PASS
  store.delete_route(HOST)
  assert visit() == Action.FORBIDDEN
  register(store, app="other.media")
  policy.set_network("other.media", HOST, lan=False, grant=PASS)
  assert visit() == Action.FORBIDDEN
  register(store)
  assert visit() == Action.PASS
  store.set_sign_in_domain("example.org")
  assert visit() == Action.FORBIDDEN


def test_switches_and_warm_requests(media):
  policy, store, aid = media
  policy.grant_account(APP, HOST, aid)

  def visit(lan=False, locked=False):
    return policy.permissions(APP, HOST, lan=lan, account=aid, locked_down=locked)

  assert visit().blocked == Block.ROUTE_OFF
  store.set_internet(APP, HOST, True)
  assert visit(locked=True).blocked == Block.LOCKDOWN
  store.set_setting("internet_off", "1")
  assert visit().blocked == Block.INTERNET_OFF
  assert visit(lan=True, locked=True).browser
  store.set_setting("internet_off", "")
  queries = []
  store._conn.set_trace_callback(queries.append)
  try:
    for _ in range(100):
      assert visit().request(PRIVATE) == Action.PASS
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
  assert policy.permissions(APP, ALIAS, lan=False).blocked == Block.ROUTE_OFF
  assert policy.permissions(APP, ALIAS, lan=True).browser
  store.set_internet(APP, HOST, True)
  assert policy.permissions(APP, ALIAS, lan=False).browser
  store.set_paused(APP, HOST, True)
  assert not policy.permissions(APP, ALIAS, lan=True).browser
  policy.delete_alias(ALIAS)
  assert not gateway.reserved(ALIAS)
  assert not policy.permissions(APP, ALIAS, lan=True).browser


def test_no_implicit_expansion_of_app_grants(media):
  policy, store, aid = media
  store.q(
    "INSERT INTO grants (domain_account_id, app, app_account) VALUES (?, ?, ?)",
    aid,
    APP,
    "Jordan",
  )
  assert not policy.permissions(APP, HOST, lan=True, account=aid).browser
  group = policy.add_group("Family")
  policy.set_member(group, aid, True)
  policy.set_group_grant(APP, HOST, group, True)
  p = policy.permissions(APP, HOST, lan=True, account=aid)
  assert p.browser and not p.app_account
  policy.set_group_grant(APP, HOST, group, False)
  assert not policy.permissions(APP, HOST, lan=True, account=aid).browser


def test_open_paths_without_a_token_checker():
  status = HostStatus(sign_in=apps.SignIn(open_paths=("/info",)))
  p = resolve(status, Grants(lan=API), Visitor(lan=True))
  assert p.request(apps.PathKind.OPEN, token=Token.INVALID) == Action.PASS
  assert p.request(PRIVATE, token=Token.UNCHECKED) == Action.UNAUTHORIZED


def test_duplicate_group_name(media):
  policy, _, _ = media
  policy.add_group("Family")
  for name in ("Family", " family "):
    with pytest.raises(ValueError, match="already a group"):
      policy.add_group(name)


def test_secondary_route_has_an_owner_but_needs_an_alias(media):
  policy, store, _ = media
  store.put_domain("example.org", "token")
  store.put_route(ALIAS, APP, "example.org", "localhost", 8080, "http", {}, "kelso")
  p = policy.permissions(APP, ALIAS, lan=True)
  assert p.blocked == Block.SECONDARY
  assert p.request(PRIVATE, navigating=True) == Action.FORBIDDEN
  assert (
    policy.permissions("other.media", ALIAS, lan=True).blocked == Block.MISSING_OWNER
  )
  policy.set_network(APP, HOST, lan=False, grant=PASS)
  with pytest.raises(ValueError, match="unused hostname"):
    policy.add_alias(ALIAS, APP, HOST)
  store.delete_route(ALIAS)
  policy.add_alias(ALIAS, APP, HOST)
  assert policy.permissions(APP, ALIAS, lan=True).browser
  store.put_route(ALIAS, APP, "example.org", "localhost", 8080, "http", {}, "kelso")
  assert policy.permissions(APP, ALIAS, lan=True).blocked == Block.INACTIVE_ALIAS


def test_status_grants_and_visitor_can_be_read_separately(media):
  policy, store, aid = media
  family = policy.add_group("Family")
  policy.set_member(family, aid, True)
  policy.set_group_grant(APP, HOST, family, True)
  visitor = policy.visitor(lan=True, account=aid)
  grants = policy.grants(APP, HOST)
  status = policy.status(APP, HOST)
  assert status.lan is None and status.internet == Block.ROUTE_OFF
  assert grants.groups[aid] == ["Family"]
  assert resolve(status, grants, visitor).browser

  store.set_paused(APP, HOST, True)
  paused = policy.status(APP, HOST)
  assert policy.grants(APP, HOST) is grants
  assert paused.lan == Block.PAUSED and paused.internet == Block.ROUTE_OFF
  p = resolve(paused, grants, visitor)
  assert p.groups == ("Family",) and not p.browser

  store.set_active(aid, False)
  assert policy.status(APP, HOST) == paused
  assert policy.grants(APP, HOST) == grants
  assert policy.visitor(lan=True, account=aid) == Visitor(lan=True)
