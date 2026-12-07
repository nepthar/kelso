---
type: grilling
status: closed
claimed_by: claude (with operator)
blocked_by:
  - 07-the-manifests-account-interface.md
---

# How the gateway runs an app's account commands

## Question

How does the gateway get an app's account commands run? Giving the gateway
the kelsod admin socket is the likely answer, and kelso calls that out as a
danger. Is there something narrower: a kelsod endpoint that runs only declared
account commands, or kelso running them and writing the results where the
gateway reads them? The same channel also gives the gateway the secrets an
app's `[sign_in]` references, which it holds in memory only. What does the
gateway's access card say?

## Raised before grilling

- The operator (2026-12-06), in [How the gateway signs a visitor into an app](05-how-the-gateway-signs-a-visitor-into-an-app.md):
  the gateway will have kelsod socket access, at least to run commands.
  Narrower is still welcome. The first slice runs no commands; the session
  and handoff levels are the first to need them. A command runs on a
  visitor's first request to the app after sign-in; a failure shows the
  visitor a gateway page and goes to the log, with no retry.
- From [The manifest's account interface](07-the-manifests-account-interface.md):
  commands live in `[sign_in.commands]`, not `[commands]`; their output
  holds live sessions and is never logged. `list_accounts` runs when the
  operator maps an account, so it is not only run on a visitor's request.
- From [How the gateway plugs into kelso](09-how-the-gateway-plugs-into-kelso.md):
  this ticket now covers secrets too. The gateway's per-app files hold only
  secret refs; kelsod gives the gateway the values, and only those an app's
  `[sign_in]` references. The first slice needs this (Mealie's header
  secret, AdGuard Home's password) even though it runs no commands. The
  access card says the gateway reads other apps' sign-in secrets.

## Resolution

Decided with the operator, 2026-12-07.

- **The gateway pulls over `kelso.admin`.** Its manifest declares
  `admin = { kind = "kelso.admin", desc = "Admin access to kelso and this
  host, including reading secrets" }`. The access card is that connection's
  usual DANGER line; there is no separate line for secrets. On Docker
  Desktop, where a mounted socket doesn't work, an `api_address` adv_config
  (empty means the socket) gives kelsod's TCP address, as kelso-ui does.
- **Two new admin endpoints.** The admin API doesn't return secret values
  and runs commands only as async jobs recorded on Activity, so it gains:
  - `GET /sign-in/{app}/secrets`: the values of the secrets the app's
    `[sign_in]` references, and no others.
  - `POST /sign-in/{app}/cmd/{name}`: runs that `[sign_in.commands]` entry
    in its `run_unit` and waits for it. The body carries the arguments and
    stdin (the account for `start_session`, the session JSON for
    `end_session`). The response is stdout, stderr and the exit code.
    Nothing goes on Activity, and kelsod kills the command after 30 seconds.
    `list_accounts` uses the same endpoint.
- **A check on the target app, not the caller.** Both endpoints return 403
  unless the app's access is `gateway`, and 404 for a command name its
  `[sign_in.commands]` doesn't have. kelsod does not identify the caller:
  anyone on the admin socket is still admin.
- **When secrets are fetched.** The gateway fetches an app's secrets when it
  reads that app's file (at startup and whenever kelso rewrites it) and keeps
  them in memory only until the file goes away. A changed secret takes
  effect when kelso next rewrites the file, which it does on start.
- **Logging.** Each command run gets one line in the gateway's log: app,
  command, account, exit code and stderr. Its stdout is never logged.
  kelsod records nothing.
- **Push was weighed and rejected.** Having the provider call the gateway's
  API, as kelso's other providers do, would carry only secrets. A gateway
  that restarts on its own would lose them without kelsod knowing (kelsod
  doesn't watch docker events), a push while the gateway is stopped would
  need a replay path, and commands would still need the gateway to ask
  kelsod.
- **Later, off this map.** Serving the `/sign-in` endpoints on their own
  socket (a `gateway.sock` beside the admin socket) as part of socket-based
  auth for kelsod. The gateway's endpoints stay the same; only its
  connection changes. On the roadmap.

**Passed on.**

- To [A visitor signed in end to end](13-a-visitor-signed-in-end-to-end.md):
  the gateway fetches Mealie's header secret and AdGuard Home's password
  through `GET /sign-in/{app}/secrets`, and declares `api_address` for the
  workstation.
- To [Jellyfin fitted to the account interface](14-jellyfin-fitted-to-the-account-interface.md):
  `start_session` runs through `POST /sign-in/{app}/cmd/start_session`,
  with a 30-second limit the visitor waits through.

## Revised (2026-12-07)

- **Dedicated `gateway.sock` (`kelso.gateway` connection) instead of
  `kelso.admin` — built in Slice 1.** `kelso-gw` is the most internet-exposed
  container on the host, so it does not receive `kelso.admin`. `kelsod` serves
  only `/sign-in/*` on a separate `gateway.sock` (first step toward splitting
  `admin.sock`, `gateway.sock`, and a future `app.sock`). On Docker Desktop,
  `gateway_api_address` (or `api_address`) points to that listener over TCP.
- **Target-app check without core `access`:** both endpoints return 403 unless
  the app declares `[sign_in]` and has a route registered on a gateway
  provider, and 404 for unknown command names.
- **Slice 1 vs. Slice 2:** Slice 1 needs only `GET /sign-in/{app}/secrets`.
  `POST /sign-in/{app}/cmd/{name}` moves to **Slice 2** and must pass
  arguments safely via `shlex.quote` or `argv` (never raw shell string
  concatenation).
