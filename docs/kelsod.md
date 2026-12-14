# Calling kelsod

kelsod is the daemon on a kelso host. This page says how a program calls it:
over a socket on the host, or over HTTPS with an access token. What a call
means is in the page for its realm, such as [the sign-in protocol](sign-in.md).

## Realms

Every call belongs to one realm:

| Realm | Reaches |
| --- | --- |
| `admin` | Every realm. |
| `app` | What an app may ask of kelso. No calls yet. |
| `sign_in` | `sign_in.start`, `sign_in.end` and `sign_in.apps`: the sign-in protocol, for a gateway app. |

A call's name is `<realm>.<request>`, such as `sign_in.apps`. What proves the
realm is the socket the call arrives on, or the access token sent with it over
HTTPS.

## `caller`

Every call says who is asking: `app:<app id>`, `kelso:<host>` or
`cli:<host>`, such as `app:net.klso.kelso-gw`. On a socket kelsod does not
check it: anything that can open the socket can claim any caller. Over HTTPS
it must be the caller the token was made for, and may be left out.

## The socket

The sign-in socket is `var/conn/kelso/sign_in/sign_in.sock` under the kelso
root. An app is given it by a `kelso.sign_in` connection. Calls arriving on it
are in the `sign_in` realm.

A call is one JSON object on one line, and so is its answer:

```json
{"id": 7, "do": "sign_in.apps", "caller": "app:net.klso.kelso-gw", "args": {}}
{"id": 7, "result": {"apps": ["net.klso.mealie"]}}
```

A failure answers `{"id": 7, "error": "plain English"}` instead.

- `id` is a whole number the caller picks. The answer carries it back.
- `args` is an object; left out, it is `{}`.
- A connection can carry many calls. Answers come as calls finish, which
  may not be the order they were sent in, so match them by `id`.
- A line with no `id` is not run and gets no answer.
- A line that is not a JSON object is answered with `"id": null` and an error;
  the connection stays open.

## HTTPS

With `https_port` set under `[kelsod]` in `config.toml`, kelsod also answers
over HTTPS, on loopback unless `https_host` says otherwise: reaching it from
another machine means setting `https_host`. It is for a caller that cannot open
a socket, such as a gateway on Docker Desktop. Every call needs an access
token, sent as `Authorization: Bearer <token>`.

The call's name is the path. A POST's body holds `args`, and may hold `caller`
and `id`:

```
POST /sign_in.start
{"caller": "app:net.klso.kelso-gw", "args": {"app": "net.klso.mealie", "account": "family", "accepts": ["headers"]}}
```

A GET is answered only for a call that changes nothing, `sign_in.apps` today,
and its query parameters are the `args`: `GET /sign_in.apps`.

The answer is `{"result": ...}` or `{"error": "plain English"}`, with `id` if
the call sent one, and one of these statuses:

| Status | When |
| --- | --- |
| 200 | A result. |
| 400 | The body is not one JSON object, the call is malformed or unknown, or the call failed. |
| 401 | No token, or one kelso does not know. |
| 403 | The token's realm does not reach the call's, or `caller` is not the token's. |
| 405 | A method other than GET or POST, or a GET for a call that changes things. |
| 413 | The body is over 1 MiB. |

## Access tokens

Made on the kelso host:

```bash
kelso access new sign_in app:net.klso.kelso-gw   # prints the token, this once
kelso access list                                # id, realm, caller, when made
kelso access revoke <id>
```

A token reaches one realm and is for one caller. It looks like
`<id>.<secret>.<fingerprint>`. kelso keeps only the id, realm, caller and a
SHA-256 hash of the secret, in `conf/access.logtab`, so a lost token cannot be
shown again: make a new one. A revoked token is refused from its next call;
kelsod need not restart.

## kelsod's certificate

kelsod serves HTTPS with a certificate it made itself, in `conf/kelsod/`. It
is made by the first `kelso access new`, or when kelsod starts with
`https_port` set. No certificate authority signs it. Instead, the last part of
every token is the SHA-256 fingerprint of the certificate, and a caller checks
that the server it reached shows that certificate before sending the token.
Delete `conf/kelsod/` and kelsod makes a new certificate, and every token
made before stops matching it.

## Limits

- A call is at most 1 MiB, on a socket line or in a body. A longer socket
  line is answered with an error and the connection closes.
- One socket connection may have 64 calls in flight. Past that, kelsod reads
  no more from it until one finishes.

## Not moved yet

Only the `sign_in` realm is served this way. The admin socket
(`var/conn/kelso/admin/admin.sock`, and `port` under `[kelsod]`) and the app
socket (`var/conn/kelso/app/app.sock`) still speak kelsod's older HTTP API,
with no tokens: whatever can open them is trusted. An `admin` or `app` token
can be made, but no admin or app call is reachable over HTTPS yet.
