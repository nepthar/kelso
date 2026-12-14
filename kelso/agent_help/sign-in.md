# Fit an app to a gateway's sign-in

A gateway app (kelso-gw) can put a passcode in front of any app with no change
to its bundle; the visitor then reaches the app's own login. This page is for
making the passcode sign the visitor in as an account in the app. The bundle
says how in `[sign_in.<route>]`, for one route; `kelso agent-help manifest` has every key.

1. Run the app as a dev app: `kelso start --dev <path> --wait`.
2. Find the level. If the app can trust a header from a reverse proxy
   (`Remote-User`, `X-Forwarded-User` and the like; its docs say "reverse
   proxy authentication" or "header authentication"), it is `header`. If not,
   but a script can sign in to it over its own API, it is `session`: see
   below.
3. If nothing fits, stop. Leaving `[sign_in.<route>]` out is a valid result: the app
   keeps its own login and can still sit behind a gateway passcode.
4. Turn the app's header sign-in on in `[run.<unit>.env]`, and make the app
   require a secret with it: declare `proxy_secret = { secret = true, default =
   "auto" }`, pass it to the app in `env`, and send it from `[sign_in.<route>] headers`.
   The app's host port stays reachable on the network, so without the secret
   (or a check on the sender's address) anyone there can claim any account.
5. Write `[sign_in.<route>]`: `level`, `user_header`, `headers`.
6. Check it: `kelso sign-in test <app> <account>` prints the headers a gateway
   would send, secrets hidden (`--route <name>` with several signed-in routes). Then prove the app believes them, on its own
   host port, with the secret's value read by the operator, not by you.
7. Load the gateway, assign the app's route to a `kelso_gw` gateway provider, and
   ask the operator to add a passcode on the gateway's admin page and type it
   in a browser. Only a browser proves the app's pages sign in.

## Things that trip you

- An app may read the header on one page only and show a signed-out page
  everywhere else (Mealie reads it on `/login`). Set `entry_path` to that page;
  `${return_path}` carries the path the visitor asked for, if the page takes one.
- At the header level the app's own sign-out button does nothing: the next
  request carries the header again. A visitor signs out on the gateway's
  sign-in host.
- At the session level it ends the app session, and the visitor sees the
  app's own login. Opening the app from the gateway's sign-in host, or
  `https://<app host>/.kelso/open`, signs them in again.
- A phone or TV app, or a server fetching `/.well-known/`, cannot follow a
  browser to the gateway's sign-in page. List the prefixes those clients use
  in `[sign_in.<route>] open_paths`, such as `["/api/"]`, and only those: lower-case
  letters, digits, `-`, `.`, `_`, `~` and `/`, since a gateway matches paths
  in lower case (Jellyfin's `/Users/Public` is `"/users/public"`). An app whose
  API has no prefix of its own (Jellyfin's sits at the root) cannot have one:
  leave it out rather than open the whole app, and give the route a `check`
  if the app has a path that answers 2xx for a real token and `401` or `403`
  otherwise. An app with no sign-in level
  can still have them: `[sign_in.<route>]` with `open_paths` alone, as
  `apps/net.klso.immich.klso.md` does. Those requests arrive with no
  cookies and no account headers, so the app must check a token of its own.
  For CalDAV or CardDAV, `/.well-known/` is not enough: it redirects to the
  DAV root, which must be open too.
- List the paths where such a client signs in to the app itself, with a
  password or a code, in `[sign_in.<route>] login_paths` instead, as
  `apps/net.klso.jellyfin.klso.md` does. They are open too, and the gateway
  counts each request to them against the visitor's address and the app. A gateway
  refuses with `400` a path the app might read as another, such as
  `/api/../x` or `/api/logi%6E`, whoever asks. A login under
  an `open_paths` prefix gets no such limit; say so in the bundle's notes, as
  Immich's do.
- Never say who may reach a path: the gateway's operator decides what the
  internet reaches, and the bundle stays the same on every host.
- The gateway never creates accounts. A passcode mapped to an account the app
  does not have gets whatever the app does with an unknown name.
- A secret only the app can issue is `default = ""`, so the app starts without
  it and the operator sets it later.

`apps/net.klso.mealie.klso.md` is the worked example.

## The session level

For an app whose web client keeps its sign-in in cookies or browser storage
(Jellyfin). Write a command, shipped in the bundle as an `app` volume file,
that reads one JSON request on stdin and prints one JSON result
(`kelso agent-help manifest`, `[sign_in.<route>]`, has the shape):

- `start`: sign in to the app over its own API as `account`, as a new app
  session named by `session_id`, replacing any app session already under
  that id. Print the cookies or `local_storage` keys the app's web client
  would have written, and `"session": true`.
- `end`: end the app session with that `session_id`, and print `{}`.

Then `[sign_in.<route>] level = "session"`, `command = "<its [commands] name>"`.
Find the storage keys by signing in normally in a browser and reading its
storage. The command runs in the app's container, so use what the image has.
Never store an account's password; use an admin API key the operator sets as
a secret. Prove it with the gateway in a browser: `kelso sign-in test` does
not run the command. `demo-apps/net.klso.demo-login-storage.klso.md` and
`apps/net.klso.jellyfin.klso.md` are the worked examples.
