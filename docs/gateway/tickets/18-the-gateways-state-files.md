---
type: grilling
status: closed
claimed_by: claude (with operator)
blocked_by: []
---

# The gateway's state files

## Question

What does the gateway keep in its own volume, as readable files, so that
erasing kelso leaves something an operator can read? Settle:

- Which files hold the mappings, passcodes and sessions, and their format.
  Traefik's route files are derived from them, not part of them. Passcodes
  are secrets: whether they sit in the volume in the clear, hashed, or as
  kelso secrets.
- Whether visitor sessions survive a gateway restart.
- App sessions: they must survive a restart, or be found and ended after it.
  A restart of the prototype orphaned a Jellyfin token that never expires.
- What is written per change (one file per mapping, or one file per app) and
  how a half-written file is avoided.

## Raised before grilling

- From [Jellyfin fitted to the account interface](14-jellyfin-fitted-to-the-account-interface.md):
  app sessions were in memory, and `end_session` is a security requirement
  at the handoff level.
- From [Sign-out and expiry](15-sign-out-and-expiry.md): sessions slide and
  end after 14 days unused; the operator ends them from the admin page.
- From [How the gateway plugs into kelso](09-how-the-gateway-plugs-into-kelso.md):
  kelso writes one route file per app into the gateway's volume.

## Resolution

Settled with the operator, 2026-12-07.

**The gateway is an ordinary app with a SQLite database.** This replaces
"owns its state as readable files" from the map's settled list. It is the
gateway's state, not kelso's, so none of kelso's own forms (logtab, TOML
state files) apply.

- **One database, `gateway.db`, in a `data` volume.** It holds passcodes and
  their mappings, visitor sessions and app sessions. A kelso backup stops the
  app while it reads `data`, so the copy is consistent; gateway-access apps
  are unreachable for those seconds, which is accepted.
- **Traefik's generated config lives in a `temp` volume.** The gateway
  rebuilds it from the database and kelso's `apps/` files on every start;
  it is not backed up. Kelso's `apps/` folder is unchanged from
  [How the gateway plugs into kelso](09-how-the-gateway-plugs-into-kelso.md).
- **Passcodes are hashed** with `hashlib.scrypt`, salted per passcode. The
  admin page can never show one again; an operator who forgets one sets a new
  one, which ends nothing. Domain-account passwords use the same scheme.
- **Cookie values are stored as SHA-256 hashes**, on the sign-in host and
  app hosts alike, so a copy of the database cannot sign anyone in.
- **App-session bytes are stored exactly as `start_session` printed them**,
  to pipe back to `end_session`. They are live app tokens, no more exposed
  than in the app's own database.
- **Visitor and app sessions survive a restart.** Nothing is done at start:
  sessions stay linked and end the usual ways. Kept in memory and lost on
  restart: one-time `/.kelso/callback` codes, throttle buckets, and "last
  seen" not yet written (at most a minute's worth).
- **An unloaded app keeps its passcodes and mappings.** When kelso deletes
  the app's `apps/` file (unload or purge, which the gateway cannot tell
  apart), the gateway ends that app's sessions and unlinks it from every
  visitor session. The admin page marks it "not loaded" and offers
  **Delete**; reloading the app brings its passcodes back.
- **Migrations from the start, with
  [yoyo-migrations](https://ollycope.com/software/yoyo/latest/)**: plain
  `.sql` files in the gateway's source, applied in order when the service
  starts, tracked in yoyo's own table. Chosen over Alembic because the
  gateway uses `sqlite3` directly and Alembic brings SQLAlchemy. Forward
  only: going back a version is `kelso restore`, which restores the database
  with the bundle it was backed up with.

## Revised (2026-12-07)

- **Kelso's `apps/` folder lives in a `temp` volume** beside Traefik's derived
  config (not in `data`), so `kelso restore kelso-gw` never overwrites live
  routes with stale backup data. Kelso re-syncs `apps/` for running
  gateway-routed apps when `kelso-gw` starts.
- **SQLite concurrency:** enable WAL mode and `busy_timeout` so `kelso cmd
  kelso-gw ...` commands (`admin-link`, and Slice 2 domain-account commands) do
  not contend with ForwardAuth `last_seen` writes.
- **Rotating a passcode ends its active sessions** (revised from "ends
  nothing"; see [ticket 15](15-sign-out-and-expiry.md)).
- **App-session storage (Slice 2):** keep raw `start_session` bytes for now;
  revisit whether to split out a non-secret `end_data` field when building
  Slice 2.
