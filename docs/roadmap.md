# Roadmap

0.6 is done when:

- Someone who could set up Home Assistant can set up a kelso host: paste one
  command, finish in a browser, and start an app.
- A person with an agent can write an app on their workstation and deploy it to
  that host, running, published and backed up, without the agent guessing at
  any step.

The first useful milestone is a five-minute operator handoff. Give an agent
on a fresh workstation one hint that the home network runs Kelso. It should
find the [workstation instructions](../kelso/agent_help/workstation.md),
install the tool, use the help it ships and get a person editing a working
app with `kelso start --dev`. They can save something and see it after a
restart without needing access to the host.

With a domain and gateway already set up, the operator should be able to
review and deploy the folder in about five minutes of hands-on work. Anyone
on the LAN can use the HTTPS link without a warning. Internet stays off.
Name the first backup, make a second deployment that keeps the entry and
practice restoring the app to the earlier point in time.

Setting up a domain and a Cloudflare account stays the person's job: the docs
say what to create and which permissions a token needs, and
an agent can walk them through it.

1.0 comes after a security review of kelso and kelso-gw.

## Up Next

0.6 priorities, in order.

- **A gateway that is safe to publish through.** Done: auth gateway on by
  default for a new route, both containers read-only without root or
  capabilities, a doc for a DNS token limited to one zone, and tests for the
  admin page, header stripping, the sign-in flow and a visitor's address.
  Still to do: run the hardened gateway on a live host as kelso loads it, and
  get a certificate with a token limited to one zone. The note in kelso-gw's README stays until the rest of
  that list is done (see Future ideas), and says 0.6 signs domain accounts in
  from the internet with a password alone.
  See the [hostname grants and groups PR plan](../apps/net.klso.kelso-gw.klso/README.md#plan-for-hostname-grants-and-groups)
  for the proposed changes to registration defaults, sign-in and access per hostname.
- **Cloudflare Tunnel in front of kelso-gw.** A tested, documented path to the
  gateway through a tunnel instead of forwarded ports.
  - *Visitor address.* A setting names the header carrying a visitor's
    address (such as `X-Forwarded-For` or `CF-Connecting-IP`) and which peers
    to believe it from; other front proxies work the same way.
  - *Internet access per route (design open).* A per-route switch in kelso-gw
    for internet reachability, with kelso-gw managing the tunnel's hostnames
    using its Cloudflare token. If it lands, the `cloudflare_tunnel` gateway
    provider goes away. To settle first: the wider token this needs, and
    whether `cloudflared` runs inside kelso-gw or stays its own app.
- **First run, on real hardware.** `install.sh` and `kelso system init --web`
  run on a fresh Ubuntu 26.04 VM. Still to do: the pasted command on Ubuntu
  Server and on Raspberry Pi OS over ssh, with a sudo that asks for a password.
- **Demo apps to copy.** Start with one working form that saves data, like
  [Comments](../demo-apps/net.klso.demo-comments.klso/manifest.toml).
  Default examples that need no external services to `restrict`. Keep
  dependency downloads explicit in examples that need them. Follow with
  FastAPI, Rails and static examples where they save the author work.
  Separate starting points from demos that exercise a feature.
- **The second deployment.** Deploy and update now check for missing settings
  in the incoming bundle before stopping a running app. Next, show what
  access would change and let the operator review it before the stop.
  Report the backup and route outcome separately from container health.
- **Jellyfin's TV and phone apps behind the auth gateway.** `open_paths` and
  `login_paths` let an app find the server and sign in, and
  `[sign_in.main.check]` lets its later calls through when Jellyfin vouches
  for the token they carry. Treat browser sign-in across apps, playback on
  a TV and playback after reopening the client as release checks. Infuse and
  Swiftfin on iOS work. Swiftfin fetches item images with no token, so
  `/items/*/images` is open. Still to try are Roku and Android TV apps,
  a static API key (which `/Users/Me` may refuse where
  `/System/Info` would not), and a client outside the LAN.
- **Show where to end a client session.** The gateway's Status page lists
  a client let through by a route's `check`, from memory, for an hour.
  Direct the operator to the app that owns the token. Whether the gateway
  should be able to ask the app to end one is still open.

## Rest of 0.6

Smaller 0.6 work, roughly by priority.

- **`kelso cron run <app> <job> --wait` and `kelso cron runs <app>`.** Run a
  scheduled job now; read past runs and their output.
- **Routes guide.** Start with a LAN-only app on a real domain with a
  trusted certificate. Show how to add gateway sign-in, then pass a user
  name to the app. Cover the Cloudflare token, its permissions and the
  tunnel path separately. Then cover Nginx Proxy Manager, Pangolin,
  `route_address`, and assigning and checking routes. One sentence on
  Tailscale: installed on the host, it already reaches apps by address and
  port.
- **Count out-of-memory kills.** kelsod listens to `docker events` for `oom`
  and records `oom_kills/<app>`, shown beside the app's memory; `kelso doctor`
  names an app that keeps being killed and says to raise its `mem_limit`.
  Only the event stream works: the kernel's per-container count and docker's
  `OOMKilled` reset when the container restarts.
- **Notices in kelso-gw.** The admin page flags a route with no gateway sign-in
  getting a lot of traffic, so an app published by accident is noticed. The
  gateway already counts requests per route.

## Direction after the first handoff

Timing is open.

- **A home page at `home.<domain>`.** The app list is there, with
  icons and a direct link to each app's main route. Show the operator who can get in from home and from the internet.
- **Simpler sign-in.** Keep one section per route. Explain who vouches for
  whom and let a shared page grow into an app that reads `Remote-User`.
  Keep client-specific work in the bundle.
- **Restricted networking.** Show what is allowed after operator changes.
  Count DNS questions refused by kproxy separately from connections.
- **Operations.** Keep an intentional stop across reboots. Simplify startup
  order by removing early and late app groups. Surface missed backups and
  changes that need attention, with operator notifications to follow.

## Future ideas

Parked post-0.6 reminders, not committed specs.

- **Standalone Bouncer agent.** Bring back a tunnel client for homes without
  Kelso if someone needs one.

- **Gateway sign-in, hardened.** The rest of kelso-gw's "Before you put it on
  the internet" list: a second factor for domain accounts, limits on guessing
  from many addresses, and a way
  to learn that the frontend's Go image or modules need updating.
- **`[sign_in.<route>] refuse_paths`.** Paths a gateway always refuses, whoever
  asks, such as an app's admin API that should never leave the host.
- **Kelso auth, the rest.** `headers` in a `session` result, and bundle
  commands that create and remove app accounts.
- **Published bundles.** A bundle as one file an author publishes and anyone
  can verify. Roughly in order:
  - *Materialize.* `kelso dev bundle <path> <out>` writes a bundle as a whole
    folder, with shared files copied in. Until then, shared files are copied
    into each bundle and a test keeps them in step.
  - *Archive.* A `.klso.tar.gz` (or similar) of a materialized bundle.
  - *Verify by domain.* The owner of `example.com` publishes
    `com.example.app1`'s versions (file names, sizes, sha256s and tags) on that
    domain, such as `https://app1.example.com/.well-known/kelso/versions.txt`,
    for a host to check what it fetched.
  - *Load from a URL.* `kelso start https://…`, with an access card review
    before loading and a record of where a bundle came from. Built once and it
    grew complicated; the idea included a kelso app that hosts and manages
    your shared bundles.
- **Upstream hint.** An optional `upstream` in `[app]` so an agent can diff
  upstream releases and merge them into a customized bundle.
- **`postgres` connection.** A manifest declares a `postgres` connection that
  kelso fills with a managed Postgres unit inside the app and generated
  credentials, keeping app and database backups whole.
- **Private-network gateway provider.** Tailscale or similar.
- **Host setup from the workstation.** `kelso host setup <host>` with a
  workstation-side host list, and a cloud-init `user-data` file.
- **An internal domain with a certificate kelso-gw makes itself.** A step
  before buying a domain. Browsers warn on every app and some phone apps refuse
  the certificate; offered with that said.
- **Idempotent retries and questions as data.** Repeated `start`, `load`,
  `update` and `deploy` converge (`unchanged` on a matching bundle hash,
  deduplicated jobs, `kelso activity wait <id>`), and a refusal for missing
  config carries the question as JSON.
- **Digest-pinned backups.** Record resolved image digests in every backup,
  keep those images through `cleanup`, and restore to them.
- **Host Commands and Cron.** kelsod runs arbitrary host commands, schedulable
  by cron.
- **Version rules for updates.** Optional `upgrade_from` constraints and
  manifest-level migrations, so unsupported version jumps are refused before
  touching data and downgrades go through `kelso restore`.
- **Off-host volumes (incl for backup).** S3, Backblaze B2 and the like as
  "host" volumes and as a backup destination.
- **Restricted network `tcp` connections.** Expose kproxy's TCP relay as a
  `tcp` connection kind for apps in `restrict` mode.
- **Shared database services.** An optional database server shared across apps,
  once per-app database backup and restore is supported.
- **One UI for several hosts.** Manage several kelso hosts from one `kelso-ui`
  over kelsod's API with TLS and operator-approved access tokens.
- **Scoped credentials.** API tokens restricted to specific verbs (such as
  deploy and logs without restore, purge, or secrets).
- **App socket, the rest.** An app reads and writes its own config or tokens
  and emits events to kelso's activity journal over `kelso.app`.
- **Hide app ports from the LAN.** Keep an app's host ports off
  `route_address` so it is reachable only through a reverse proxy or gateway
  (for apps that trust `Remote-User` without a shared secret, like
  Paperless-ngx, or with login off, like Sonarr `External`). Mechanism open.
- **Names on the LAN without a domain.** mDNS (`<subdomain>.local`) was built
  and removed: a name with a port on the end, over plain HTTP, earned too
  little. Maybe someday, with a proxy on port 80.
- **Sleeping apps.** Apps stopped by default, started on demand by a cron job
  or incoming request.
- **Rootless Docker and Podman.** Once volume inspection and cleanup in
  `rootfs.py` no longer need rootful access.

## Small fixes & docs

- **kelsod's shutdown cleanup never runs.** uvicorn re-raises SIGTERM after
  shutting down, with the default handler restored, so `systemctl stop kelsod`
  kills it before the `finally` in `serve`: run_group `always` keeps running
  and the admin socket is left behind. A SIGTERM handler that exits normally
  fixes it, but then every kelsod restart, upgrades included, stops run_group
  `always` (kelso-ui).
- **`kelso config <app> --edit` breaks on a long form.** A form with more rows
  than the terminal runs off the bottom.
- **Fix edit mode.**
- **Full loaded-manifest viewer on the app page.** Open the complete loaded
  manifest in `kelso-ui`, not only the summary.
- **"What kelso does to your containers" reference.** Document everything kelso
  adds beyond the manifest: `/etc/localtime`, log rotation (10 MB x 3),
  `restart: on-failure` and `kelso up` at boot, per-app private network,
  `kelso.*` labels, `KLSO_*` variables, and the `port_base` host port range.
- **Release hygiene.** A changelog or release notes per tag, and a GitHub
  description and topics that match the README.
- **Provide stable (host) x (app) identifier.** Something like
  `${klso.app_uuid}`, derived from the host's master key and the app id.
- **Support User UUIDs in sign_in protocol.** For services that identify users
  by a uuid, rather than only a free string field.
