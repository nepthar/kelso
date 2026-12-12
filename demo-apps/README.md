# Demo apps

Small apps that each show off one kelso feature. Most are a single `.klso.md`
file holding the manifest, scripts and notes. `demo-comments` and
`weatherboard` are `.klso` folders, the usual form of an app you develop and
`kelso deploy`.

## Installing them

```bash
kelso repo add github://nepthar/kelso/demo-apps --name demos
kelso start hello-world
```

`kelso repo list` shows every app the repo carries. A demo is an ordinary app:
`kelso logs <app>`, `kelso cmd <app>` and the web UI work on it.
`kelso unload <app>` removes one; `kelso repo remove demos` removes the repo.

## What they show

| App | Feature |
| --- | --- |
| [hello-world](net.klso.hello-world.klso.md) | The smallest possible app: one container, no config |
| [demo-markdown](net.klso.demo-markdown.klso.md) | Distributing an app as a single markdown file |
| [demo-config](net.klso.demo-config.klso.md) | `[config]` values and secrets, set with `kelso config` or `--set` |
| [demo-volumes](net.klso.demo-volumes.klso.md) | Volume kinds, and binding a host directory with `--bind` |
| [demo-routes](net.klso.demo-routes.klso.md) | Primary, secondary and admin routes, and gateway providers |
| [demo-network](net.klso.demo-network.klso.md) | A `restrict` app: `web` and `http` connections, and what it is refused |
| [weatherboard](net.klso.weatherboard.klso) | A whole small app to copy: one Python file on a stock image, `restrict` networking, settings, a `data` and a `temp` volume |
| [demo-cron](net.klso.demo-cron.klso.md) | `[commands]` and `[cron]`: run by hand, on a schedule, or detached |
| [demo-backup](net.klso.demo-backup.klso.md) | A volume that changes constantly, to back up and restore |
| [demo-comments](net.klso.demo-comments.klso) | A web page of comments in sqlite: post some, back up, restore |
| [demo-compose](net.klso.demo-compose.klso.md) | `[run.<unit>.compose]` for compose options kelso doesn't model |
| [demo-danger](net.klso.demo-danger.klso.md) | Compose keys kelso warns about before loading |
| [demo-login-password](net.klso.demo-login-password.klso.md) | Sign-in with one password and no username |
| [demo-login-session](net.klso.demo-login-session.klso.md) | Sign-in posted as JSON, then a session cookie, as AdGuard Home does |
| [demo-login-token](net.klso.demo-login-token.klso.md) | A token cookie, or `[sign_in]` by header on the login page, as Mealie does |
| [demo-login-header](net.klso.demo-login-header.klso.md) | `[sign_in]` by a header on every request, with accounts made on sight, and an API path left open |
| [demo-login-storage](net.klso.demo-login-storage.klso.md) | A token kept in `localStorage` and no cookie, as Jellyfin does; `[sign_in]` by a command at the session level |
| [demo-login-service](net.klso.demo-login-service.klso.md) | The same, signed in by a sign-in service that also recognises the app's own tokens |

## Sign-in demos

The `demo-login-*` apps try a gateway against each way an app signs people
in. They keep everything in memory: a restart signs everyone out and forgets
accounts made on sight. Every password is `<name>-pa55word`. Signed in, each
shows "Welcome, `<name>`" and a Sign out button.

| App | Accounts |
| --- | --- |
| demo-login-password | `alice` |
| demo-login-session | `alice` |
| demo-login-token | `alice`, `bob`, `family` |
| demo-login-header | `alice`, `bob`, `family`, and any name the header brings; no passwords |
| demo-login-storage | `alice`, `bob`, `family` |
| demo-login-service | `alice`, `bob`, `family` |

- **password**: a form posts the password alone; the answer sets a `session` cookie.
- **session**: the page's script posts a name and password as JSON; the answer sets a `session` cookie.
- **token**: a form posts to `/api/token`, which answers with a token and sets it as a cookie; or `/login` signs in an existing account named by `X-Forwarded-User` with the proxy secret.
- **header**: no sign-in of its own; every request with `Remote-User` and the proxy secret is that account. `/api/whoami` is in `open_paths`, so it answers signed out too.
- **storage**: the page's script keeps the token in `localStorage` and sends it in `Authorization`; there is no cookie. Its `sign-in` command logs in as the account and gives the gateway the token to write into the browser's `localStorage`.
- **service**: as storage, but a sign-in service in its own unit answers the gateway, and `/api/poster` also takes the token as `?api_key=`. The service tells a gateway which paths are open and whether a request's own token is real.
