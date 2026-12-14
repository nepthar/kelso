# The sign-in protocol

How a gateway asks for a visitor to be signed in to an app: one JSON request
and one JSON result. Neither depends on kelso, a socket or a host, so anything
that can carry a JSON object each way can carry one. The two sides:

- **A gateway app**, such as kelso-gw, sends requests.
- **A bundle's sign-in command**, at the `session` level, answers them for its
  app. [Fitting an app to a gateway's sign-in](../kelso/agent_help/sign-in.md)
  is the how-to for writing one, and [`[sign_in]`](manifest.md#sign_in) is
  what the manifest says.

## Where a request travels

| From | To | Carried by |
| --- | --- | --- |
| A gateway app | kelsod on its own host | `POST /sign-in` on kelsod's sign-in socket, which the app gets from a `kelso.sign_in` connection |
| kelsod | A bundle's sign-in command | The request on stdin, the result on stdout, run in the app's container |
| kelsod | kelso on another host | `ssh <user>@<host> kelso sign-in answer`, the request on stdin |

The sign-in socket is separate from the admin socket, so a gateway never holds
control of kelso.

## Starting a sign-in

```json
{
  "do": "start",
  "app": "net.klso.jellyfin",
  "account": "family",
  "session_id": "k3Jx0pQ9vTz1",
  "origin": "https://jellyfin.example.com",
  "accepts": ["headers", "cookies", "local_storage"]
}
```

| Key | Meaning |
| --- | --- |
| `app` | The app id of a loaded app. |
| `account` | The app account to sign the visitor in as. Left out, it asks for a visitor who is no one in the app: pass through. |
| `session_id` | The gateway's name for one visitor's sign-in to one app. See below. Required for an app at the `session` level. |
| `origin` | `https://<host>` or `http://<host>`: the address the visitor's browser uses for the app. Optional. |
| `accepts` | The parts of a result the gateway can apply: any of `headers`, `cookies`, `local_storage`. |

### The result

A result holds only the parts the app needs:

```json
{
  "headers": {"Remote-User": "family", "X-Proxy-Secret": "..."},
  "cookies": {"name": "value"},
  "local_storage": {"jellyfin_credentials": "..."},
  "entry_path": "/web/",
  "session": true,
  "expires_in": 86400
}
```

| Key | Meaning |
| --- | --- |
| `headers` | Sent on every request the gateway passes to the app. An object of strings. |
| `cookies` | Given to the browser once, when it is linked to the app's host. The gateway sets each for that host only, `Secure`, on path `/`. A result cannot ask for any other attribute. |
| `local_storage` | Keys written to the browser's storage for the app's host, once, by a page of the gateway's own. |
| `entry_path` | Where the browser goes first. A path starting with a single `/`. `${return_path}` in it is the path the visitor asked for. |
| `session` | `true` when the result started an app session for this visitor alone. The gateway never reuses such a result for another visitor, and sends `end` when the visitor signs out. Without it, the result is the same for every visitor mapped to the account, and the gateway may keep it. |
| `expires_in` | How many seconds the result is good for, at least: a whole number, ten years at most. After that the gateway sends the same `start` again. Left out, the result is good until ended. It is a length of time, not a time of day, so two hosts need not agree on the clock. |

Three results carry no parts:

- **`{}`** is a yes with nothing to apply: the visitor goes through as they
  are.
- **`{"refused": "plain English"}`** is a no that asking again will not
  change. The gateway tells the visitor they are unauthorized, not that
  something broke.
- **`{"error": "plain English"}`** is a failure: an HTTP error status on the
  socket, or a non-zero exit from a command with the reason as the last line
  of its stderr. That line reaches the gateway's log, so keep secrets out of
  it.

A result that needs a part the request's `accepts` does not list is an error,
never a smaller result: dropping `local_storage`, say, would leave a visitor
who looks signed out with nothing saying why.

### `session_id`

The gateway makes it up, sends the same one every time it repeats a request,
and makes a new one after an `end`.

- Letters, digits, `-` and `_`, at most 64, so it can go into a header or a
  URL as it is.
- A second `start` with an id already seen gives that app session again or
  replaces it. It never leaves two.
- Not a secret, and never the visitor's cookie. An app may show it to its
  admin.

Whatever starts an app session must be able to find it again by this id.
Jellyfin's command uses it as the device id.

## Ending a sign-in

```json
{"do": "end", "app": "net.klso.jellyfin", "session_id": "k3Jx0pQ9vTz1"}
```

The result is `{}`, also for an id with no app session.

## Asking which apps there are

```json
{"do": "apps"}
```

answers with the app ids a `start` could name:

```json
{"apps": ["net.klso.mealie"]}
```

An empty list is a good answer. The request needs no app and no account, so it
also tells a gateway whether a host can be reached at all.

A `do` the answering side does not know is an `error` that names it, which is
how a gateway finds out what the other side can do.

## Asking another host

A request may say where the app is:

```json
{"do": "apps", "host": "harbor.example.com", "user": "kelso"}
```

kelsod forwards it to that host over ssh, without `host` and `user`, and
gives back the answer. `user` is optional. Both are checked first: a host
name's or a user name's characters only, no spaces, no leading `-`. The
request travels on stdin, so nothing a gateway sends becomes part of a
command.

`kelso sign-in answer` on the far host answers only for itself; it refuses a
request that names a host.

Two hosts can run the same app id, so a gateway tells apps apart by address
and app id together.

## How kelso answers

What kelsod, or `kelso sign-in answer`, does with a `start`:

| The app | Answer |
| --- | --- |
| Is not loaded | error |
| Has no route on a gateway provider that signs visitors in | refused |
| Request has no `account` | `{}` |
| Has no sign-in level: no `[sign_in]` section, or one with only `open_paths` or `login_paths` | refused |
| `account` is not one the manifest's `accounts` allows | refused |
| `level = "header"` | `headers` built from the manifest, and its `entry_path`. An error if `accepts` lacks `headers`. |
| `level = "session"` | What the bundle's command prints, checked against this page. An error if the app is not running, or the request has no `session_id`. |

A bundle's command has 15 seconds to print its result. kelso checks it before
passing it on: no unknown keys, each part an object of strings,
no part the request did not accept, and `entry_path` and `expires_in` in the
shapes above.

An `end` runs the command for a `session` level app, and answers `{}` for any
other.

`kelso sign-in test <app> <account>` prints the headers a gateway would send
for a `header` level app, with secrets hidden. It does not run a `session`
level app's command.

## What kelso-gw does with a result

- It sends `start` with a `session_id` each time it links a browser to a
  `session` level app, sets the result's cookies, and writes its
  `local_storage` from a page of its own.
- It sends `end` within a minute of the browser's sign-in ending.
- After `expires_in` it sends `start` again the next time the browser opens a
  page. Requests from a page already loaded go on as they are. An
  `expires_in` under a minute counts as a minute.

## Paths kelso-gw leaves open

A route carries its app's `open_paths` and `login_paths` from
[`[sign_in]`](manifest.md#sign_in) when kelso puts it, with the app's sign-in
level or none: an app behind passcodes alone can have them too. A request
under one of them reaches the app without a sign-in. The gateway matches the
path as it arrived, before the app decodes it, with its ASCII letters in lower
case; the app gets the path unchanged. On an app that tells `/API` from
`/api`, opening `/api` also opens `/API`. Percent-encoded bytes such as
`%20`, `%28` or `%C3%A9` are matched as written, and an open or login path
holds no `%`, so they can never spell one: `/api/photo%20%281%29.jpg` is open
under `/api` like any other path there. The query string is not read.

A path the app might read as a different one is unclear, and the gateway
refuses it with `400` whoever asks, signed in or not, with any sign-in
setting: a `//`, `\`, `;`, or `.` or `..` segment; a percent-encoded `.`,
`/`, `\`, `%`, `;` or control character; a percent-encoded letter, digit,
`-`, `_` or `~` (such as `%6E` for `n`), which needs no encoding; a `%` not
followed by two hex digits; and anything that does not decode to UTF-8
(which rules out overlong forms such as `%c0%ae`). A browser gets a page
saying so, anything else no body. Only an Internet-off refusal comes first.
An app with its sign-in off, on the internet and with no login paths does
not pass through the gateway service, so its paths get no such check.

A visitor without a gateway sign-in reaches an open path with no cookies (one
the app issued could outlive the gateway sign-in that let the browser get it)
and no account headers. [Security](security.md#putting-an-app-on-the-internet)
says what that leaves to the app. A signed-in browser keeps its sign-in and cookies there as anywhere
else, so an app's web client that calls its own API keeps working.

A login path is an open path where each request from a visitor without a
gateway sign-in counts as one attempt, for that app, against the visitor's
address and against the app as a whole. The gateway cannot see the app's
answer, so a sign-in that works counts too. Over either limit, it answers
`429` with no body and a `Retry-After`, and the app never sees the request.
The limits, both under Settings:

- per address: the gateway's passcode attempts per minute, 20 by default.
  An IPv6 address counts by its `/64`, which one visitor usually holds whole.
  Visitors behind one address share it: a household behind one router, or
  everyone who comes through a tunnel such as Cloudflare's, which arrives
  from one address.
- per app: login path requests per app per minute, 200 by default, from
  every address together. It bounds a guess spread over many addresses, and
  while it is reached no one can sign in to the app through a login path.

The gateway counts addresses in 4,096 bins, so some visitors share one and
are limited together.

Login paths are counted even with the app's sign-in off in the gateway, which
then lets every path through.

## The LAN and the internet

kelso-gw sorts every request into the LAN or the internet, and the app never
knows which. A request is from the LAN only when the address Traefik saw is
private (`10/8`, `172.16/12`, `192.168/16`, `fc00::/7`), loopback or
link-local, IPv4 or IPv4-mapped IPv6, and nothing shows it came through a
front proxy: no `CF-Connecting-IP`, `CF-Ray`, `CDN-Loop`, `True-Client-IP`,
`Forwarded` or `Via` header, and no `X-Forwarded-For` or `X-Real-IP` other
than the address Traefik saw. Anything else is the internet. A Cloudflare
Tunnel connects from the host itself, so its headers are what mark its
visitors. Tailscale's `100.64/10` addresses are not private, so a visitor over
Tailscale is from the internet.

The address of the gateway's own Docker network is never the LAN. Docker's
userland proxy, which carries a connection Docker cannot pass on directly
(such as one over IPv6 to a network without it), and anything else forwarding
on the host arrive from it. The gateway reads that address from its default
route when it starts; if it cannot, nothing is the LAN. So a request from the
kelso host itself is from the internet, and on Docker Desktop, where every
visitor arrives from that address, everything is.

Each app has two switches on the gateway's Routes page, both off at first:

- **Internet**: off, a request from the internet is refused with `403`
  before any sign-in page. This holds for an app with its sign-in off too.
- **Open and login paths too**: off, a visitor from the internet meets the
  gateway's sign-in on every path of the app, open and login paths included.
  On, they are open to the internet as to the LAN, and login paths are still
  counted.

A visitor from the LAN always gets the app's paths as its bundle declares
them.

## Not built yet

- **`headers` in a `session` level result** is an error: the gateway keeps
  no headers per visitor.
- **`accounts`, `add_account` and `remove_account`** are names kept for
  listing, making and removing app accounts. They have no shape yet, and a
  gateway never creates an account.
- **Per-route `[sign_in.<route>]` and API token `check`.** Moving `[sign_in]`
  to be keyed by route name (matching `[commands.<name>]` and `[cron.<name>]`)
  and adding a declarative HTTP `GET` check so `kelso-gw` can let native/API
  clients pass when the app vouches for their token. Every sign-in then falls
  into two orthogonal parts on a route—**web sign-in** (gateway vouches for the
  user to the app) and **client / public access** (open paths, login paths, or
  the app vouching for a client's token to the gateway):

  ```text
  [sign_in.<route>]
  ├── Web sign-in (pick 0 or 1):
  │   ├── level = "header"   -> user_header (req), headers, entry_path, accounts
  │   └── level = "session"  -> command (req), accounts
  │
  └── Client / public access (any combination, with or without level):
      ├── open_paths
      ├── login_paths
      └── [sign_in.<route>.check] -> path (req), headers, query (at least one)
  ```

  `check` probes `GET <upstream><path>` forwarding only the matching candidate
  header or query parameter, caches valid/invalid results by `(host, source,
  sha256(value))`, throttles misses like `login_paths`, and answers `401` on
  invalid tokens while stripping gateway cookies and account headers on valid
  ones.
