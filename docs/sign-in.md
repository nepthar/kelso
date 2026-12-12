# The sign-in protocol

How a gateway asks for a visitor to be signed in to an app: one JSON request
and one JSON result. Neither depends on kelso, a socket or a host, so anything
that can carry a JSON object each way can carry one. The two sides:

- **A gateway app**, such as kelso-gw, sends requests.
- **A bundle's sign-in command or sign-in service**, at the `session` level,
  answers them for its app. A command answers `start` and `end`; a service
  answers those and also `describe` and `check`, which let a gateway recognise
  a client that signed in to the app by itself, such as a TV app.
  [Fitting an app to a gateway's sign-in](../kelso/agent_help/sign-in.md) is
  the how-to for writing one, and [`[sign_in]`](manifest.md#sign_in) is what
  the manifest says.

## Where a request travels

| From | To | Carried by |
| --- | --- | --- |
| A gateway app | kelsod on its own host | `POST /sign-in` on kelsod's sign-in socket, which the app gets from a `kelso.sign_in` connection |
| kelsod | A bundle's sign-in command | The request on stdin, the result on stdout, run in the app's container |
| kelsod | A bundle's sign-in service | `POST /sign-in` on the service's port, the request as the body, the result as the answer. See [A sign-in service](#a-sign-in-service) |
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
| Has no sign-in level: no `[sign_in]` section, or one with `open_paths` alone | refused |
| `account` is not one the manifest's `accounts` allows | refused |
| `level = "header"` | `headers` built from the manifest, and its `entry_path`. An error if `accepts` lacks `headers`. |
| `level = "session"` | What the bundle's command prints, or its sign-in service answers, checked against this page. An error if the request has no `session_id`, or if the command's unit is not running (for a service: its unit, and kproxy for an app behind it). |

A bundle's command has 15 seconds to print its result. kelso checks it before
passing it on: no unknown keys, each part an object of strings,
no part the request did not accept, and `entry_path` and `expires_in` in the
shapes above.

An `end` runs the command for a `session` level app, and answers `{}` for any
other.

An app with a sign-in service is asked in place of a command, for `start` and
`end` alike, with the same allowance and the same checks.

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

A route carries its app's `open_paths` from [`[sign_in]`](manifest.md#sign_in)
when kelso puts it, with the app's sign-in level or none: an app behind
passcodes alone can have open paths too. A request under one of them reaches
the app without a sign-in. The gateway reads the path as it arrived, before
the app decodes it, and treats it as open only when the app cannot read it
differently: no `//`,
`\`, `;`, `.` or `..` segment, no percent-encoded `.`, `/`, `\`, `%`, `;` or
control character, and nothing that does not decode to UTF-8 (which rules
out overlong forms such as `%c0%ae`). Anything else asks for a sign-in as
usual. The query string is not read.

A visitor without a gateway sign-in reaches an open path with no cookies (one
the app issued could outlive the gateway sign-in that let the browser get it)
and no account headers. [Security](security.md#putting-an-app-on-the-internet)
says what that leaves to the app. A signed-in browser keeps its sign-in and cookies there as anywhere
else, so an app's web client that calls its own API keeps working.

## Asking what an app's paths need

A gateway asks this of an app with a [sign-in service](#a-sign-in-service)
when the app starts, and may ask again at any time:

```json
{"do": "describe", "app": "net.klso.jellyfin"}
```

The result sorts the app's paths into kinds:

```json
{
  "open": ["/web/**", "/System/Info/Public", "/Items/*/Images/**"],
  "login": ["/Users/AuthenticateByName"],
  "sign_out": ["/Sessions/Logout"],
  "ignore_case": true
}
```

| Key | Meaning |
| --- | --- |
| `open` | Paths that need no sign-in. |
| `login` | Paths that need no sign-in, where each request counts as a sign-in attempt for the gateway's limit on wrong guesses. |
| `sign_out` | Paths that need a sign-in and end the client's session: the gateway forgets it once the request has passed. |
| `ignore_case` | `true` when the patterns match without regard to case. `false` when left out. |

Every key may be left out, and `{}` is a good answer. A path no pattern
matches needs a sign-in: the gateway's own, or a session a `check` found.
The kinds say what a path needs, never who is asking: the gateway alone
decides whether a visitor is on the LAN or the internet, and what that
allows.

Each entry is a path pattern, matched against the whole path as it arrived
(still percent-encoded) and without the query string:

- It starts with `/` and is made of segments split by `/`.
- `*` inside a segment matches any run of characters but `/`, including
  none. A segment holds at most two.
- `**` as the whole last segment matches the rest of the path, including
  nothing more: `/Items/*/Images/**` covers `/Items/1f2e/Images`,
  `/Items/1f2e/Images/` and `/Items/1f2e/Images/Primary`.
- Everything else is literal, in the characters
  [`open_paths`](manifest.md#sign_in) allows: letters, digits and
  `` . _ ~ ! $ & ' ( ) + , = : @ - ``. No empty, `.` or `..` segment, except
  that a pattern may end in `/`, which then matches only a path ending in
  `/`.
- With `ignore_case`, letters match either case.

`/Videos/*/stream` covers `/Videos/9/stream` and not
`/Videos/9/stream.mp4`; `/Videos/*/stream.*` covers the second and not the
first. `/System/Info/Public` covers that path alone. Matching takes time in
proportion to the path's length.

kelso refuses the whole result for:

- more than 64 patterns in all, or one over 256 characters;
- a pattern that breaks the rules above;
- an `open` or `login` pattern that matches every path, such as `/**` or
  `/*/**`.

`kelso/lib/path_patterns.py` is the matcher, in the standard library alone,
so a gateway can carry a copy.

A gateway applies the same reading of a path as for
[open paths](#paths-kelso-gw-leaves-open): a path the app could read
differently is not open, whatever a pattern says.

## Checking a client's own sign-in

A gateway asks this when a request on a path that needs a sign-in belongs to
no session it knows: the request may carry a sign-in the app gave the client
itself, such as a TV app's token.

```json
{
  "do": "check",
  "app": "net.klso.jellyfin",
  "method": "GET",
  "path": "/Items/1f2e/Images/Primary",
  "query": "api_key=0123456789abcdef0123456789abcdef&maxWidth=300",
  "headers": {
    "authorization": "MediaBrowser Client=\"Roku\", Token=\"0123456789abcdef0123456789abcdef\"",
    "user-agent": "Roku/DVP-12.5"
  },
  "client": "203.0.113.7"
}
```

| Key | Meaning |
| --- | --- |
| `method` | The request's method, upper case. |
| `path` | The path as it arrived, still percent-encoded, without the query. |
| `query` | The query string as it arrived, without the `?`. `""` for none, never left out. |
| `headers` | An object of the request's headers. Names are lower case. A header sent more than once is one value, its values joined with `, ` in the order they came, except `cookie`, joined with `; `. |
| `client` | The visitor's IP address as a string, as the gateway saw it. |

The request's body is never sent. Each of `path`, `query` and a header's
value is at most 8192 characters, and at most 100 headers are sent; kelso
refuses a check that breaks this, or one with a key missing.

The result is a refusal:

```json
{"refused": "no token"}
```

or a session:

```json
{
  "session": "roku-3f9a0c",
  "account": "family",
  "valid_for": 300,
  "match": [
    {"header": "authorization", "contains": "Token=\"0123456789abcdef0123456789abcdef\""},
    {"query": "api_key", "equals": "0123456789abcdef0123456789abcdef"}
  ]
}
```

| Key | Meaning |
| --- | --- |
| `session` | A name for the client's session that stays the same each time the same credential is checked. Letters, digits, `-` and `_`, at most 64. Not a secret: never the credential itself. |
| `account` | The app account the credential belongs to, for the gateway's status page and log. One line, at most 256 characters. |
| `valid_for` | How many seconds the gateway may recognise the session without asking again: a whole number, 1 to 300. |
| `match` | What a later request must carry to belong to the session: a list of 1 to 8 matchers. A request belongs when it satisfies any one of them. |

A matcher is one of:

- `{"header": "<name>", "contains": "<text>"}`: that header's value, joined
  as above, contains the text. The name is 1 to 64 ASCII token characters
  (letters, digits and `` ! # $ % & ' * + . ^ _ ` | ~ - ``), matched without
  regard to case.
- `{"query": "<name>", "equals": "<text>"}`: some value of that query
  parameter equals the text. The name is 1 to 64 letters, digits, `.`, `_`,
  `~` or `-`, matched exactly, case included: give `ApiKey` and `api_key` as
  two matchers if the app takes both. The request's parameter names and
  values are decoded as an HTML form decodes them (`+` is a space, then
  percent-escapes) before they are compared, so `%41piKey=…` is `ApiKey`.

The text is 16 to 1024 printable characters, matched exactly: matchers are
literals, never patterns.

**Every matcher is the same credential.** The request kelso checked must
satisfy at least one matcher, and every other matcher's text must contain
that one's text or be contained in it: `Token="abc…"` in a header and
`abc…` in the query are one token in two places, and a second, unrelated
literal is refused.

**A service must return only matchers that the checked client's credential
alone satisfies**: the token, not the client's name, its user agent or a
header every client sends. Whatever the matchers allow through, the gateway
passes as signed in. A session is never identified by the client's address:
an address is shared by a household and by strangers on a phone network, and
it changes. `client` is there for the service's own log and limits.

kelso checks a session before passing it on: exactly those four keys, each in
the shape above, and matchers that are one credential the checked request
carries. A refusal holds `refused` alone.

The gateway still asks the app nothing on the requests a session lets
through; the app checks its own credential on every call, so one revoked a
minute ago is refused there.

## A sign-in service

A run unit in the bundle that answers the requests above over HTTP, named by
`[sign_in] service` and listening on a port of `type = "sign_in"`
([`[run.<unit>.ports.<name>]`](manifest.md#runlt-unitgtportsltnamegt)).

- kelso sends each request as `POST /sign-in`, with the request as a JSON
  body and `Content-Type: application/json`.
- kelso speaks HTTP/1.0 with `Connection: close`: answer with a
  `Content-Length`, or close the connection after the body.
- Every request carries `Authorization: Bearer <secret>`. kelso generates the
  secret for the app, keeps it as the app's `sign_in_secret`, and gives it to
  the service's unit as `KLSO_SIGN_IN_SECRET`. The service must answer
  any request without exactly that header with `401` and nothing else: it
  can start a session for any account. kelso refuses to send a secret with
  anything but visible ASCII in it, and refuses an answer that holds it.
- kelso sends nothing to the port unless the service's unit, and kproxy for
  an app behind it, are running. It knows this from docker, asked at most
  every 5 seconds.
- Only `200` is an answer, with the result as a JSON object of at most
  1 MiB of body. Any other status is a failure; a JSON body of
  `{"error": "plain English"}` says why, and that line reaches the gateway's
  log. A larger body is refused as larger, whatever it holds.
- No redirects: kelso does not follow one.
- The port is private to kelso: nothing but kelso reaches it, not the LAN, a
  gateway, or another app. [Security](security.md#sign-in-services) says how.
- `start` and `end` have 15 seconds, as a command does. `describe` and `check`
  have 2 seconds. The time covers the whole exchange: connecting, sending,
  and reading every header and body byte, an error's body included. kelso
  refuses a `describe` or `check` that takes longer, that cannot reach the
  service, or whose result does not fit this page, and logs why. A failed
  `check` leaves the request needing a sign-in, and a failed `describe` leaves
  every path needing one.
- A command form app is not asked `describe` or `check`: kelso answers either
  with an error.

`demo-apps/net.klso.demo-login-service.klso.md` is a service to copy.

## Not built yet

- **`headers` in a `session` level result** is an error: the gateway keeps
  no headers per visitor.
- **`accounts`, `add_account` and `remove_account`** are names kept for
  listing, making and removing app accounts. They have no shape yet, and a
  gateway never creates an account.
