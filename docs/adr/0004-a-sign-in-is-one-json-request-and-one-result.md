---
status: accepted
---

# A sign-in is one JSON request and one result, whatever carries it

A gateway signs a visitor in to an app by asking whoever runs the app. That
used to mean kelsod on the gateway's own host, over a socket, answering with
headers. Apps on other hosts, and apps that need an app session, both break
that. So the question and the answer are now one JSON object each, defined
without reference to kelso, a socket or a host. Anything that can carry a
JSON object each way can carry a sign-in: kelsod's sign-in socket, or a
command that reads the request on stdin and prints the result on stdout.

The request to start a sign-in:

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

`account` may be left out. That asks for a visitor who is no one in the app:
what the glossary calls pass through.

The result holds only the parts this app needs:

```json
{
  "headers": {"Remote-User": "family", "X-Proxy-Secret": "..."},
  "cookies": {"name": "value"},
  "local_storage": {"jellyfin_credentials": "..."},
  "entry_path": "/web/",
  "session": true
}
```

- `headers` go on every request the gateway passes to the app.
- `cookies` and `local_storage` are given to the browser once, when it is
  linked to the app's host. The gateway sets every cookie for that host only,
  `Secure`, on path `/`; a result cannot ask for anything else.
- `entry_path` is where the browser goes first. `${return_path}` in it is the
  path the visitor asked for.
- `session` says the result started an app session for this visitor alone.
  The gateway never reuses such a result for another visitor, and sends
  `{"do": "end", "app": ..., "session_id": ...}` when the visitor signs out.
  A result without it is the same for every visitor mapped to the account,
  and the gateway may keep it.

- `expires_in` is how many seconds the result is good for, at least. After
  that the gateway sends the same `start` again and gives the browser the new
  result before passing it on. Left out, the result is good until ended. It
  is a length of time, not a time of day, so two hosts need not agree on the
  clock.

`session_id` is the gateway's name for one visitor's sign-in to one app. The
gateway makes it up, sends the same one every time it repeats a request, and
makes a new one after an `end`. A second `start` with an id already seen
gives that app session again or replaces it; it never leaves two. An `end`
for an id with no app session answers `{}`. The id is letters, digits, `-`
and `_`, at most 64, so it can go into a header or a URL as it is. It is not
a secret and never the visitor's cookie: an app may show it to its admin.

`accepts` lists the parts the gateway can apply. A result that needs a part
not listed is an error, not a smaller result: dropping `local_storage` gives
a visitor who looks signed out and no message saying why.

An empty result, `{}`, is a yes with nothing to apply: the gateway lets the
visitor through as they are.

`{"refused": "plain English"}` is a no. The app will not have this visitor,
and asking again will not change that. It is a result, not a failure, so the
gateway tells the visitor they are unauthorized rather than that something
broke.

A failure is `{"error": "plain English"}`, as an HTTP error status on a
socket or a non-zero exit from a command.

Three kinds of app fall out of these:

| App | No `account` | With `account` |
| --- | --- | --- |
| Open to anyone, no accounts (a blog) | `{}` | refused |
| Signed-out and signed-in views | `{}` | the account's result |
| Accounts only | refused | the account's result |
| Allows no one | refused | refused |

## What `do` can be

| `do` | Asks | State |
| --- | --- | --- |
| `start` | Sign this visitor in | Defined above |
| `end` | End the app session with this `session_id` | Defined above |
| `apps` | Which apps can I ask you about | Defined below |
| `accounts` | Which app accounts are there | Name kept, no shape yet |
| `add_account` | Make an app account | Name kept, no shape yet |
| `remove_account` | Remove an app account | Name kept, no shape yet |

A `do` the answering side does not know is an `error` that names it. That is
how a gateway finds out what the other side can do, and why the last three
can be given a shape later without a new version of anything.

`{"do": "apps"}` is answered with `{"apps": ["net.klso.mealie"]}`: the app
ids a `start` could name. An empty list is a good answer. It needs no app and
no account, so it is also how a gateway finds out that a host can be reached
at all.

## Asking another host

A request may also say where the app is:

```json
{"do": "apps", "host": "harbor.local", "user": "kelso"}
```

Whoever gets a request with a `host` sends it on to that host, without
`host` and `user`, and gives back the answer. With no `host` it answers for
itself. `user` is optional. Both are checked before use and never trusted:
no spaces, no leading `-`, a host name's or a user name's letters only.

This is how a gateway reaches an app on another host. It asks kelsod on its
own host, as it always has, and kelsod runs `ssh user@host kelso sign-in
answer` with the request on stdin. The gateway knows the address and nothing
about how it is reached. When it cannot be, the `error` says why in words an
operator can act on.

## Considered Options

- **A version number in place of `accepts`.** Rejected: a number says which
  document a gateway read, not what it can do, and every new part would force
  a new version on gateways that have no use for it.
- **A sign-in level in the result, with a handoff page from the bundle.**
  What the glossary describes. Rejected: the page that writes browser storage
  is the same for every app, so the gateway owns it and the result only names
  the keys.
- **The app and account as command arguments**, as in `kelso sign-in <app>
  <account>`. Rejected for the command that a gateway runs: over ssh the
  arguments are joined into one shell string, so an account name with a quote
  or a space has to be escaped correctly at both ends.
- **The gateway opening the ssh connection itself.** Rejected: it is the app
  most open to the internet and sits on its own docker network, so it would
  need a way out of that network and a key to other hosts. kelsod has both
  already.
- **Sending an app's headers to the gateway with its route.** Needs no
  question at sign-in time, but cannot start an app session.
- **OpenID Connect or proxy header sign-in alone.** These are what an app
  should offer when it can. This API is for the apps that offer neither, and
  `headers` covers the ones that offer the second.

## Consequences

The **handoff** sign-in level and the **handoff page** go away: a bundle says
which browser storage keys an app session needs, and the gateway writes them.

Two hosts can run the same app id, so a gateway tells apps apart by address
and app id together, not by app id alone.

kelsod on a gateway's host can now reach other hosts, at an address the
gateway hands it. What it will run there is fixed and the request travels on
stdin, so nothing the gateway sends becomes part of a command.

Creating, listing and removing app accounts have names here and nothing
else. A gateway still never creates an account.

The app session is named by the gateway, not by whoever starts it, and `end`
carries nothing but that name. A repeated `start` then cannot leave behind an
app session nobody can end, which a name handed back in the result could:
the result of the first try is the thing that got lost. The cost is that
whatever starts an app session must be able to find it again by the id.
Jellyfin can, with the id as its device id. An app that cannot needs
something on its side to remember which token goes with which id.

A cookie that needs an attribute the gateway does not set (a path, a
lifetime) cannot be given this way.

## What is built

kelso answers `apps`, `start` and `end`, for itself and for another host over
ssh. A `header` level app answers from its manifest. A `session` level app
answers with what its bundle command prints, checked against this document;
`demo-login-storage` and Jellyfin use it. kelso-gw sends `start` with
`session_id` each time it links a browser to a session-level app, sets the
result's cookies and writes its `local_storage` from a page of its own, and
sends `end` within a minute of the browser's sign-in ending. After
`expires_in` it sends `start` again the next time the browser opens a page,
which is when a browser can be given a new result; requests a page already
loaded makes go on as they are. An `expires_in` under a minute counts as a
minute, or a browser could be sent round without end. One part of a result is not applied yet:
`headers` from a session-level app is an error. The gateway keeps no headers
per visitor, and Traefik must be told a header's name before any result
arrives, so the manifest would have to name them.
