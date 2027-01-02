# Roadmap

## What it takes to ship 0.6

A household can run an app someone made for them, share it deliberately
and get their data back after a bad update. Use the same small app for
the handoff, second deployment and restore so a saved entry ties the
checks together. [Comments](../demo-apps/net.klso.demo-comments.klso/manifest.toml)
shows the kind of app we mean.

Check each box against the release candidate. Record the revision, host
or client, result and any manual workaround alongside the check. An open
box means the end-to-end result still needs confirmation.

### Set up a host

- [ ] **First install.** A new operator follows the [install guide](install.md)
  on a clean machine, pastes one command, finishes in the browser and
  starts an app. Try Ubuntu Server and Raspberry Pi OS over SSH with
  password-prompting sudo.
- [x] **Trusted HTTPS.** A new operator follows the [gateway guide](../apps/net.klso.kelso-gw.klso/README.md)
  to add a domain, use a Cloudflare DNS token limited to its zone and
  obtain a certificate. A second LAN device opens the intended app over
  HTTPS without a warning. The operator supplies the domain and account.

  Passed 2027-01-01 on a disposable Ubuntu host with the relay on a public
  VPS, on #209 before it merged as `17ead06`. Add domain obtained a Let's Encrypt
  certificate for a new wildcard name in 12 seconds and set its CAA
  record. A second LAN machine and a browser opened an app on the sign-in
  domain with no warning. The first tries set up the wrong name, which
  #209 fixed.
- [x] **Unattended restart.** Reboot a populated host. Check the gateway,
  operator UI, services, restricted apps and their proxies. Open the UI
  and an app by hostname without republishing routes by hand. An app
  deliberately stopped stays stopped. Repeat after restarting Docker
  while the host stays up.

  Passed 2027-01-02 on that host, on #209 before it merged. After a reboot the
  gateway, operator UI, a restricted app with its proxy and their routes
  answered in about a minute, and a stopped app stayed stopped. A Docker
  restart first left everything down until kelsod was restarted by hand.
  With #209's kelsod unit, installed by `kelso system service`, a Docker
  restart and a stop then start each recovered in about 40 seconds. Not
  rerun on that unit: the reboot, and a stopped app across a Docker
  restart.

### Hand an app to the operator

- [x] **Develop from public instructions.** Give a fresh agent the
  [workstation guide](../kelso/agent_help/workstation.md) and access to
  public help only. It builds an app with `kelso start --dev`, edits it
  and shows that a saved entry survives a restart without host access.

  Passed 2027-01-01 on a Mac workstation at `e00e06c`. A fresh agent with
  only `kelso agent-help` built a notes app from Comments, edited it and
  kept an entry across two restarts in about 90 seconds. It noted that
  `kelso restart` returns before the app answers and that `kelso doctor`
  reports kelsod as a problem on a Mac.
- [x] **Publish in about five minutes.** With the host and domain ready,
  time the operator's hands-on work using the [deployment guide](../kelso/agent_help/write-app.md).
  Review access, supply settings, deploy and return a working LAN-only
  HTTPS link. Save an entry on the host and identify its first backup.

  Passed 2027-01-01, workstation `e00e06c` to that host. From `kelso deploy` to
  a verified LAN-only HTTPS link took 43 seconds, with `route.main` set by
  hand as the guide says. An entry was saved and the first backup taken.
- [x] **Deploy again.** Change the version and one permission. The
  operator can see the access change before the app stops. Decline once
  and verify the old app still works. Deploy again, accept, then check the
  saved entry, the link, the effective access and the update backup ID.

  Passed 2027-01-01 on that host, in a terminal. The access change was shown
  before the stop, declining left the old version running with its entry,
  and accepting updated it with an update backup. Without a terminal the
  same deploy added an outbound host with no question.
- [x] **Recover a known point in time.** Let a scheduled backup run and
  record its ID, time, version and included volumes. Verify the app came
  back. Add another entry, then stop the app, restore that scheduled
  backup and start it. Through the same HTTPS link, verify the earlier
  entry is present and the later one is absent. Check the restored
  settings and identify the pre-restore backup.

  Passed 2027-01-01 on that host. A scheduled backup took all four apps and
  they came back. After a later entry, stop, restore and start, the HTTPS
  link showed the earlier entry and not the later one, with settings kept
  and a pre-restore backup listed. The schedule was moved by hand to run
  it sooner.

### Share the app and release

- [x] **Household use.** A household member signs in at
  `home.<sign-in domain>`, finds their apps and uses one. Check a second
  account without the grant, then sign out and verify access ends.

  Passed 2027-01-02 on that host in a browser, on #209 before it merged. A
  member with a Local grant found the app at `home.<domain>`, opened it
  and saved an entry. A second account saw no such app and got 403 at its
  link. After sign-out the link asked for sign-in again.
- [x] **Internet access.** Exercise each [documented way in](../apps/net.klso.kelso-gw.klso/README.md#the-lan-and-the-internet)
  from outside the LAN. For direct connections, Bouncer and Cloudflare
  Tunnel, check a signed-in visit, a private hostname and turning access
  back off. Document the observed limits, including where TLS ends,
  visitor addresses, relay CAA requirements, optional TOTP for internet sign-in and
  [direct access to app ports on the LAN](security.md#your-network-can-reach-your-apps-directly).

  Passed 2027-01-02 for Bouncer and Cloudflare Tunnel on a disposable
  Ubuntu host at `ec245a7`, with the relay on a public VPS, two outside
  machines and a phone off Wi-Fi. Direct connections were not run: the
  test network forwards no ports. On both paths a visitor signed in with
  a password and a code and used Jellyfin, the gateway recorded the
  visitor's own address, and turning Internet off cut every name off
  within seconds while the LAN kept working. Making a visitor's grant
  Local only, through the relay, ended their app session. Not run:
  removing a route's last Internet grant.

  Through the relay, HTTPS ends on the host, and a hostname with no
  Internet grant fails the TLS handshake. Through a wildcard tunnel,
  HTTPS ends at Cloudflare, every name reaches the gateway, and a private
  or unknown one gets `404`, as does every name with Internet off.
  Cloudflare passed plain HTTP through. Universal SSL, which the tunnel
  needs, replaced the domain's CAA answer with Cloudflare's own. Setup
  took two tries: turning the relay off left hand-made wildcard records
  in place, and the first tunnel hostname was made for the bare domain.
  App ports answered on the LAN with no sign-in and did not answer from
  outside. The [gateway guide](../apps/net.klso.kelso-gw.klso/README.md#what-each-way-in-showed-on-a-live-host)
  has the limits.
- [ ] **Release instructions agree.** Compare the [README](../README.md),
  installer, public guides, shipped agent help and release notes. Check
  the version and commands against the candidate, including which build
  supplies the relay.

Once all ten checks pass, follow the [release checklist](releases.md)
to cut 0.6 and verify the published install.

## LAN access

The gateway has one LAN. Add trusted IPv4 or IPv6 ranges, such as a
Tailnet subnet, with `extra_lan_subnets` in `kelso config kelso-gw --edit`.
Those visitors share the same Local grants as everyone else on the LAN.
There are no per-subnet grants. Check a direct visit from an added subnet
with Internet off and confirm an outside visitor still cannot get in.
The [request rules](sign-in.md#the-lan-and-the-internet) explain how
the gateway treats forwarded traffic.

## Follow-ups outside the release checklist

- **App examples.** Keep [demos](../demo-apps/README.md) focused on one
  feature each. Add restricted starting points for FastAPI, Rails and
  static sites where they save authors work. Make downloads explicit.
- **Jellyfin clients.** Infuse and Swiftfin on iOS have worked. Swiftfin
  fetches item images without a token, so `/items/*/images` is open.
  Check playback after reopening Roku and Android TV clients, static API
  keys and a client outside the LAN. Show where to end an app-owned
  session from the gateway's Status page.
- **Routes guide.** Walk from LAN HTTPS through sign-in and passing a
  username to an app. Cover route assignment, `route_address` and publishing
  through a Cloudflare Tunnel.
- **Operations.** Show missed backups, unusual traffic on routes without
  sign-in and repeated out-of-memory kills. Count refused DNS questions
  separately from connections. Let operators run an individual cron job
  and read its past output.
- **Publishing.** Report backup and route outcomes separately from
  container health. Show who can reach each app from home and outside.
- **Project listing.** Keep the GitHub description and topics in sync
  with the README.

1.0 comes after a security review of Kelso and kelso-gw.

## Future ideas

Parked post-0.6 reminders, not committed specs.

- **Standalone Bouncer agent.** Bring back a tunnel client for homes without
  Kelso if someone needs one.

- **Gateway sign-in, hardened.** The rest of kelso-gw's "Before you put it on
  the internet" list: limits on guessing from many addresses
  and a way to learn that the frontend's Go image or modules need updating.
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

- **`kelso config <app> --edit` breaks on a long form.** A form with more rows
  than the terminal runs off the bottom.
- **Fix edit mode.**
- **"What kelso does to your containers" reference.** Document everything kelso
  adds beyond the manifest: `/etc/localtime`, log rotation (10 MB x 3),
  `restart: on-failure` and `kelso up` at boot, per-app private network,
  `kelso.*` labels, `KLSO_*` variables, and the `port_base` host port range.
- **Provide stable (host) x (app) identifier.** Something like
  `${klso.app_uuid}`, derived from the host's master key and the app id.
- **Support User UUIDs in sign_in protocol.** For services that identify users
  by a uuid, rather than only a free string field.
