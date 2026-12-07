---
type: grilling
status: closed
claimed_by: claude (with operator)
blocked_by:
  - 08-the-gateways-proxy-and-shape.md
---

# The first slice's throttle

## Question

What is the one global token bucket in the first slice? Decide whether it is
one for the whole gateway or one per app ("the total traffic this app can
handle"), its default size, what a throttled visitor sees, how the operator
changes it, and whether the sign-in page gets its own fixed limit so that an
8-digit PIN cannot be guessed. Leave room for the later layers without
designing them.

## Raised before grilling

- From [The gateway's proxy and shape](08-the-gateways-proxy-and-shape.md):
  the throttle is Traefik's own `rateLimit`
  middleware, with no ForwardAuth hop. Research: Traefik has no constant
  bucket key; `requestHost` gives one bucket per host name, and a route with
  both a `.local` name and a domain would get two.

## Resolution

Decided with the operator, 2026-12-07. **PIN** is renamed **passcode** in
`CONTEXT.md`, the map and the open tickets; closed tickets keep the old word.
The old `_Avoid_: passcode` had no recorded reason.

**The throttle is against guessing a secret, not against load.** A request
bucket shared by every visitor would throttle the family on one Jellyfin
stream or Mealie page load while barely slowing a guesser. So the "one
global bucket" is a limit on failed sign-in attempts, and Traefik's
`rateLimit` is not in the first slice.

- **Two kinds of bucket, in the gateway service's memory**, reset on restart:
  one per app for failed passcode attempts (an attempt is checked against all
  of the app's passcodes), and one per sign-in host for failed domain
  sign-ins. Only failures count. Global, not per address: anyone who reaches
  the sign-in host can lock an app out for a minute. Accepted because in a
  small cloud the operator wants to hear of every lockout, and per-address
  buckets are out of scope.
- **Default: 3 failed attempts a minute.** An `[adv_config]` key of the
  gateway app, `sign_in_attempts_per_minute`, covers both kinds, is passed
  into `run.main`'s environment and is changed with `kelso config`.
- **A throttled visitor** sees the sign-in page with "Too many wrong attempts
  for Mealie. Try again in 40 seconds." Until then every attempt is refused
  unchecked, a right one included.
- **The sign-in page gives nothing away about a passcode's shape.** It has
  two sections: one secret field for a passcode, with no length or digit
  hint, and a username and password form for a domain sign-in.
- **Passcodes are typed by the operator**: at least 6 characters, any
  printable character, case-sensitive. No strength rules. Where a passcode is
  set, a live estimate updates as the operator types, from the character
  types used (10 for digits only, up to 95), the passcode count on the app and
  the limit: "With 6 digits and 3 passcodes on this app, someone can guess one
  in ~39 days or less if a passcode is weak, like abc123 or letmein." It says
  "digits" for digits only, "characters" otherwise. Domain-account passwords
  get the same estimate, counting one password.
- **Every sign-in attempt is logged**, right or wrong, one line each: the
  outcome, the app or sign-in host, the visitor's address, and the passcode's
  name or the account's username. A username that doesn't exist is logged as
  unknown, not as typed. A lockout gets its own line with the window and
  count. The secret is never logged. These lines are the hook for telling the
  operator about lockouts later.
- **`own` apps get no gateway throttle** in the first slice; they rely on
  their own login limits. The glossary's `own` drops "the gateway only
  throttles".

**Passed on.**

- To the fog: the operator is told when a sign-in lockout happens.
- Out of scope: operator-defined throttle buckets and a UI for request
  limits, which is where `own` apps and load protection go.

## Revised (2026-12-07)

- **Two-tier buckets (per IP + global fallback),** still in-memory and reset on
  restart:
  - **Primary:** per client IP + app (default **5 failed attempts a minute**)
    so a single internet scanner locks itself out rather than locking out the
    entire household.
  - **Fallback:** global per app (default **20 failed attempts a minute**) to
    stop distributed guessing and emit a `lockout` log line so the operator can
    intervene. (Accepted that an attacker can still trigger the global fallback
    and DoS sign-in until the operator steps in.)
  - Same pair applies per sign-in host for domain sign-ins in Slice 2.
  - Both limits live in `kelso-gw`'s `[adv_config]`, and Traefik only trusts
    `X-Forwarded-For` from explicitly configured upstream proxies.
