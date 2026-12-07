---
type: grilling
status: closed
claimed_by: claude-session
blocked_by: []
---

# What a sign-in means for an app

## Question

What is the account mapping model? Settle the nouns and the rules the operator
works with, apart from how the gateway carries them out:

- What a PIN belongs to and what it maps to. Several PINs per app is settled;
  the first slice may build one.
- What a domain account is, and whether one mapping covers many apps.
- The outcomes a mapping can have: signed in as an app account, passed through
  to the app's own login, and whether "refused" is a third.
- What an app with no mapping does: open to anyone, or closed.
- Which wins when a visitor is signed in to the domain and the app also has a
  PIN.
- How a single-admin app fits the same model.

## Raised before grilling

- The operator (2026-12-06): some apps should handle sign-in entirely
  themselves, with the gateway only throttling. Vaultwarden is the example: it
  needs its master password whatever the gateway does. This should be a named
  outcome an operator can pick and a bundle can ask for, not a missing
  mapping.

## Resolution

Settled with the operator, 2026-12-06. The words below are now in
`CONTEXT.md` under "Gateway".

**Access.** Each app has one access value, which covers all of its routes:

- **open**: the gateway asks nothing. This is the LAN proxy.
- **own**: the app does its own sign-in; the gateway only throttles
  (Vaultwarden). A bundle can ask for it.
- **gateway**: the visitor signs in through the gateway, and account mappings
  decide what that means.

The bundle may request an access value; with none, the app is open, as kelso
routes are today. Routes or paths that skip sign-in (native and TV clients)
stay in the fog.

**Sign-in methods.**

- A **PIN** belongs to one app, has a name the operator gives it ("kids",
  "grandma") and has exactly one account mapping, of either outcome. Several
  PINs may map to the same app account, so each can be revoked alone. The same
  digits on two apps are two unrelated PINs.
- A **domain account** has at most one account mapping per app. There is no
  domain-wide default: an app the operator hasn't mapped it to is
  unauthorized. To let `ana` pick between app accounts, map her to pass
  through and she gets the app's own login.

**Account mapping outcomes.** Two, for PINs and domain accounts alike:

- **sign in as** `<app account>`: needs a level declared on the bundle's
  sign-in ladder.
- **pass through**: the visitor reaches the app's own login. Works for any
  app, so an app with no declared level can still use gateway access as a PIN
  wall.

"Refused" is not an outcome. A sign-in with no mapping for the app is
**unauthorized**. A mapping only names an app account; whether it exists, and
provisioning it if allowed, is the account interface's business (if not
allowed, no access).

**Precedence.** A visitor is signed in by a domain account or by PINs, never
both. A domain sign-in always wins and replaces every PIN sign-in, on every
app: only domain mappings count while it lasts. A signed-in visitor with no
mapping for an app is unauthorized there even if they know its PIN; they sign
out or use another browser.

**Single-account apps** need no special case: every mapping that signs in
names the one account. Such an app never provisions accounts, so a sign-in
not mapped to that account is always just unauthorized.

**Callout: password-only apps.** Some apps have a password and no username.
They look like single-account apps with an unnamed account, but may deserve a
special case in the account interface. Passed to
[The manifest's account interface](07-the-manifests-account-interface.md).

**Passed on.**

- To [Where a visitor signs in](11-where-a-visitor-signs-in.md): a reserved
  `auth.<domain>` where a visitor signs out and changes their password, later
  where dom-id manages the domain's users.
- To the fog: warning about open apps on a public domain (first-time setup);
  sign-out itself (sign-out and expiry).

## Revised (2026-12-07)

- **`access` (`open`, `own`, `gateway`) is owned solely by `kelso-gw`**, not
  declared in `manifest.toml` and not a `kelso config` key. Bundles stay
  runnable on bare kelso with no gateway awareness; `own` is a gateway UI tag
  indicating the app handles its own login (suppressing public-exposure
  warnings).
- **Domain accounts** stay designed to the same depth, moved to **Slice 2**.
