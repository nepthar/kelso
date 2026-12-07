---
type: grilling
status: closed
claimed_by: claude (with operator)
blocked_by:
  - 14-jellyfin-fitted-to-the-account-interface.md
---

# The guide for fitting an app

## Question

What does the `agent-help` doc say that walks a bundle author and an LLM
through fitting an app to the gateway in an afternoon: finding its sign-in
level, then writing its `[sign_in]` lines, commands and handoff page? Settle
its steps, where it lives beside the manifest docs, and how a bundle author
checks their work (`kelso sign-in test`).

## Raised before grilling

- From [Jellyfin fitted to the account interface](14-jellyfin-fitted-to-the-account-interface.md):
  what the afternoon had to guess. Commands reach a bundle script through an
  `app` volume and secrets through `env`; check which tools the app's image
  has (Jellyfin's has no `jq` or Python), or name a helper unit in
  `run_unit`; `end_session` gets `start_session`'s own bytes; a secret only
  the app can mint is an optional config that fails at sign-in with a
  message naming the fix; a handoff page clears the host's browser storage
  before writing.
- From the fog: an app's own sign-out button is not a real sign-out under
  header or credential sign-in.
- Worked examples to draw on: Mealie (header), AdGuard Home (credential and
  no login) from [A visitor signed in end to end](13-a-visitor-signed-in-end-to-end.md),
  and Jellyfin (handoff).

## Resolution

Settled with the operator, 2026-12-07.

**Where it lives.** Two places, split by kind:

- **Reference** in `docs/manifest.md`, as a `[sign_in]` section beside
  `[commands.<name>]`: `[app] access`, the keys of each level with one short
  snippet per level, the command JSON contracts and the handoff page
  contract. `kelso agent-help manifest` prints it, as today.
- **Walkthrough** as a new topic, `kelso/agent_help/sign-in.md`
  (`kelso agent-help sign-in`), short like `restricted.md`, linking the
  manifest section for every key.

`write-app.md` gets one line after its run step pointing at `kelso
agent-help sign-in`, and the README's docs list a "Fitting an app to the
gateway" line beside "Writing an app". The walkthrough is not merged into
`write-app`: most bundles never take this detour.

**The walkthrough's steps.**

1. Start the app with `kelso start --dev`.
2. Find its level by signing in with `curl` against the dev app and reading
   its docs or source. Ask in this order and stop at the first yes, cheapest
   for the bundle author first:
   1. a "trust a reverse-proxy header" option (Remote-User and the like) →
      `header`;
   2. HTTP Basic auth, or a fixed header credential → `credential`;
   3. a login API answering with a `Set-Cookie` the browser just carries →
      `session`;
   4. a token the page keeps in browser storage → `handoff`.

   `no_login` is not on the ladder: the operator picks it for an app that
   can turn its own auth off.
3. Write the `[sign_in]` lines, commands and handoff page.
4. Check with `kelso sign-in test <app> <account>` (below).
5. Load the gateway on the workstation, map a passcode to an account, and
   ask the operator to type it in a browser. Only a browser proves a cookie
   or a handoff page; an agent drives, a human approves.

**The named ending.** If nothing fits in an afternoon, `access = "own"` (the
app keeps its own login) is a valid result, not a failure. The guide says so,
so an agent does not grind on the handoff level.

**`kelso sign-in test <app> <account>`** (revises
[The manifest's account interface](07-the-manifests-account-interface.md),
which had it print the output once). It never prints a secret or a live
session, because an agent runs it:

- At `session` and `handoff`: runs `start_session`, checks its output
  against the contract, prints its **shape** with values hidden (header
  names, cookie names and attributes, `handoff` keys), then runs
  `end_session` with the same bytes. Reports both; exit 0 only if both pass.
  A revoked session cannot leak, and every test exercises the command ticket
  14 found to be a security requirement.
- At `no_login`, `header` and `credential`: runs nothing. Resolves and
  prints what the gateway would send, names only with secret values hidden
  (`X-Forwarded-User: family`, `X-Mealie-Reverse-Proxy-Secret: <secret>`,
  Basic auth for `admin`), and checks every referenced config exists. It
  sends no request: a 200 from a login page proves nothing without a
  per-app "who am I" path, and step 5 is the proof.

**Things that trip you**, one line each at the end of the walkthrough, from
[Jellyfin fitted to the account interface](14-jellyfin-fitted-to-the-account-interface.md):

- A command reaches a bundle script through an `app` volume, and secrets
  through `env`.
- Check which tools the app's image has (Jellyfin's has no `jq` or Python),
  or name a helper unit in `run_unit`.
- `end_session` gets `start_session`'s exact bytes on stdin.
- A secret only the app can mint is an optional config defaulting to
  `unset-{hex:8}`; the command fails at sign-in with a message naming the
  fix.
- A handoff page clears the host's browser storage before writing.
- Under `header` and `credential` the app's own sign-out button does not
  sign the visitor out. That is expected; a visitor signs out on
  `auth.<domain>/`. The bundle does nothing about it.

**Worked examples** are the real bundles in `apps/`, linked, not copied into
the guide: Mealie (header), AdGuard Home (credential, and its copy at no
login) and Jellyfin (handoff). The slice adds an AdGuard Home bundle (today
`apps/` has only `adguard-pause`) and brings Mealie's and Jellyfin's up to
their manifest lines, so the links depend on those build steps.

**The Unifi case study is updated, not joined.** `docs/case_study.md` gains
a sign-in step that walks the guide's ladder against the Unifi Network
Application; `own` is an acceptable ending there. No second case study, and
no `demo-sign-in` bundle (Mealie covers the header level).

**Passed on.**

- To the roadmap's "Small fixes & docs": the case study runs
  `unifi-network-application:latest`, against `write-app`'s rule to pin
  image tags. Fix it with the sign-in update.
- To the fog, glossary and docs changes that ship with the slice: the
  `[sign_in]` manifest section, the `sign-in` topic, the two links and the
  case study's sign-in step.

## Revised (2026-12-07)

- **Three-level ladder only:** `header` (Slice 1), `session` (Slice 2), and
  `handoff` (Slice 2). `no_login` and `credential` are dropped; there is no
  `[app] access` key in `manifest.toml` (leaving `[sign_in]` out is the valid
  stopping point when an app keeps its own login or only needs a passcode door).
- **LAN-port safety rule for `header` apps:** call out clearly that while apps
  keep their `<route_address>:<host_port>` LAN binding, a `header`-level bundle
  must require a shared proxy secret (`headers`) or a trusted-IP check so LAN
  clients cannot spoof headers at `ip:port`.
- **Updated tips:** use `default = ""` on optional secrets (not `unset-{hex:8}`),
  mount command scripts outside `/kelso`, and avoid raw regex interpolation in
  shell scripts.
- **Worked examples:** Mealie (`header`, Slice 1) and Jellyfin (`handoff`,
  Slice 2); no AdGuard Home bundles.
