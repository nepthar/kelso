# Roadmap

1.1 is done when two things are true:

- Someone who could set up Home Assistant can set up a kelso host: paste one
  command, finish in a browser, and start an app.
- A person with an agent can write an app on their workstation and deploy it to
  that host, and end up with it running, published and backed up, without the
  agent guessing at any step.

Setting up a domain and a Cloudflare account stays the person's job: the docs
say what to create and which permissions a token needs, and an agent can walk
them through it.

## Up Next

Highest-priority items for 1.1, in priority order.

- **A gateway that is safe to publish through.** From kelso-gw's "Before you
  put it on the internet" list: auth gateway on by default for a new route,
  the "still to verify" items checked on a live host, both containers
  read-only and without root or capabilities, and a doc for a DNS token
  limited to one zone. The note in kelso-gw's README stays until the rest of
  that list is done (see Future ideas), and says that 1.1 signs domain
  accounts in from the internet with a password alone.
- **Cloudflare Tunnel in front of kelso-gw.** A tested, documented path for
  reaching the gateway through a tunnel instead of forwarded ports.
  - *Visitor address.* The gateway takes a visitor's address from the proxy in
    front of it only when told to: a setting names the header (such as
    `X-Forwarded-For` or `CF-Connecting-IP`) and which peers to believe it
    from, so other front proxies work the same way.
  - *Internet access per route (design open).* kelso-gw gains a per-route
    switch for whether the route is reachable from the internet, and manages
    the tunnel's hostnames itself with the Cloudflare token it already holds.
    If this lands, the separate `cloudflare_tunnel` gateway provider goes
    away. To settle first: the wider token this needs, and whether
    `cloudflared` runs inside kelso-gw or stays its own app.
- **First run, on real hardware.** `install.sh` and `kelso system init --web` are
  built and run on a fresh Ubuntu 26.04 virtual machine. Still to do: run the
  pasted command on Ubuntu Server and on Raspberry Pi OS over ssh, with a sudo
  that asks for a password. The script installs the `latest` tag, which does
  not exist yet: cutting a release moves it.
- **Demo apps to copy.** Three bundles an agent or a person starts from: a
  FastAPI app, a Ruby on Rails app, and a static site, each on a pinned
  runtime image with an `app` volume and a start script that installs
  dependencies into `temp` (no image to build or host). `write-app` points at
  them, and a live canary test proves each one runs. Along with it, go through
  every demo app: split them into *demos to copy* and *demos that show or
  test a feature* (the `demo-login-*` set is the second kind), and drop the
  ones that earn nothing.
- **Jellyfin's TV and phone apps behind the auth gateway.** Today they only
  work with Jellyfin's auth gateway turned off. `open_paths` lets an app find
  the server and sign in, but every call after that (`/Users/<id>/Views`,
  `/Items`, `/Videos/<id>/stream`, `/socket`) sits at the root with no prefix
  to open, so the gateway stops it. Two parts:
  - *Throttle the logins an app keeps open.* A `[sign_in]` key naming which
    open paths are logins (`/Users/AuthenticateByName`), counted per address
    like wrong passcodes. The gateway sees requests, not answers, so it counts
    attempts; being one high is fine.
  - *Accept the app's own token.* A request with no gateway sign-in but the
    app's token passes when the app vouches for it, and the answer is kept
    for a few minutes. Design open: kelso-gw asks the app itself on a path
    the manifest names, or the bundle offers a sign-in port that speaks
    kelso's sign-in protocol (`start`, `end`, and a new `check`) and does
    whatever it must inside the app.
  To find out first, from Jellyfin's source and from a real Roku, iOS and
  Android TV app: which headers and query parameters carry the token
  (`Authorization: MediaBrowser`, `X-Emby-Token`, `api_key` on streams), which
  paths are fetched with none (item images), what the websocket sends, the
  cheapest call that proves a token, and which path casings clients use.

## Rest of 1.1

Smaller 1.1 work, ordered roughly from higher to lower priority.

- **`kelso cron run <app> <job> --wait` and `kelso cron runs <app>`.** Run a
  scheduled job now and read past runs and their output, without waiting for
  the schedule.
- **Routes guide.** kelso-gw first, including the Cloudflare token and its
  permissions and the tunnel path; then Nginx Proxy Manager, Pangolin,
  `route_address`, and assigning and checking routes. One sentence on
  Tailscale: installed on the host, it already reaches apps by address and
  port, with nothing for kelso to do.
- **Count out-of-memory kills.** kelsod listens to `docker events` for `oom`
  and records `oom_kills/<app>`, shown beside the app's memory; `kelso doctor`
  names an app that keeps being killed and says to raise its `mem_limit`.
  Only the event stream counts them: the kernel's per-container count and
  docker's `OOMKilled` are both reset when the container restarts.
- **Notices in kelso-gw.** The gateway already counts requests per route. Its
  admin page shows a notice when a route with no gateway sign-in is getting
  a lot of traffic, so an app published by accident is noticed.
- **App icons from kelsod, and kelso-ui in `restrict`.** Move the icon lookup
  out of kelso-ui into kelsod, as an endpoint kelso-ui and kelso-gw both use.
  kelsod asks the app on its own host port, never a published domain, and
  keeps what it finds as `var/run/<app>/icon.<ext>`, using the file's age to
  decide when to look again; re-loading the app drops it with the rest of the
  run folder. Then kelso-ui needs only `pythonhosted.org` for its packages and
  its manifest can say `network_mode = "restrict"`, which ran healthy on a
  test host. To check first: the macOS setup, where kelso-ui reaches kelsod
  over TCP, and which kelsod socket kelso-gw may use.
- **A default or something the operator set, merged in one place.** An app's
  config is its manifest with what the operator stored laid over it. Today
  loading copies every non-secret default into the store, so a default changed
  in the manifest never arrives, a copied default looks the same as a value
  the operator typed, and nothing can be unset back to the manifest's. About
  eight readers each do their own fallback and can disagree. Stop copying
  non-secret defaults (generated secrets still have to be made once and
  stored), resolve every setting in one function that also says where each
  value came from, show that in `kelso config` and the web UI, and add a way
  to unset. The stored key names need not match manifest paths. To decide:
  whether `subdomain` follows the manifest or stays frozen under published
  routes, and what to do with stores that already hold copied defaults.

## Future ideas

Parked post-1.1 ideas kept here as brief reminders, not committed specs.

- **Gateway sign-in, hardened.** The rest of kelso-gw's "Before you put it on
  the internet" list: a second factor for domain accounts, limits on guessing
  that cannot be turned against a real visitor, passcodes that expire, and a
  way to learn that Traefik needs a newer image.
- **Kelso auth, the rest.** `headers` in a session-level result,
  and bundle commands that create and remove app accounts.
- **Published bundles.** A bundle as one file an author publishes and anyone
  can verify. Parts, roughly in order:
  - *Materialize.* `kelso dev bundle <path> <out>` writes a bundle as a whole
    folder, with anything it shares with other bundles copied in. Until then,
    shared files are copied into each bundle and a test keeps them in step.
  - *Archive.* A `.klso.tar.gz` (or similar) of a materialized bundle.
  - *Verify by domain.* The owner of `example.com` publishes
    `com.example.app1` with a list of its versions (file names, sizes, sha256s
    and tags) on that domain, such as
    `https://app1.example.com/.well-known/kelso/versions.txt`, so a host can
    check what it fetched against what the domain's owner published.
  - *Load from a URL.* `kelso start https://…`, with a review of the access
    card before loading, and a record of where a loaded bundle came from.
    Built once and it grew complicated; the idea included a kelso app that
    hosts and manages the bundles you share.
- **Upstream hint.** An optional `upstream` in `[app]` so an agent can diff
  upstream releases and merge updates into a customized bundle.
- **`postgres` connection.** A manifest declares a `postgres` connection that
  kelso fills with a managed Postgres unit inside the app and generated
  credentials, keeping app and database backups whole.
- **Private-network gateway provider.** Tailscale or similar, alongside the
  others.
- **Host setup from the workstation.** `kelso host setup <host>` with a
  workstation-side host list, and a cloud-init `user-data` file.
- **An internal domain with a certificate kelso-gw makes itself.** A step
  before buying a domain. Browsers warn on every app, and some phone apps
  refuse such a certificate outright, so it is offered with that said.
- **Idempotent retries and questions as data.** Repeated `start`, `load`,
  `update` and `deploy` converge (`unchanged` on a matching bundle hash,
  deduplicated jobs, `kelso activity wait <id>`), and a refusal for missing
  config carries the question as JSON.
- **Digest-pinned backups.** Record resolved image digests in every backup,
  keep those images through `cleanup`, and restore to them.
- **Host Commands and Cron.** Have kelsod run arbitrary commands on the host,
  schedulable by cron.
- **Version rules for updates.** Optional `upgrade_from` constraints and
  manifest-level migrations so unsupported version jumps are refused before
  touching data and downgrades always go through `kelso restore`.
- **Off-host volumes (incl for backup).** Support S3, Backblaze B2 or things
  like that as "host" volumes, and allow for that as a destination for backups.
- **Restricted network `tcp` connections.** Expose kproxy's TCP relay as a
  `tcp` connection kind in manifests for apps running in `restrict` mode.
- **Shared database services.** Offer an optional shared database server across
  apps once per-app database backup and restore is supported.
- **One UI for several hosts.** Manage multiple kelso hosts from one `kelso-ui`
  over kelsod's API with TLS and operator-approved access tokens.
- **Scoped credentials.** Issue API tokens restricted to specific verbs (such
  as deploy and logs without restore, purge, or secrets).
- **App socket, the rest.** Let an app read and write its own config or tokens
  and emit events to kelso's activity journal over `kelso.app`.
- **Hide app ports from the LAN.** Give operators a way to keep an app's host
  ports off `route_address` so the app is reachable only through a reverse
  proxy or gateway (needed for apps that trust `Remote-User` without a shared
  secret, like Paperless-ngx, or apps with login turned off, like Sonarr
  `External`). Mechanism left open for now.
- **Names on the LAN without a domain.** mDNS (`<subdomain>.local`) was built
  and removed: a name with a port still on the end, over plain HTTP, earned
  too little. Someday, maybe, with a proxy on port 80.
- **Sleeping apps.** Keep apps stopped by default and start them on demand from
  a cron job or incoming request.
- **Rootless Docker and Podman.** Support rootless container runtimes once
  volume inspection and cleanup no longer depend on rootful access in
  `rootfs.py`.

## Small fixes & docs

Small items we run into and want to keep track of.

- **kelsod's shutdown cleanup never runs.** uvicorn re-raises SIGTERM after
  shutting down, with the default handler restored, so `systemctl stop kelsod`
  kills it before the `finally` in `serve`: run_group `always` keeps running and the
  admin socket is left behind. A SIGTERM handler that exits normally fixes it,
  but then every kelsod restart, upgrades included, stops run_group `always` (kelso-ui).
- **`kelso config <app> --edit` breaks on a long form.** In a terminal, an app
  with more to configure than the terminal has rows runs off the bottom.
- **Full loaded-manifest viewer on the app page.** Let operators open the
  complete loaded manifest in `kelso-ui` rather than only the short summary.
- **"What kelso does to your containers" reference.** Document everything kelso
  adds beyond the manifest: `/etc/localtime`, log rotation (10 MB x 3),
  `restart: on-failure` and `kelso up` at boot, per-app private network, `kelso.*`
  labels, `KLSO_*` variables, and the `port_base` host port range.
- **Release hygiene.** Add a changelog or release notes per tag, and a GitHub
  description and topics that match the README.
- **Provide stable (host) x (app) identifier** Something like ${klso.app_uuid}
  which depends on both the host's master key and the app identifier.
- **Support User UUIDs in sign_in protocol** For services that identifiy users
  by a uuid (sensible choice!) allow for that in the protocol rather than just
  a free string field.
