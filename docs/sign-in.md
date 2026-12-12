# The sign-in protocol

How a gateway asks for a visitor to be signed in to an app. A sign-in is one
JSON request and one JSON result. Nothing in either depends on kelso, a socket
or a host, so anything that can carry a JSON object each way can carry one.

This page is the reference for the two sides:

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

- **`{}`** is a yes with nothing to apply. The gateway lets the visitor
  through as they are.
- **`{"refused": "plain English"}`** is a no. The app will not have this
  visitor, and asking again will not change that. The gateway tells the
  visitor they are unauthorized, not that something broke.
- **`{"error": "plain English"}`** is a failure: an HTTP error status on the
  socket, or a non-zero exit from a command with the reason as the last line
  of its stderr. That line reaches the gateway's log, so keep secrets out of
  it.

A result that needs a part the request's `accepts` does not list is an error,
never a smaller result. Dropping `local_storage` would give a visitor who
looks signed out with nothing saying why.

### `session_id`

The gateway makes it up, sends the same one every time it repeats a request,
and makes a new one after an `end`.

- It is letters, digits, `-` and `_`, at most 64, so it can go into a header
  or a URL as it is.
- A second `start` with an id already seen gives that app session again or
  replaces it. It never leaves two.
- It is not a secret and never the visitor's cookie. An app may show it to its
  admin.

Whatever starts an app session must be able to find it again by this id.
Jellyfin's command uses it as the device id.

## Ending a sign-in

```json
{"do": "end", "app": "net.klso.jellyfin", "session_id": "k3Jx0pQ9vTz1"}
```

The result is `{}`. An `end` for an id with no app session also answers `{}`.

## Asking which apps there are

```json
{"do": "apps"}
```

is answered with the app ids a `start` could name:

```json
{"apps": ["net.klso.mealie"]}
```

An empty list is a good answer. The request needs no app and no account, so it
is also how a gateway finds out that a host can be reached at all.

A `do` the answering side does not know is an `error` that names it. That is
how a gateway finds out what the other side can do.

## Asking another host

A request may say where the app is:

```json
{"do": "apps", "host": "harbor.example.com", "user": "kelso"}
```

kelsod sends a request with a `host` on to that host over ssh, without `host`
and `user`, and gives back the answer. `user` is optional. Both are checked
before use: a host name's or a user name's characters only, no spaces, no
leading `-`. The request travels on stdin, so nothing a gateway sends becomes
part of a command.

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
| `level = "session"` | What the bundle's command prints, checked against this page. An error if the app is not running, or the request has no `session_id`. |

A bundle's command has 15 seconds to print its result. kelso checks that
result before passing it on: no unknown keys, each part an object of strings,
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

A route carries its app's `open_paths` from [`[sign_in]`](manifest.md#sign_in)
when kelso puts it, with the app's sign-in level or none: an app behind
passcodes alone can have open paths too. A request under one of them reaches
the app without a sign-in. The gateway reads the path as it arrived, before the app decodes it,
and treats it as open only when the app cannot read it differently: no `//`,
`\`, `;`, `.` or `..` segment, no percent-encoded `.`, `/`, `\`, `%`, `;` or
control character, and nothing that does not decode to UTF-8 (which rules
out overlong forms such as `%c0%ae`). Anything else asks for a sign-in as
usual. The query string is not read.

A visitor without a gateway sign-in reaches the app on an open path with no
cookies and no account headers. A cookie the app issued could outlive the
gateway sign-in that let the browser get it, so it is not passed. The app
must authenticate those requests itself, such as by a token in
`Authorization`. Opening a path that holds the app's own login endpoint puts
that login on the internet without the gateway's throttling of wrong
guesses. A signed-in browser keeps its sign-in and cookies there as anywhere
else, so an app's web client that calls its own API keeps working.

## Not built yet

- **`headers` in a `session` level result** is an error. The gateway keeps no
  headers per visitor.
- **`accounts`, `add_account` and `remove_account`** are names kept for
  listing, making and removing app accounts. They have no shape yet, and a
  gateway never creates an account.
