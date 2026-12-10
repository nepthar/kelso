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
- **First run.** One path for everyone, in two halves.
  - *Install.* One pasted command installs docker, `uv` and kelso, runs
    `kelso init`, and starts kelso-ui. It is a short script kept in this repo
    at a release tag, and the install guide lists the same steps to run by
    hand for anyone who won't pipe a script to a shell. It ends by printing
    the address to open.
  - *Finish in a browser.* kelso-ui's first page sets the admin password and
    shows the recovery phrase to write down, then lands on the host page with
    apps to start. Nothing has to be typed at a prompt.
  - *The command line stays whole.* `kelso init`, `kelso config` and `kelso
    secret recovery-phrase` do everything the page does, so an advanced user
    never has to open it. The script only calls them.
  - *Reboot or log in again only when needed* (design open). kelsod under
    systemd's per-user manager cannot reach docker when that manager started
    before the user joined the `docker` group. To try: running kelsod as a
    system service for that user, which reads the user's groups when it
    starts. If nothing avoids it, the script says so and asks for the reboot
    itself.
- **`kelso check <path>`.** For bundle development: validate a bundle without
  loading it, catching manifest errors and common source mistakes (a missing
  or non-executable start script, an unserved route port, binding to
  `127.0.0.1`) and reporting all problems at once, each with its fix. No JSON
  Schema. The name is not settled; `kelso dev check <path>` is the other
  candidate.
- **Demo apps to copy.** Three bundles an agent or a person starts from: a
  FastAPI app, a Ruby on Rails app, and a static site, each on a pinned
  runtime image with an `app` volume and a start script that installs
  dependencies into `temp` (no image to build or host). `write-app` points at
  them, and a live canary test proves each one runs. Along with it, go through
  every demo app: split them into *demos to copy* and *demos that show or
  test a feature* (the `demo-login-*` set is the second kind), and drop the
  ones that earn nothing.
- **Resource limits.** First-class `mem_limit` and `cpus` on a run unit, with
  no defaults. `kelso doctor` reports when the host cannot enforce a memory
  limit (the memory cgroup is off by default on Raspberry Pi OS) and names the
  fix. `write-app` tells an author to set them.

## Rest of 1.1

Smaller 1.1 work, ordered roughly from higher to lower priority.

- **`deploy` version check.** Compare the workstation's and the kelso host's
  kelso versions before copying anything, and refuse with exit 2 when they
  disagree in a way the bundle depends on.
- **`kelso cron run <app> <job> --wait` and `kelso cron runs <app>`.** Run a
  scheduled job now and read past runs and their output, without waiting for
  the schedule.
- **`kelso doctor --json`.** The `{subject, problem, fix}` records as JSON,
  matching `status <app>` and `config`. Mutation commands stay prose.
- **Routes guide.** kelso-gw first, including the Cloudflare token and its
  permissions and the tunnel path; then Nginx Proxy Manager, Pangolin,
  `route_address`, and assigning and checking routes. One sentence on
  Tailscale: installed on the host, it already reaches apps by address and
  port, with nothing for kelso to do.
- **Notices in kelso-gw.** The gateway already counts requests per route. Its
  admin page shows a notice when a route with no gateway sign-in is getting
  a lot of traffic, so an app published by accident is noticed.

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
  kills it before the `finally` in `serve`: start group 0 keeps running and the
  admin socket is left behind. A SIGTERM handler that exits normally fixes it,
  but then every kelsod restart, upgrades included, stops group 0 (kelso-ui).
- **`kelso config <app> --edit` breaks on a long form.** In a terminal, an app
  with more to configure than the terminal has rows runs off the bottom.
- **Rename `--accept-danger` to `--human-approved`.** The flag an agent must
  not pass on its own should say who decided.
- **Full loaded-manifest viewer on the app page.** Let operators open the
  complete loaded manifest in `kelso-ui` rather than only the short summary.
- **"What kelso does to your containers" reference.** Document everything kelso
  adds beyond the manifest: `/etc/localtime`, log rotation (10 MB x 3),
  `restart: on-failure` and boot resume, per-app private network, `kelso.*`
  labels, `KLSO_*` variables, and the `port_base` host port range.
- **Release hygiene.** Add a changelog or release notes per tag, and a GitHub
  description and topics that match the README.
- **Provide stable (host) x (app) identifier** Something like ${klso.app_uuid}
  which depends on both the host's master key and the app identifier.
- **Support User UUIDs in sign_in protocol** For services that identifiy users
  by a uuid (sensible choice!) allow for that in the protocol rather than just
  a free string field.
