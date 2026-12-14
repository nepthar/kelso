# Calling kelsod

kelsod serves one HTTP API. Each endpoint belongs to a realm, and a call
reaches an endpoint only if the realm it holds grants that endpoint's realm.

| Realm | Its endpoints | Who holds it |
| --- | --- | --- |
| `admin` | Everything: apps, jobs, config, shells, and the two realms below | The `kelso` CLI, kelso-ui (`kelso.admin` connection) |
| `app` | `GET /metrics` and `GET /apps/<app>/icon` | An app with a `kelso.app` connection |
| `sign_in` | `POST /sign-in` ([the sign-in protocol](sign-in.md)) | A gateway app (`kelso.sign_in` connection) |

A realm grants itself, and `admin` grants every realm. A call outside its
realm is refused with a 403 naming both, such as `/apps is in the admin realm,
which this sign_in access does not reach`. Every error is `{"error": "..."}`.

## Where a call comes in

| Listener | Realm |
| --- | --- |
| `var/conn/kelso/admin/admin.sock` (or `kelsod --socket`) | `admin` |
| The sign-in socket | `sign_in` |
| The app socket | `app` |
| `[kelsod] port`, on `host` | `admin`, with no authentication |
| `[kelsod] sign_in_port`, on `host` | `sign_in`, with no authentication |
| `[kelsod] https_port`, on `https_host` | Whatever the call's token grants |

A socket proves its realm by being opened: the file's permissions and which
connection mounts it decide who can. A TCP port proves it by being reached, so
keep `host` on loopback.

## HTTPS and access tokens

For a caller that cannot open a socket, such as kelso on another host, set
`https_port` under `[kelsod]` in `config.toml` and restart kelsod. Every call
there needs a token:

```bash
kelso access new sign_in kelso:harbor   # prints the token, this once
kelso access list                       # id, realm, caller, issued
kelso access revoke <id>
```

Send it as `Authorization: Bearer <token>`. A call without one, or with a
wrong or revoked one, gets a 401 naming `kelso access new`. kelso keeps a hash
of each token in `conf/access.logtab`, never the token.

A token is `<id>.<secret>.<fingerprint>`. The fingerprint is the SHA-256 of
kelsod's certificate (`conf/kelsod/cert.pem`), which kelsod makes for itself
the first time it needs one. It is self-signed, so a caller checks the
certificate it is served against the fingerprint instead of trusting a
certificate authority.

## Saying who calls

A call may send `Kelso-Caller: app:<app id>`, `kelso:<host>` or `cli:<host>`.
On a socket it is optional and taken at its word. Over HTTPS the caller is the
one the token was issued to, and a header that names another is a 403. A
header in another form is a 400.
