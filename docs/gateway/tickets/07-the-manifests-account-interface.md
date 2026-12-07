---
type: grilling
status: closed
claimed_by: claude-session
blocked_by:
  - 05-how-the-gateway-signs-a-visitor-into-an-app.md
---

# The manifest's account interface

## Question

What does a bundle write in `manifest.toml` to say how its app's accounts
work?

- Its name. Not "connection", which is taken.
- Its kinds, such as "trusts this header" and "run these commands", following
  the mechanisms already chosen. The trusted-header kind must be a few lines.
- For the command kind: which commands are required (list accounts, start a
  session, end a session), what each prints, and how they relate to the
  existing `[commands]` table.
- How a single-admin app declares itself.
- What the access card shows for it.

## Raised before grilling

- The operator (2026-12-06): what a bundle writes (manifest settings and
  commands) is in effect a sign-in protocol, one per level chosen in "How the
  gateway signs a visitor into an app". The lowest level is a few lines; the
  highest is "call these commands for each operation". The test of a good
  interface: a bundle author and an LLM can spend an afternoon on an app they
  don't know, work out how its sign-in works, name its level, and change only
  the bundle to support it. Nothing in the gateway changes per app.
- Each level's contract must be exact enough to check without the gateway:
  what each command is given, what it prints, and what failure looks like.
- From [What a sign-in means for an app](04-what-a-sign-in-means-for-an-app.md):
  apps with a password and no username. They fit as a single-account app
  with an unnamed account, but may deserve their own special case. A
  single-account app declares its one account and never provisions.
- From [How the gateway signs a visitor into an app](05-how-the-gateway-signs-a-visitor-into-an-app.md):
  five sign-in levels, one per app. No login, header and credential are a
  few manifest lines with no command; session and handoff are bundle
  commands. Every level yields the same thing: headers to add to each
  request, cookies to set in the browser once, or a handoff page. Decide how
  each level is written, what a session command prints (that same shape),
  where a credential's secret lives, where the handoff page's file sits, and
  how the planned unauthenticated path list is written. Pass through needs
  no level, so a bundle may declare none.
- From [Which apps prove the first slice](06-which-apps-prove-the-first-slice.md):
  Mealie's header sign-in needs a name header plus a fixed secret header
  (`X-Mealie-Reverse-Proxy-Secret`, a kelso `auto` secret), so the header
  level carries an optional secret header. AdGuard Home's credential level
  needs its password as plain text for the gateway and as a bcrypt hash in
  `AdGuardHome.yaml`.

## Resolution

Settled with the operator, 2026-12-07. The account interface is written in
`[app] access` and a new `[sign_in]` table.

**Placement.** `access` (`open`, `own`, `gateway`) sits in `[app]` beside
`network_mode`: both are app-wide. The operator overrides it as they do the
network mode, `kelso config <app> access=gateway`, and `access=default` goes
back to the bundle's. `[sign_in]` holds the level and its details; a bundle
without it can still have gateway access, with pass-through mappings only.
Splitting the manifest into `[access.in]` (gateway) and `[access.out]`
(kproxy) was weighed and rejected: `out` would hold one key while its real
allowlist stays in `[connections]`, kproxy also relays routes in, and
`network_mode` would be renamed everywhere for a symmetry the two `[app]`
lines already show.

**`level` decides the other keys**, as `kind` does for a connection; a key
that doesn't belong to the level is refused. Values: `no_login`, `header`,
`credential`, `session`, `handoff`.

**App account names.** One source per bundle:

1. `accounts = ["admin"]`: a fixed list, for one or two accounts fixed by
   the app's setup. `no_login` requires exactly one.
2. A `list_accounts` command in `[sign_in.commands]`, allowed at any level
   and required by none: the app's live list.
3. Neither: the operator types the name.

A bundle gives 1 or 2, not both. Names are checked only when the operator
maps: if there is a list, a name not on it is refused, and so is the
mapping when the list command fails or the app is stopped (naming
`kelso start <app>`). A mapping to an account later renamed in the app is
not re-checked; the app refuses it. Password-only apps get no special case:
the account still has a name, only its credential has no username.

**Every level may add fixed headers**: `headers = { Name = "value" }`,
values may reference config, secrets included.

```toml
[sign_in]
level       = "header"
user_header = "X-Forwarded-User"
headers     = { X-Mealie-Reverse-Proxy-Secret = "${proxy_secret}" }
```

```toml
[sign_in]
level = "credential"

[sign_in.accounts.admin]
user     = "admin"                 # left out for a password-only app
password = "${admin_password}"     # sent as HTTP Basic auth
```

A credential's secret is an ordinary config secret (`default =
"{password:24}"`). Anything the app needs from it, such as AdGuard Home's
bcrypt hash, is the bundle's job, likely a small start script that sets the
admin password from `${admin_password}`. Kelso gains no hashing filter. A
credential other than Basic auth goes in `headers`.

**Commands** live in `[sign_in.commands.<name>]`, with the keys of a
`[commands]` entry (`cmd`, `run_unit`). They are not `[commands]`: never a
Run button, and their output is never logged, since it holds live sessions.
`kelso sign-in test <app> <account>` runs one, checks its output against the
contract and prints it once. (Revised in [The guide for fitting an
app](16-the-guide-for-fitting-an-app.md): it prints the shape with values
hidden, then runs `end_session`.)

- `start_session`: required by `session` and `handoff`. Given the app
  account name as its one argument. Prints one JSON object:
  `{"headers": {…}, "cookies": [{name, value, path, http_only, …}],
  "storage": {…}}`, `storage` for handoff only. Nonzero exit or output that
  doesn't fit is a failure; stderr goes to the gateway's log and the
  visitor sees the "could not sign you in" page.
- `end_session`: optional. Run at sign-out with the same JSON on stdin.
- `list_accounts`: optional. No arguments. Prints a JSON list
  `[{"account": "kids"}, {"account": "parents"}]`. `account` is exactly the
  name `start_session` gets and the header level sends; more keys may come
  later.

Unknown keys in any command's output are refused, as in the manifest.

**Handoff page**: `handoff_page = "handoff.html"`, a file in the bundle. The
gateway serves it at `/.kelso/handoff` on the app's host; the page fetches
its session once from `/.kelso/handoff/session`, writes `storage` into
browser storage and redirects into the app.

**Unauthenticated paths**: `unauthenticated_paths = ["/rest/", …]`, path
prefixes, no patterns, any level, used only under gateway access.

**Access card**: under gateway access, one info line naming the level and
what it means ("header level: the app trusts `X-Forwarded-User`",
"credential level: the gateway holds the `admin` password", "session level:
runs `start_session` in `main`"); under own, that the app signs visitors in
itself. No caution or danger: reaching the app around the gateway is
already refused.

**Passed on.**

- To [How the gateway plugs into kelso](09-how-the-gateway-plugs-into-kelso.md):
  the gateway receives every secret `[sign_in]` references (`headers`
  values, credential passwords), not only `auto` ones; and `[app] access`
  with `kelso config <app> access=`.
- To [How the gateway runs an app's account commands](10-how-the-gateway-runs-an-apps-account-commands.md):
  commands live in `[sign_in.commands]`, their output is never logged, and
  `list_accounts` runs when the operator maps, not only on a visitor's
  request.
- To [A visitor signed in end to end](13-a-visitor-signed-in-end-to-end.md):
  the Mealie and AdGuard Home manifest lines above; AdGuard Home's start
  script sets its password from the config secret.
- To [Jellyfin fitted to the account interface](14-jellyfin-fitted-to-the-account-interface.md):
  the handoff page contract above, held loosely; this is where it is tested.
- To the fog: reporting a mapping whose account the list no longer has;
  provision, remove and reset password stay with the optional account
  commands.

## Revised (2026-12-07)

- **No `[app] access` and no `kelso config <app> access=`.** `[app]` is
  unchanged. A bundle only describes how a gateway *can* hook into its sign-in
  system via optional `[sign_in]`; it never requires a gateway, and bare kelso
  ignores `[sign_in]`.
- **Three levels only:** `header` (Slice 1), `session` (Slice 2), and `handoff`
  (Slice 2). `no_login` and `credential` are dropped, which also removes the
  polymorphic `accounts` table/list conflict (`accounts`, when present, is
  always a list of strings).
- **`session_headers = [...]` (optional, `session`/`handoff`):** declares any
  header names `start_session` may emit so Traefik statically includes them in
  `authResponseHeaders` (forwarding them on `sign_in_as` and stripping
  visitor-spoofed copies on `pass_through`).
- **Optional secrets:** `[config]` / `[adv_config]` allow `default = ""` on
  `secret = true` (still refusing non-empty hardcoded strings), so app-minted
  keys like Jellyfin's `gateway_key` stay honestly unset instead of using a
  fake `unset-{hex:8}` placeholder.
- **LAN-port safety note:** while apps remain reachable at
  `<route_address>:<host_port>`, `header`-level bundles must require a shared
  proxy secret (`headers`) or a trusted-IP check.
