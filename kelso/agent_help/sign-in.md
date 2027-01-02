# Fit an app to a gateway's sign-in

For a shared web page, declare a route. The operator can put a gateway
sign-in in front of it. The app needs no `[sign_in.<route>]` section. If it
has its own login, visitors can still use it.

## When the app needs a name

1. For an app you write, prefer a trusted header such as `Remote-User`.
   For an existing app, look for reverse proxy authentication in its docs.
   If it needs its own browser session instead, see the session command
   below. If neither fits, let the app handle its own login.
2. Start a folder with `kelso start --dev <path> --wait`. For a `.klso.md`
   file use `kelso start <path> --wait`.
3. Enable header authentication in the app. Require a shared secret too.
   The app's own port is reachable on the LAN. Have the app verify the
   secret before accepting any name. For example, a new app reading
   `PROXY_SECRET` could use the following additions to its manifest.

   ```toml
   [adv_config]
   proxy_secret = { secret = true, default = "auto", desc = "Proves the name came from the gateway" }

   [run.main.env]
   PROXY_SECRET = "${proxy_secret}"

   [sign_in.main]
   kind        = "header"
   user_header = "Remote-User"
   headers     = { X-Proxy-Secret = "${proxy_secret}" }
   ```

4. Reload the edited bundle. `kelso sign-in test <app> <account>` previews
   the headers with secrets hidden. Use `--route <name>` for several routes.
   This sends no request to the app.
5. On a host with kelso-gw, assign the route. For an app that uses domain
   usernames directly, follow the example below. For an app with its own
   accounts, link each person to the intended app account in **Apps**.

## Open to read, signed in to post

Use the header example above. Show the page to everyone. Require a verified
name on every request that writes a post, and take the author from that name.
The app needs no login page or gateway links.

Ask the operator for two grants on the hostname in **Apps → Give access**.

| Who | Network | Choice |
| --- | --- | --- |
| Anyone | Local network | Browser and app clients |
| All domain accounts | Local network | Sign in as themselves |

Anyone includes guests. The second grant sends the local username, such as
`john`, for every active account, including people added later. Use this only
when the domain usernames belong to the right people in the app.

Test the direct link in a signed-out browser. Reading should work and posting
should fail. Sign in at Home and revisit the same link. Confirm the app shows
your username and saves a post under it. Use the gateway address for both
checks. The app's own port bypasses the gateway.

## Seeing a name in the local preview

A workstation preview has no gateway, so no header arrives, and Kelso has
no mode that signs you in. `kelso sign-in test` shows the headers and
hides the secret. Do not read the secret to send them yourself.

Give the app a dev-only setting in `[adv_config]` instead, such as
`dev_user = { default = "" }`, and fall back to that name only when no
verified gateway header arrived. Run `kelso config <app> dev_user=alice`
and restart. Deploy copies no settings, so it stays empty on the host;
keep it out of `[config]` so operators don't see it as a normal setting,
and mention it in the handoff note so they leave it unset.

## When a phone or TV signs in to the app

The app vouches for the client. Keep its path lists and token check in
the same route's section. Jellyfin uses both directions. Immich describes
client paths alone. See `kelso agent-help manifest` for the exact keys.

For Jellyfin, compare two ways of opening the same server.

- In a browser, use the gateway grant mapped to a Jellyfin account. The
  bundle's `sign-in` command uses Quick Connect and supplies browser storage.
- On a TV, open the server URL and sign in to Jellyfin. The gateway allows
  discovery and login on the paths named in the bundle. For later requests
  carrying a token it asks Jellyfin's `/Users/Me` whether to admit them.

Check artwork, playback and reopening the client after quitting. Record which
clients you actually tried. Signing out of the gateway in the browser leaves
the TV signed in. Manage that device in Jellyfin.

## Things that trip you

- An app may read the header on one page only and show a signed-out page
  everywhere else (Mealie reads it on `/login`). Set `entry_path` to that page;
  `${return_path}` carries the path the visitor asked for, if the page takes one.
- With kind `header` the app's own sign-out button does nothing: the next
  request carries the header again. A visitor signs out on the gateway's
  sign-in host.
- With kind `session` it ends the app session, and the visitor sees the
  app's own login. Opening the app from Home signs them in again.
- A phone or TV app, or a server fetching `/.well-known/`, cannot follow a
  browser to the gateway's sign-in page. List the prefixes those clients use
  in `[sign_in.<route>] open_paths`, such as `["/api/"]`, and only those: lower-case
  letters, digits, `-`, `.`, `_`, `~` and `/`, since a gateway matches paths
  in lower case (Jellyfin's `/Users/Public` is `"/users/public"`). An app whose
  API has no prefix of its own (Jellyfin's sits at the root) cannot have one:
  leave it out rather than open the whole app, and give the route a `check`
  if the app has a path that answers 2xx for a real token and `401` or `403`
  otherwise. An app with no sign-in kind
  can still have them: `[sign_in.<route>]` without a `kind`, as
  `apps/net.klso.immich.klso.md` does. Those requests arrive with no
  cookies and no account headers, so the app must check a token of its own.
  For CalDAV or CardDAV, `/.well-known/` is not enough: it redirects to the
  DAV root, which must be open too.
- List the paths where such a client signs in to the app itself, with a
  password or a code, in `[sign_in.<route>] login_paths` instead, as
  `apps/net.klso.jellyfin.klso.md` does. They are open too, and the gateway
  counts each request to them against the visitor's address and the app. A gateway
  refuses with `400` a path the app might read as another, such as
  `/api/../x` or `/api/logi%6E`, whoever asks. List a login under an
  `open_paths` prefix too, as `apps/net.klso.immich.klso.md` does: without
  that it gets no such limit.
- Never say who may reach a path: the gateway's operator decides what the
  internet reaches, and the bundle stays the same on every host.
- The gateway never creates accounts. A grant mapped to an account the app
  does not have gets whatever the app does with an unknown name.
- A secret only the app can issue is `default = ""`, so the app starts without
  it and the operator sets it later.

`apps/net.klso.mealie.klso.md` is the worked example.

## The session command

For an app whose web client keeps its sign-in in cookies or browser storage
(Jellyfin). Write a command, shipped in the bundle as an `app` volume file,
that reads one JSON request on stdin and prints one JSON result
(`kelso agent-help manifest`, `[sign_in.<route>]`, has the shape):

- `start`: sign in to the app over its own API as `app_account`, as a new app
  session named by `app_session_id`, replacing any app session already under
  that id. Print the cookies or `local_storage` keys the app's web client
  would have written, and `"session": true`. If the app won't take the account,
  print `{"refused": "<why>"}`.
- `end`: end the app session with that `app_session_id`, and print `{}`.

Then `[sign_in.<route>] kind = "session"` and `[sign_in.<route>.commands] session = "<its [commands] name>"` (plus optional `accounts = "<command>"` to list one username per line on stdout).
Find the storage keys by signing in normally in a browser and reading its
storage. The command runs in the app's container, so use what the image has.
Never store an account's password; use an admin API key the operator sets as
a secret. Prove it with the gateway in a browser: `kelso sign-in test` does
not run the command. `demo-apps/net.klso.demo-login-storage.klso.md` and
`apps/net.klso.jellyfin.klso.md` are the worked examples.
