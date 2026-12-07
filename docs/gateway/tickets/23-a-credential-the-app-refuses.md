---
type: grilling
status: closed
claimed_by: claude (with operator)
blocked_by: []
---

# A credential the app refuses

## Question

At the credential level the gateway sends the config secret as Basic auth
on every request, from one address. If the app's password drifts from that
secret (changed in the app's own UI, or the bundle's start script did not
run), every request fails, and an app that locks out an address after failed
logins would lock out every visitor. What does the gateway do about it?

## Resolution

Settled with the operator while charting from the fog, 2026-12-07.

**Report it, don't work around it.** When a credential-level app refuses the
gateway's credential, the visitor sees a plain page saying the app refused
the gateway's sign-in and that the operator should check the app's config,
and the gateway logs an error naming the app, the account and the config
that holds its credential (`kelso config <app> --edit`, or restarting the
app so its start script sets the password again). The operator sorts it
out. No retry, no lockout detection, no research into which apps lock out
an address: whatever the app does, the fix is the same config.

**For the build** (not a decision). The gateway does not see the app's
response: ForwardAuth asks it before the request goes on. Stock Traefik's
`errors` middleware on a credential-level route can send a 401 or 403 from
the app to a gateway page instead, which also keeps the browser's own Basic
auth dialog from appearing.
