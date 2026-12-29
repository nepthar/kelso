# Look at a gateway's requests and block some from the internet

On a host whose gateway is kelso-gw, `kelso gateway` reads the requests it
answered and manages its blocking rules. It works through a provider of kind
`kelso_gw`, the gateway on this host; a `kelso_gw_remote` provider's token may
only add routes. Pass `--provider TAG` when more than one is configured.
`--json` prints the gateway API's JSON.

These change nothing, so an agent may be allowed them alone:

```bash
kelso gateway requests                     # recent requests, newest last
kelso gateway requests --host photos.example.com --blocked --limit 50
kelso gateway requests --address 203.0.113.7
kelso gateway rules                        # active rules; --all adds ended ones
kelso gateway preview --address 203.0.113.0/24 --path-prefix /wp-
```

These change the gateway:

```bash
kelso gateway block --address 203.0.113.0/24 --path-prefix /wp- --for 24h --note "scanner"
kelso gateway unblock r-1a2b3c4d
```

Conditions: `--address` (an address or CIDR), `--host`, `--method`,
`--path` (exact) or `--path-prefix`, and `--user-agent` (contained, any case).
The first three repeat and match any of their values. Every condition given
must hold, and at least one is needed. A path is compared as an app reads it:
decoded, with `.` and `..` resolved, in any case. Nothing matches headers, the
query or the Referer. Text a visitor chose is printed with control and
direction characters as `\uXXXX`; `--json` escapes them too.

A plain IPv6 address is blocked with its whole /64, since one visitor can
usually pick any address in it; the preview says so. Add `/128` to block it
alone.

- A rule only blocks requests from the internet with a 403. It never applies
  to the LAN or the admin page, so it cannot lock out the household.
- `block` shows the preview and asks first. Run `preview` and show the
  operator what it matched, how many of those were answered, and the sample,
  before passing `--yes`. A rule that matched answered requests blocks
  visitors who were let in.
- `--for` is `1h` (default), `24h`, `7d` or `forever`.
- If the gateway stores a rule but its frontend did not take the change,
  `block` and `unblock` print the rule's id and the problem and exit 1. Do not
  retry `block`: check `kelso gateway rules`, where such a rule shows
  `not sent` under BLOCKED.
- A condition the gateway refuses exits 2 and changes nothing.
- Ending an ended rule fails. `kelso gateway rules --all` shows who ended what.
