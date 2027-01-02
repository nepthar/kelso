# The sign-in protocol

A gateway can admit a visitor to a shared page on its own. When it also
needs the app to know the visitor as an app account, it asks for a sign-in
with one JSON request and one JSON result.

| Who vouches for whom? | Example | What happens |
| --- | --- | --- |
| Gateway for visitor | Mealie in a browser | The gateway supplies the app account in a header. |
| Gateway for visitor | Jellyfin in a browser | The bundle command starts a session for that browser. |
| App for client | Jellyfin on a TV | The TV signs in to Jellyfin. The gateway asks Jellyfin about its token over HTTP. |

The last case is independent of the browser protocol. Both can apply on
the same route. The TV session belongs to Jellyfin. Signing out of the
gateway in a browser leaves the TV alone.

For a Normal grant, kelso-gw handles admission locally. It skips `start`
when there is no app account to supply. The protocol also accepts a
request without `app_account` for callers that send one.

See [Fitting an app to a gateway's sign-in](../kelso/agent_help/sign-in.md)
for a walkthrough and [the manifest reference](manifest.md#sign_inroute)
for the keys on each route.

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
  "route": "main",
  "app_account": "family",
  "app_session_id": "k3Jx0pQ9vTz1",
  "origin": "https://jellyfin.example.com",
  "accepts": ["cookies", "local_storage"]
}
```

| Key | Meaning |
| --- | --- |
| `app` | The app id of a loaded app. |
| `route` | The name of the app's route the visitor is on, as its manifest has it. Required. |
| `app_account` | The app account to sign the visitor in as. Left out, it asks for a visitor who is no one in the app. |
| `app_session_id` | The gateway's name for one visitor's sign-in to one app. See below. Required for an app of kind `session`. |
| `origin` | `https://<host>` or `http://<host>`: the address the visitor's browser uses for the app. Optional. |
| `accepts` | The parts of a result the gateway can apply: any of `headers`, `cookies`, `local_storage`. |

### The result

A header result for an app such as Mealie can look like this.

```json
{
  "headers": {"X-Forwarded-User": "family", "X-Mealie-Reverse-Proxy-Secret": "..."},
  "entry_path": "/login?redirect=${return_path}"
}
```

That request must accept `headers`. For the Jellyfin request above,
kelso-gw accepts cookies and browser storage. A simplified result follows.

```json
{
  "local_storage": {"jellyfin_credentials": "..."},
  "session": true
}
```

| Key | Meaning |
| --- | --- |
| `headers` | Sent on every request the gateway passes to the app. An object of strings. |
| `cookies` | Given to the browser once, when it is linked to the app's host. The gateway sets each for that host only, `Secure`, on path `/`. A result cannot ask for any other attribute. |
| `local_storage` | Keys written to the browser's storage for the app's host, once, by a page of the gateway's own. |
| `entry_path` | Where the browser goes first. A path starting with a single `/`. `${return_path}` in it is the path the visitor asked for. |
| `session_token` | The opaque bearer token a `session` command gives this browser in `local_storage`. Return it when the app accepts that token independently of the browser session. |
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
  of its stderr.

The text of a `refused` or an `error` reaches the gateway's log, and an
`error`'s its operator's Auth Log, never the visitor. Keep secrets out of it.

A result that needs a part the request's `accepts` does not list is an error,
never a smaller result: dropping `local_storage`, say, would leave a visitor
who looks signed out with nothing saying why.

### `app_session_id`

The gateway makes it up, sends the same one every time it repeats a request,
and makes a new one after an `end` or when the visitor's sign-in changes, such
as to another account.

- Letters, digits, `-` and `_`, at most 64, so it can go into a header or a
  URL as it is.
- A second `start` with an id already seen replaces that app session, or gives
  it again if it is for the same account. It never leaves two.
- Not a secret, and never the visitor's cookie. An app may show it to its
  admin.

Whatever starts an app session must be able to find it again by this id.
Jellyfin's command uses it as the device id.

## Ending a sign-in

```json
{"do": "end", "app": "net.klso.jellyfin", "route": "main", "app_session_id": "k3Jx0pQ9vTz1"}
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

## Asking which accounts an app has

```json
{"do": "accounts", "app": "net.klso.jellyfin", "route": "main"}
```

answers with the app's current account names:

```json
{"accounts": ["alice", "bob"]}
```

For a route with `[sign_in.<route>.commands] accounts`, kelso runs that command
in the app's container and splits stdout into non-empty lines. Otherwise it
returns `{"accounts": []}`.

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
| Has no such route, or the route is not on a gateway provider that signs visitors in | refused |
| Request has no `app_account` | `{}` |
| The route has no sign-in kind: no `[sign_in.<route>]` section, or one with no `kind` | refused |
| `app_account` is not one a header can carry when the kind is `header` (printable Latin-1) | refused |
| `kind = "header"` | `headers` built from the manifest, and its `entry_path`. An error if `accepts` lacks `headers`. |
| `kind = "session"` | What the bundle's command prints, checked against this page. An error if the app is not running, or the request has no `app_session_id`. |

A bundle's command has 15 seconds to print its result. kelso checks it before
passing it on: no unknown keys, each part an object of strings,
no part the request did not accept, and `entry_path` and `expires_in` in the
shapes above.

An `end` runs the command if the loaded route still uses a session command.
An unloaded app or a route without that integration answers `{}`. In those
cases the gateway stops asking, even if the app retained a session in its data.

`kelso sign-in test <app> <account>` prints the headers a gateway would send
for an app of kind `header`, with secrets hidden (`--route <name>` when the app
signs in on several routes). It does not run a `session`
app's command.

## What kelso-gw does with a result

- It sends `start` with an `app_session_id` each time it links a browser to a
  `session` app, sets the result's cookies, and writes its
  `local_storage` from a page of its own. The page fetches the data once,
  after checking the browser link and grant again.
- For session cookies and the reported `session_token`, the gateway keeps
  hashes bound to the app session until cleanup succeeds. It checks cookie
  names and values, bare header and query values, and token words in
  Authorization headers. This keeps a signed-out browser from using those
  credentials through a public grant while the app is slow to end a session.
  Apps must still revoke the session themselves. Credentials in other formats,
  separate app logins and direct connections to the app are outside this check.
- It sends `end` within a minute of the browser's sign-in ending.
- After `expires_in` it sends `start` again the next time the browser opens a
  page. Requests from a page already loaded go on as they are. An
  `expires_in` under a minute counts as a minute.

## Paths kelso-gw leaves open

A route carries its own `open_paths` and `login_paths` from
[`[sign_in.<route>]`](manifest.md#sign_inroute) when kelso puts it, with a sign-in
kind or none: an app that signs no one in as an account can have them too. A request
under one of them can skip gateway sign-in if Anyone has a grant on that network, App only or Normal. The gateway matches the
path as it arrived, before the app decodes it, with its ASCII letters in lower
case; the app gets the path unchanged. On an app that tells `/API` from
`/api`, opening `/api` also opens `/API`. Percent-encoded bytes such as
`%20`, `%28` or `%C3%A9` are matched as written, and an open or login path
holds no `%`, so they can never spell one: `/api/photo%20%281%29.jpg` is open
under `/api` like any other path there. The query string is not read. The
gateway splits an open or login path and the request's path on `/`: the
request is under it when each of the entry's parts equals the request's part
in the same place, or is a `*` over a part that is not empty. A `*` stands
for one whole segment, whatever it holds: `/items/*/images` covers
`/items/42/images/primary`.

A path the app might read as a different one is unclear, and the gateway
refuses it with `400` whoever asks, signed in or not, with any sign-in
setting: a `//`, `\`, `;`, `#`, control character, or `.` or `..` segment; a percent-encoded `.`,
`/`, `\`, `%`, `;` or control character; a percent-encoded letter, digit,
`-`, `_` or `~` (such as `%6E` for `n`), which needs no encoding; a `%` not
followed by two hex digits; and anything that does not decode to UTF-8
(which rules out overlong forms such as `%c0%ae`). A browser gets a page
saying so. Other requests get no body. The proxy refuses a disabled or
paused address, an Internet request to a route not open to it, or a
locked-down route itself, before asking the gateway.
For requests reaching `/forward-auth`, the gateway rejects an unclear URI
before looking up the hostname or visitor, even on public routes.

A visitor relying on an App only grant reaches an open path with no cookies (one
the app issued could outlive the gateway sign-in that let the browser get it)
and no account headers. [Security](security.md#putting-an-app-on-the-internet)
says what that leaves to the app. A signed-in browser keeps its sign-in and cookies there as anywhere
else, so an app's web client that calls its own API keeps working.

A login path is an open path where each request from a visitor without a
gateway sign-in counts as one attempt against the visitor's address, on any
app. The gateway makes this decision before the app answers, so a sign-in
that works counts too. The proxy reports the hostname and HTTP result later
for the Auth Log. A GET that loads or redirects to a form does not appear
as a successful sign-in. Over 20 a minute, it answers `429` with a `Retry-After`, and a line saying
so in a browser. The app never sees the request. An IPv6 address counts by its `/64`, which one visitor
usually holds whole. Visitors behind one address share it: a household behind
one router, or everyone who comes through a front proxy or unconfigured tunnel
that arrives from one address. A configured source supplies each visitor's verified address.

A login path request from the internet also counts
toward the app's lockdown, right or wrong, with tokens the app refuses and its
own answers of `401`, `403` and `429`. One network, a `/24` or an IPv6 `/56`,
adds at most 20 in ten minutes. 300 in ten minutes close the app to the internet
for 5 minutes, signed-in visitors and app tokens included. Open internet
requests end. Bouncer drops connections matching the lockdown filter.
Requests reaching the gateway get `429` with a `Retry-After`, and a browser
gets a line asking it to try again later. The LAN is unaffected. Status lifts a
lockdown.

The gateway counts addresses in 4,096 bins, so some visitors share one and
are limited together.

Anonymous login attempts count even when everyone has Normal access.

## A token the app vouches for

Every sign-in on a route has two parts that do not depend on each other: the
web sign-in, where the gateway vouches for a visitor to the app, and what
clients and the public reach without one, where the app's own login vouches
for a client to the gateway.

```text
[sign_in.<route>]
├── Web sign-in (pick 0 or 1):
│   ├── kind = "header"   -> user_header (req), headers, entry_path, commands.accounts
│   └── kind = "session"  -> commands.session (req), commands.accounts
│
└── Client / public access (any combination, with or without kind):
    ├── open_paths
    ├── login_paths
    └── [sign_in.<route>.check] -> path (req), headers, query (at least one)
```

A phone or TV app signs in to the app itself on a login path and carries the
app's token from then on. With Anyone granted App only and a bundle [`check`](manifest.md#check),
kelso-gw can admit that client on protected paths. Normal leaves token
validation to the app.

- It applies to a request with no gateway sign-in, on a path that is neither
  open nor a login path, that carries a value in at least one header or query
  parameter the check names. With none, the request meets the gateway's
  sign-in as before.
- The gateway sends `GET <check.path>` to the route's own upstream, with every
  named header and parameter the request carries, under the route's host
  name. A header goes as it arrived; a parameter is decoded and encoded
  again. It sends nothing else of the
  request, follows no redirect and reads no body. Of a parameter given twice
  it sends the first. kelsod is not asked.
- 2xx is a yes, kept for five minutes. `401` or `403` is a no, kept for thirty
  seconds and answered `401` with no body. Anything else, or no answer in
  five seconds, is a `502` and is not kept.
- An answer is kept in memory under a hash of the upstream, the host, the
  check path and what was sent, so the gateway holds no token and an answer
  never outlives a change to any of them.
- A no counts as one login path request against the address and, from the
  internet, toward the app's lockdown. A question the app could not answer counts
  nowhere, so an app that is down neither throttles its clients nor locks itself
  down.
  A yes never counts, so a
  client's own token cannot lock it out. Over a limit the answer is `429` and
  the app is not asked. Requests carrying the same values at once share one
  question, and four questions at most are out at a time. It counts even when
  the client hangs up before the answer. With 32 questions already waiting, a
  new one is answered `503`.
- A value longer than 4096 characters is not a token and is never sent.
- A header's words are sorted before hashing, so a client
  that writes one header's fields in a new order each time, as Swiftfin does,
  is asked about once.
- A request the app said yes to reaches it with no cookies and no account
  headers, as on an open path.
- The check is offered to whoever reaches the app: the LAN, and the
  internet when the route's Internet switch is on.

## One domain signs in

Register routes on the sign-in domain. Other domains cannot serve routes yet.
It is the first domain added, or `sign_in_domain` in `kelso config kelso-gw`.
Changing it signs visitors out.

## The LAN and the internet

kelso-gw sorts every request into the LAN or the internet, and the app never
knows which. Its frontend decides once per request, from the connection, and
tells the gateway service in `Kelso-Gw-Origin`; a visitor's own copy is
removed. A request is from the LAN only when the connection's address is
private (`10/8`, `172.16/12`, `192.168/16`, `fc00::/7`), loopback or
link-local, IPv4 or IPv4-mapped IPv6, and nothing shows it came through a
front proxy: no `X-Forwarded-For`, `X-Real-IP`, `Forwarded`, `Via`,
`CF-Connecting-IP`, `CF-Ray`, `CDN-Loop` or `True-Client-IP` header, in any
case and with `_` for `-`. Anything else is the internet. A visitor through a
Bouncer relay or a [source](../apps/net.klso.kelso-gw.klso/README.md#sources)
is always from the internet. Sources must match both a peer IP and a generated
TLS server name. The frontend refuses a wrong peer, direct use of a configured
peer, a retired server name, or direct traffic carrying a configured visitor
header or any of the forwarding IP headers above (all except `Via` and
`CDN-Loop`). It drops a source request without a valid visitor address.
It strips incoming proxy headers, including configured custom headers,
before forwarding. Apps see `192.0.0.8` for a private address reported by a
source. Rules, logs and limits use the reported address.

Tailscale's `100.64/10` addresses
are not private, so a visitor over Tailscale is from the internet unless you
add `100.64.0.0/10` (or its IPv6 prefix) to `extra_lan_subnets` in
`kelso config kelso-gw --edit`.

The address of the gateway's own Docker network is never the LAN. Docker's
userland proxy, which carries a connection Docker cannot pass on directly
(such as one over IPv6 to a network without it), and anything else forwarding
on the host arrive from it. The frontend reads that address from its default route when
it starts; if it cannot, nothing is the LAN. So a request from the kelso host
itself is from the internet, and on Docker Desktop, where every visitor
arrives from that address, everything is.

Pause blocks both networks. Local and Internet each have a whole-gateway
on/off switch on Status that preserves grants; Internet starts off on a fresh
install. A hostname is offered to the internet only when Internet is on and at
least one active grant covers Internet. When Internet is off or no hostname has
an Internet grant, direct internet visitors get `403` for every name, the
sign-in host included. When at least one hostname is offered, a direct outside
request for any other hostname gets the same `404` as an unknown hostname.

### How a request gets in

Grant **who** access to **hostname** over **network** as **access**.
The full app ID must still own that hostname. A separately published port
bypasses these checks.

| Who | Network | Access |
| --- | --- | --- |
| Anyone, including signed-in visitors | Local, Internet or Any | App only or Normal |
| All domain accounts | Local, Internet or Any | Normal or User (Themselves on header routes) |
| A domain account | Local, Internet or Any | Normal or User (an app account) |

Normal leaves sign-in to the app. User adds automatic sign-in on routes that
support it. If the app stops offering the account, Normal remains. App only
requires declared open paths, login paths or a token check. A TV authenticates
to the app directly and cannot establish a domain account through its token.

Themselves supplies the local username in the configured header. It includes
future accounts. On an open header route a browser signed in at Home can follow
a direct link. A domain cookie containing only `1` tells the gateway to check
Home on a page visit. The session cookie stays on Home. Without a session the
browser returns as a guest. A direct link to an open session app leaves the
app's own login alone. Launch it from Home to use the mapped account.

Grants add access. For a visitor on a network, the first difference wins.

1. User before Normal before App only.
2. A personal grant before All domain accounts before Anyone.
3. A grant for that network before Any.

A personal User grant on Any therefore overrides Themselves on Local. Among
personal grants, John with User(alice) on
Any and User(bob) on Local gets Bob at home and Alice on the internet.
If Bob disappears from the app's account list, Local falls back to Normal.
Alice still applies on the internet. People names the missing account
and shows both results beside the saved grants.

```text
Request for a hostname on Local or Internet
|
+-- Is the host available on this network?
|   No  -> Refuse (missing owner, disabled, paused, lockdown or no grants)
|   Yes
|
+-- What access does this visitor have here?
    |
    +-- User    -> Normal, plus automatic sign-in unless carrying an app token
    +-- Normal  -> Pass through to the app
    +-- App only
    |   +-- Declared login path? -> Throttle, then pass without browser cookies
    |   +-- Declared open path?  -> Pass without browser cookies
    |   +-- App token?           -> Pass only if the app verifies it
    |   +-- Otherwise            -> Try domain sign-in below
    +-- None
        |
        +-- Signed out and a domain account could get in on this network?
            Yes -> Send a navigating browser to Home to sign in
            No  -> Refuse
```

Requests with an app token and non-browser requests never receive the sign-in redirect. Every pass still
checks ownership of Kelso-issued credentials. Anonymous login attempts are
throttled even with Normal access. Declaring a login path does not expose it.
For example, with only John's Internet grant, Jellyfin's
`/Users/AuthenticateByName` stays behind domain sign-in.

## Not built yet

- **`headers` in a `session` result** is an error: the gateway keeps
  no headers per visitor.
- **`add_account` and `remove_account`** are names kept for making and removing
  app accounts. They have no shape yet, and a gateway never creates an account.
