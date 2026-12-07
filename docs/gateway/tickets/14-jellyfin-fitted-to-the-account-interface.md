---
type: prototype
status: closed
claimed_by: claude (with operator)
blocked_by:
  - 07-the-manifests-account-interface.md
---

# Jellyfin fitted to the account interface

## Question

Does the interface survive a hard app? A throwaway run of the afternoon the
operator described: starting from the Jellyfin bundle and the interface as
decided, work out with an LLM how Jellyfin's sign-in works, name its level,
and write the manifest settings and commands for it. Jellyfin keeps its token
in browser storage and accepts no trusted header; the research suggests an
admin API key approving a Quick Connect code as a way to start a session
without a stored password.

The answer records where the interface was unclear, what the bundle author
had to guess, and what a guide for this afternoon needs to say. If Jellyfin
fits no level, that reopens "How the gateway signs a visitor into an app".

## Raised before grilling

- From [How the gateway signs a visitor into an app](05-how-the-gateway-signs-a-visitor-into-an-app.md):
  Jellyfin's level is expected to be handoff: a bundle command starts the
  app session and the bundle's handoff page writes it into browser storage.
  Check whether that page is really a few readable lines. Its API paths for
  native and TV clients would be unauthenticated paths.
- From [The manifest's account interface](07-the-manifests-account-interface.md):
  `start_session` prints `{headers, cookies, storage}`; `handoff_page`
  names a bundle file served at `/.kelso/handoff`, which fetches its
  session once from `/.kelso/handoff/session`. Held loosely; test it here.
- From [How the gateway runs an app's account commands](10-how-the-gateway-runs-an-apps-account-commands.md):
  the gateway runs `start_session` through `POST /sign-in/{app}/cmd/start_session`.
  It waits for the result, and kelsod kills the command after 30 seconds.
- From [A visitor signed in end to end](13-a-visitor-signed-in-end-to-end.md):
  `/.kelso/callback` expires every app cookie on the host but leaves browser
  storage alone, so the handoff page must overwrite whatever an earlier
  mapping left there.

## Resolution

Run with the operator, 2026-12-07, on the workstation's Docker Desktop. The
prototype is [prototypes/14-jellyfin/](../prototypes/14-jellyfin/): ticket
13's stub gateway with the handoff level added, stock Traefik, and
Jellyfin 12.1 from the bundle's image. Commands run through Docker's exec API
in place of kelsod. `./setup.sh` there runs it again (first-run wizard, an
`admin` and a `family` user, an API key); passcodes `family1`, `admin1` and
`passthru`.

**Jellyfin fits the handoff level. The interface survives, with four
changes.** In a real browser, a `family` passcode lands on Jellyfin's home
page as `family`, with no Jellyfin login. Switching to `admin` and back, and
to pass through, behaves as decided once `end_session` works.

**How Jellyfin's bundle does it.** One script, `bundle/sign-in.sh`, mounted
from an `app` volume, behind all three commands:

- `start_session <account>`: looks up the user's id, asks Quick Connect for a
  code as a new device (`kelso-<random>`), approves it for that user with an
  admin API key, and trades its secret for the user's token. No user
  password is stored anywhere. The research's inferred route works as
  described. It takes 50 to 200 ms.
- `end_session`: deletes that device in Jellyfin, which revokes its token at
  once (the next request gets 401 and the web client shows its login).
- `list_accounts`: every Jellyfin user.

The handoff page is about 25 readable lines. It clears the host's browser
storage, writes the gateway's device id to `_deviceId2` and a server entry
(server id, the address the visitor used, token, user id) to
`jellyfin_credentials`, then goes to the return path. The web client takes
the device id as its own, so Jellyfin's dashboard shows one device and one
live session per visitor.

**Decided.**

1. **`storage` becomes `handoff`.** `start_session`'s output is
   `{headers, cookies, handoff}`. `handoff` is a free-form JSON object the
   gateway gives the bundle's page untouched from `/.kelso/handoff/session`;
   the page decides what goes into browser storage. Literal key/values could
   not work: Jellyfin's stored address must be the one the visitor uses,
   which only the page knows (`location.origin`).
2. **`end_session` gets `start_session`'s own bytes.** The gateway keeps the
   output exactly as printed and pipes it back on stdin, so a bundle only
   ever parses what it wrote. Found the hard way: the stub re-encoded the
   JSON with spaces, and the bundle's grep missed it.
3. **`end_session` is required at the handoff level**, optional at session.
   It runs whenever an app session ends: sign-out, a changed mapping, the
   14-day expiry and the operator ending a session. A failure is logged as an
   error that names the app session as possibly still valid. This is a
   security requirement, not tidiness. With the broken `end_session`,
   `family`'s token stayed valid in browser storage, which outlives the
   cookie reset at `/.kelso/callback`, and a **pass-through** visitor in the
   same browser opened Jellyfin as `family`.
4. **An app-minted secret is an optional config that fails at sign-in.**
   Jellyfin mints API keys itself, after its first-run wizard, so the bundle
   cannot generate one and cannot require one (a config with no default
   stops the app starting). The bundle declares
   `gateway_key = { secret = true, default = "unset-{hex:8}" }`, passes it to
   `main` in `env`, and its script exits nonzero with "make an API key in
   Jellyfin's dashboard, then `kelso config jellyfin gateway_key=<key>`"
   while the value starts with `unset-`. The visitor gets the "could not sign
   you in" page; the operator reads why in the gateway's log. No new kelso
   rule. A "needed only for gateway access" config flag was weighed and not
   taken.

```toml
[adv_config]
gateway_key = { secret = true, default = "unset-{hex:8}", desc = "A Jellyfin API key for the gateway (Dashboard > API Keys)" }

[volumes]
# ...the bundle's existing volumes, plus:
sign_in = { kind = "app", src = "sign-in.sh" }

# [run.main] volumes gains   sign_in = "/kelso/sign-in.sh"

[run.main.env]
# ...beside JELLYFIN_PublishedServerUrl:
JELLYFIN_GATEWAY_KEY = "${gateway_key}"

[sign_in]
level        = "handoff"
handoff_page = "handoff.html"

[sign_in.commands.list_accounts]
cmd = "/kelso/sign-in.sh list"

[sign_in.commands.start_session]
cmd = "/kelso/sign-in.sh start"

[sign_in.commands.end_session]
cmd = "/kelso/sign-in.sh end"
```

**Where the interface was unclear, and what the bundle author had to guess.**

- How a command reaches a bundle script and a secret. Answered by existing
  kelso: an `app` volume and `env`. Nothing in the gateway docs says so.
- Which tools the app's image has. Jellyfin's has `curl` and `bash` but no
  `jq` or Python, so the script reads JSON with grep, which is fragile.
  `run_unit` could name a helper unit with better tools; this bundle did not
  need one.
- That `storage` was not literal (decision 1), and the format of
  `end_session`'s stdin (decision 2).

**For the gateway's build** (not decisions, things to get right).

- A redirect from ForwardAuth must be absolute: Traefik resolves a relative
  `Location` against the gateway's own address, not the app's.
- App sessions were in memory. Restarting the stub orphaned a `family`
  device that Jellyfin never expires. Whether visitor and app sessions
  survive a restart is now sharper (see the map's fog).

**Passed on.**

- To "The guide for fitting an app": the afternoon's steps and the guesses
  above. Now a ticket.
- To the fog, native and TV clients: Jellyfin's API is at the root, beside
  `/web/`, so a prefix list of unauthenticated paths cannot say "everything
  but the web client".
- To the fog, state files: app sessions must outlive a gateway restart, or
  be found and ended afterwards, because a handoff app's token may never
  expire.
- To the fog, the operator is told: a failed `end_session` is an app
  session that may still be valid.

## Revised (2026-12-07 — Slice 2 notes)

- **Optional secret replaces `unset-{hex:8}`:** `gateway_key` uses
  `default = ""` on `secret = true` (now allowed by
  [ticket 07](07-the-manifests-account-interface.md)), and `sign-in.sh` checks
  `[ -n "$KEY" ]` instead of `unset*`.
- **Mount outside `/kelso`:** `/kelso` is reserved by `manifest.py`, so mount
  `sign-in.sh` at e.g. `/app/sign-in.sh`.
- **Delivery of `handoff.html`:** kelso copies `handoff_page` into `kelso-gw`'s
  `temp` volume beside `apps/<app-id>.toml` (e.g., `apps/<app-id>.handoff.html`).
- **Build hardening for Slice 2:**
  - Hold a per-`(sid, app)` lock around `start_session` in `main` so parallel
    requests (`/` + `/favicon.ico`) cannot mint and orphan duplicate Jellyfin
    devices.
  - In `handoff.html`, guard the redirect with
    `back.startsWith("/") && !back.startsWith("//")` (preventing protocol-relative
    open redirects).
  - In `sign-in.sh`, avoid unescaped regex interpolation of `$account` in
    `grep` so metacharacters in usernames cannot match the wrong user.
- **LAN TVs & native clients:** because apps keep their normal
  `<route_address>:8096` LAN binding, local TVs and native Jellyfin clients
  continue to work on the LAN directly without needing `unauthenticated_paths`.
