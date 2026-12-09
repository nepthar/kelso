# Roadmap

1.1 is done when a person with a fresh kelso host and an agent can say "make me
a recipe site" and end up with a running, published, backed-up app — on their
LAN by default or on the internet — without the agent guessing at any step.

## Up Next

Highest-priority items for 1.1, in rough priority order.

- **Local LAN publishing by default.** Loaded apps get `.local` names over
  mDNS, and the kelso-gw app serves a real domain over HTTPS with one wildcard
  certificate. Left: local LAN HTTPS/publishing without a domain.
- **`kelso check <bundle>` and manifest JSON Schema.** Publish a JSON Schema
  for `manifest.toml` and add `kelso check <bundle>` to validate a bundle
  without loading — catching both schema errors and common source mistakes (a
  missing or non-executable start script, an unserved route port, binding to
  `127.0.0.1`) and reporting all problems at once.
- **Resource limits.** Add first-class `mem_limit` and `cpus` options (with
  sensible defaults) so one runaway or agent-written app cannot starve the
  kelso host.
- **`kelso new <app> --template <name>` (`fastapi` and `static`).** Scaffold a
  new bundle from `fastapi` or `static` using a pinned runtime image, an `app`
  volume, and a start script (installing lockfile dependencies into `temp` on
  start, with no image to build or host). Done when both templates scaffold a
  working bundle verified by live canary tests.
- **`deploy` version check.** Run `kelso version --json` on both the
  workstation and kelso host before copying anything, and refuse with exit 2
  when they disagree in a way the bundle depends on.

## Rest of 1.1

Remaining 1.1 work, ordered roughly from higher to lower priority.
- **Selective `--json` and `kelso problems --json`.** Add `--json` to the
  remaining query commands (`ps`, `doctor`/`problems`, `activity`, and a new
  `kelso version`, matching `status <app>` and `config`; mutation commands stay
  prose). Add `kelso problems --json` as one `{subject, problem, fix}` feed for
  `doctor` findings, unhealthy apps, disk pressure, failed backups or updates,
  and a stopped `kelsod`.
- **Upstream provenance and URL bundles.** Support an optional `upstream` hint
  in `[app]` so an agent can diff upstream releases and merge updates into a
  customized bundle, record source and commit when loading from a repo or URL,
  and support `kelso start https://…/app.klso.md` with a review of its
  access card before loading.
- **`postgres` connection.** Let a manifest declare a `postgres` connection
  that kelso fills by adding a managed Postgres unit inside the app with
  generated credentials exposed as `${conn.<name>.url}`, keeping app and
  database backups whole.
- **One-step publishing and gateway providers.** Add `kelso publish <app>` to
  assign the main route to the default provider and start it, one-token
  `kelso route setup cloudflare`, Cloudflare Access on routes, and a
  private-network gateway provider (such as Tailscale) alongside Nginx Proxy
  Manager and Pangolin.
- **Cron testing.** Add `kelso cron run <app> <job> --wait` and `kelso cron
  runs <app>` so an agent or operator can run a scheduled job immediately and
  check past runs and output without waiting for the schedule.
- **Host setup and onboarding.** Ship one install script that finishes without
  a logout or reboot, `kelso host setup <host>` backed by a client-side
  workstation host list (`kelso host`), a cloud-init `user-data` file, and a
  first-boot handoff page to set the admin password and confirm the recovery
  phrase.
- **Idempotent retries and questions as data.** Make repeated `start`, `load`,
  `update`, and `deploy` runs converge cleanly (`unchanged` on a matching
  bundle hash, deduplicated active jobs, `kelso activity wait <id>` to
  reattach), and include structured `ConfigRequest` JSON on exit 2 when a
  command refuses for missing config.
- **Webhook for problems and activity.** Allow configuring one webhook URL that
  receives new problems (and optionally activity events), queuing undelivered
  messages in a `logtab` spool until the endpoint recovers.
- **`--plan` on state-changing commands *(low priority)*.** Expose existing
  plan objects (`RemovalPlan`, `RestorePlan`, `CleanupPlan`, etc.) via `--plan`
  as text for humans and JSON for agents so changes can be reviewed before
  applying.
- **Digest-pinned backups and cleanup retention *(low priority)*.** Record
  resolved image digests in every backup, have `cleanup` keep images referenced
  by retained backups, and restore to the recorded digests so manual `kelso
  restore` always reproduces the prior version.

## Future ideas

Parked post-1.1 ideas kept here as brief reminders, not committed specs.

- **Kelso auth, the rest.** kelso-gw signs visitors in with passcodes and
  domain accounts, mapped to an app account at the `header` or `session`
  level, or passed through to the app's own login. Left: `headers` in a
  session-level result (ADR 0004), and bundle commands that create and remove
  app accounts.
- **Host Commands and Cron** - Have kelsod just run arbitrary commands on the host
  secheduleable by cron.
- **Version rules for updates.** Optional `upgrade_from` constraints and
  manifest-level migrations so unsupported version jumps are refused before
  touching data and downgrades always go through `kelso restore`.
- **Off-host volumes (incl for backup).** Support S3, Backblaze B2 or things like
  that as "host" volumes, and allow for that as a destination for backups.
- **Restricted network `tcp` connections.** Expose kproxy's TCP relay as a
  `tcp` connection kind in manifests for apps running in `restrict` mode.
- **Shared database services.** Offer an optional shared database server across
  apps once per-app database backup and restore is supported.
- **One UI for several hosts.** Manage multiple kelso hosts from one `kelso-ui`
  over kelsod's API with TLS and operator-approved access tokens (starting with
  a stable host ID and moving `kelso-ui` fully onto kelsod's API).
- **Scoped credentials.** Issue API tokens restricted to specific verbs (such
  as deploy and logs without restore, purge, or secrets).
- **A socket per role.** Expand kelsod's socket split beyond `admin` and
  `sign_in` to an `app.sock` where apps can read/write their own config
  or tokens and emit events to kelso's activity journal.
- **Hide app ports from the LAN.** Give operators a way to keep an app's host
  ports off `route_address` so the app is reachable only through a reverse
  proxy or gateway (needed for apps that trust `Remote-User` without a shared
  secret, like Paperless-ngx, or apps with login turned off, like Sonarr
  `External`). Mechanism left open for now.
- **Sleeping apps.** Keep apps stopped by default and start them on demand from
  a cron job or incoming request.
- **Rootless Docker and Podman.** Support rootless container runtimes once
  volume inspection and cleanup no longer depend on rootful access in
  `rootfs.py`.

## Small fixes & docs

Small items we run into and want to keep track of.

- **Refuse volume names that match volume kinds.** Disallow `data`, `bulk`,
  `logs`, `temp`, `app`, and `host` as volume names so output and `kelso
  start`'s `Data:` line are never ambiguous.
- **kelsod's shutdown cleanup never runs.** uvicorn re-raises SIGTERM after
  shutting down, with the default handler restored, so `systemctl stop kelsod`
  kills it before the `finally` in `serve`: start group 0 keeps running, the
  admin socket is left behind, and mDNS names stay recorded, so `kelso status`
  lists names no one announces. A SIGTERM handler that exits normally fixes it,
  but then every kelsod restart, upgrades included, stops group 0 (kelso-ui).
- **`kelso config <app> --edit` breaks on a long form.** In a terminal, an app
  with more to configure than the terminal has rows runs off the bottom.
- **Pin the Unifi case study's image.** `docs/case_study.md` runs
  `unifi-network-application:latest`, against `write-app`'s rule to pin
  image tags. Fix it when the case study gains its gateway sign-in step.
- **Full loaded-manifest viewer on the app page.** Let operators open the
  complete loaded manifest in `kelso-ui` rather than only the short summary.
- **Routes guide.** Document Cloudflare Tunnel, Nginx Proxy Manager (with
  wildcard certs), Pangolin, `route_address`, and assigning, publishing, and
  checking routes.
- **"What kelso does to your containers" reference.** Document everything kelso
  adds beyond the manifest: `/etc/localtime`, log rotation (10 MB x 3),
  `restart: on-failure` and boot resume, per-app private network, `kelso.*`
  labels, `KLSO_*` variables, and the `port_base` host port range.
- **Release hygiene.** Add a changelog or release notes per tag, a platform
  statement in `README.md` (Linux with systemd, amd64 and arm64, tested on
  Ubuntu Server 26.04 and Raspberry Pi OS), and matching GitHub description and
  topics.
- **Provide stable (host) x (app) identifier** Something like ${klso.app_uuid}
  which depends on both the host's master key and the app identifier.
- **Support User UUIDs in sign_in protocol** For services that identifiy users
  by a uuid (sensible choice!) allow for that in the protocol rather than just
  a free string field.
