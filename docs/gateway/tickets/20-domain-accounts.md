---
type: grilling
status: closed
claimed_by: claude (with operator)
blocked_by:
  - 18-the-gateways-state-files.md
---

# Domain accounts

## Question

How does the gateway keep its own accounts for visitors who sign in to the
whole domain? Designed to the same depth as passcodes, even if built second.
Settle how a domain account is created and named, how its password is set
and stored in the gateway's database, how a visitor or the operator changes or
resets it, and what a domain sign-in asks for (a password only, or more).

## Raised before grilling

- From [What a sign-in means for an app](04-what-a-sign-in-means-for-an-app.md):
  a domain account maps to one app account per app; a domain sign-in
  replaces passcode sign-ins.
- From [The first slice's throttle](12-the-first-slices-throttle.md):
  failed domain sign-ins are limited per sign-in host.
- From [The gateway's state files](18-the-gateways-state-files.md): state
  is a SQLite database; passcodes are hashed with salted `hashlib.scrypt`,
  and domain-account passwords use the same scheme.
- Out of scope: dom-id, and the gateway as an OpenID Connect provider.

## Resolution

Settled with the operator, 2026-12-07. Kept small on purpose: get it working
first.

**A gateway serves one domain plus traffic from the LAN** (`local`). One list
of domain accounts per gateway, valid on both. Visitor sessions stay per
domain, so a visitor signs in once on each, with the same password.

**Everything is a command on `kelso-gw`** (`kelso cmd kelso-gw <name> ...`)
in the first version. The admin page takes these over later.

- `create-user <name>`: creates the account and prints a setup link.
- `reset-password <name>`: ends every session of the account and prints a
  setup link.
- `delete-user <name>`: deletes the account and its mappings, ending its
  sessions.
- `map-user <name> <app> <app account>|--pass-through|--none`: sets or
  removes the account's mapping on one app. A changed mapping unlinks that
  app from the account's sessions, as in
  [Sign-out and expiry](15-sign-out-and-expiry.md).
- `list-users`: every account and its mappings.

**Setup link.** On the sign-in host, single-use, valid 24 hours; the command
prints the expiry beside it. The visitor opens it and chooses their own
password, so the operator never knows or types one. It lands in the
command's run log, which is accepted: a used or expired link is dead. Until
the link is used the account cannot sign in; the attempt shows the usual
"wrong username or password" and the log line says it is not set up.

**Usernames.** Lowercase letters, digits, `.`, `-`, `_`; 1 to 32 characters;
unique ignoring case. No rename and no display name. Mappings point at the
account's id.

**A domain sign-in asks for username and password only.** At least 8
characters, any printable, case-sensitive. The setup page shows the live
guess-time estimate from [The first slice's throttle](12-the-first-slices-throttle.md).
Stored hashed with salted `hashlib.scrypt` in `gateway.db`.

**Cut from the first version** (see the map's Out of scope): a visitor
changing their own password, disabling an account, renaming, second factors.

## Revised (2026-12-07)

- **Moved to Slice 2.** Slice 1 ships passcodes only; domain accounts keep this
  design and build second.
- **CLI/server coordination:** `delete-user`, `reset-password` and `map-user`
  must coordinate cleanly with the running `main` process (no stale in-memory
  session cache, and calling `end_session` where applicable when ending
  `session`/`handoff` app sessions).
