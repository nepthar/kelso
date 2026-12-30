# Installing kelso

Writing an app for an existing host? Start with the
[workstation guide](../kelso/agent_help/workstation.md). It also ships as
`kelso agent-help workstation`. The installer below sets up a host.

Kelso runs on Linux with systemd. One command installs docker, `uv` and kelso,
sets kelso up in `~/kelso`, and ends with an address to open in a browser:

```bash
curl -fsSL https://raw.githubusercontent.com/nepthar/kelso/latest/install.sh | bash
```

- Run it as the user kelso should run as, not root; it uses `sudo` where needed.
- It asks before installing anything, because the web UI it starts controls
  kelso and every app. `KLSO_HUMAN_YES=true`, set for `bash`, answers that for
  a person who has already agreed.
- It knows Ubuntu, Raspberry Pi OS and Debian.
- It can be pasted again after a failure: it skips what is installed, and on
  an existing `~/kelso` it only brings kelsod and kelso's own apps up to the
  kelso it installed.
- It installs the newest release and follows the `latest` branch. For another
  branch, or a release tag, name it once; the script and the kelso it installs
  both come from there:

  ```bash
  export KLSO_VERSION=main
  curl -fsSL https://raw.githubusercontent.com/nepthar/kelso/$KLSO_VERSION/install.sh | bash
  ```

The rest of this section is the same steps by hand.

Before writing files, `kelso system init` checks for Git 2.25+, `uv` on
your PATH, access to a rootful Docker Engine 28+ and working `docker compose
version` and `docker buildx version` commands. Use `--web` on a systemd
host with OpenSSL installed. Rootless Docker and Podman are unsupported.

After setup, Kelso assumes these tools are available. Run `kelso doctor`
to check them again after changing Docker contexts or updating the host.

## Prerequisites on a fresh Ubuntu Server
```bash
sudo apt-get update && sudo apt-get install -y git curl openssl
curl -fsSL https://get.docker.com | sudo sh
sudo usermod -aG docker $USER
curl -LsSf https://astral.sh/uv/install.sh | sh
```
Then log out and back in, so your shell picks up the `docker` group and uv's
`PATH`.

## Install kelso
```bash
uv tool install "git+https://github.com/nepthar/kelso@latest"
kelso system init --yes --web
```
Kelso follows the branch it was installed from: `latest` moves once per
release, `main` on every change. A release tag (`@v0.6`) stays on that
release. `kelso --version` shows the commit you got. A commit id is not
followed, and a branch with a `/` in its name is not supported.

The install carries two commands: `kelso`, the CLI, and `kelsod`, the daemon
that starts apps at boot, runs their cron jobs, records metrics, and serves the
admin API the web UI talks to.

`init --yes`:

- sets kelso up in `~/kelso` (plain `kelso system init` asks where to put the
  root instead);
- copies kelso's own apps into `repos/staples`, the `[repo.staples]` entry in
  `config.toml`. That folder is a git repository kelso commits to once per
  version and replaces when it updates itself. To change one of those apps,
  copy it to `repos/local` and change the copy;
- runs `kelsod` as a systemd service that runs as you. Installing it takes
  `sudo`, which may ask for your password;
- sets `route_address` in `config.toml` to the network adapter carrying this
  machine's LAN address. Apps with routes are published there and do not start
  without it, so if `init` found none, set it yourself: one IP address, or
  adapter names such as `"eth0"`.

A repo you add from GitHub may end its url in `@<branch or tag>`; without one
it is the repository's default branch.

`init` shows a twelve-word recovery phrase. Every key kelso encrypts your apps'
secrets with is derived from it, and it is the only way to read them, or a
backup of them, on another machine. Save it in a password manager. `kelso
secret recovery-phrase` shows it again.

With `--web`, `init` then prints an address and waits. The page there asks for
two words of the phrase, to check you have it, and for the web UI's admin
password. Back in the terminal, `init` shows what the web UI is allowed to do,
asks, starts it and prints where it is; `--human-yes` skips that question, as
`install.sh` does once you have agreed at its own. The page is https with a
certificate `init` makes, so your browser warns once here and once at the web
UI, which makes its own. The phrase never leaves the terminal: only the two
words and the password cross the network. The page closes after five minutes,
and Ctrl-C at the wait skips it. Kelso is set up either way; don't run `init`
again, but set up the web UI with the two commands below.

Without `--web`, `init` stops after the phrase. Start the web UI with `kelso
config kelso-ui admin_pass=-` (it asks for the password), then `kelso start
kelso-ui`.

Without systemd, `kelso system init` skips the service: run `kelsod` in a
terminal when you want apps started, cron run, or the web UI. `kelso system
service` installs the service for a root that already exists.

## macOS with Docker Desktop

A Mac is a workstation for writing apps, not a kelso host; `install.sh` refuses
to run on one. Install Docker Desktop and `uv` yourself, then:

```bash
uv tool install "git+https://github.com/nepthar/kelso@latest"
kelso system init --yes
```

Save the recovery phrase privately. For a local preview, enable
`dev_mode = true` at the top of `$(kelso root)/config.toml` and follow
`kelso agent-help write-app`. The CLI can start apps directly.

There is no systemd, so `init` installs no service and `--web` is refused.
Run `kelsod` in a terminal for scheduled jobs or the optional web UI.
Docker Desktop cannot carry kelsod's admin socket into a container, so the web
UI reaches it over TCP: set `port = 9800` under `[kelsod]` in `config.toml`,
restart `kelsod`, then run the commands below. The second is needed because the
web UI's usual `restrict` mode lets nothing reach the host, kelsod included.

```bash
kelso config kelso-ui api_address=host.docker.internal:9800
kelso config kelso-ui network.mode=open
kelso config kelso-ui admin_pass=-
kelso start kelso-ui
```

The `[kelsod]` table in `config.toml` sets how a machine's kelsod runs; a
change takes a restart of kelsod:

```toml
[kelsod]
port              = 9800          # also serve the admin API over TCP
host              = "127.0.0.1"   # where; off loopback it has no authentication
startup_jobs      = "skip"        # leave kelso's scheduled jobs to their schedules
up_at_boot        = "services"    # `kelso up services` at boot: no apps; "none" for nothing
```

Left out, kelsod listens on its admin socket alone, runs each scheduled job as
it starts, and brings back every app that was running.

## Try it
`kelso system init` sets up one repo, `staples`: the apps kelso maintains. The
demo apps each show off one feature:
```bash
kelso repo add github://nepthar/kelso/demo-apps --name demos
kelso start demo-cron
kelso cmd demo-cron
kelso cmd demo-cron stamp hello
kelso cmd demo-cron show
kelso logs demo-cron
kelso stop demo-cron
```
Each demo is one readable file, such as
`repos/demos/demo-apps/net.klso.demo-cron.klso.md`. `kelso repo list` shows
every app you can start. To tidy up: `kelso unload demo-cron` and `kelso repo
remove demos`.

## Upgrading kelso
```bash
kelso system update
```
This looks up the newest commit of the branch kelso follows. If it is not
yours, it asks, installs it with `uv`, replaces `repos/staples` with the new kelso's own
apps, and restarts kelsod with `sudo`. Apps keep running. Loaded apps keep the
version they were loaded at; `kelso update <app>` moves one to what its repo
holds now.

Fixes to kelso's own apps arrive the same way, as a point release (`v0.6` to
`v0.6.1`) on `latest`. Kelso will not replace a `repos/staples` that someone changed: it
leaves the folder and says what to do.

A kelso on a release tag stays there. To move to another branch or tag, install it by name, then let it take over:
```bash
uv tool install --force "git+https://github.com/nepthar/kelso@<branch or tag>"
kelso system update --post
```

## Uninstalling kelso
```bash
kelso down
sudo systemctl disable --now kelsod.service
sudo rm /etc/systemd/system/kelsod.service
sudo rm -rf ~/kelso
uv tool uninstall kelso
```
`kelso system uninstall` prints these with your kelso root in them, and
removes nothing itself.

- `kelso down` stops every app, including kelso-ui.
- The fourth command deletes all of kelso's data, app volumes included; it
  needs `sudo` because containers write volume files as root. Skip it to keep
  the root, which stays a folder of ordinary compose projects.
- Backups go with the root unless `backups/` is a link to another disk. A
  backup can only be read with the recovery phrase, so save it first.
- Docker images kelso pulled stay until you remove them (`docker image prune -a`).

## Volume storage locations

App volumes live in `<kelso_root>/volumes/<kind>/<app>/<volume>`, where
`<kind>` is `data`, `temp`, `bulk` or `logs`. To store a kind elsewhere, replace
its folder with a symlink:
```
mv ~/kelso/volumes/bulk/* /mnt/nas/kelso-bulk/
rmdir ~/kelso/volumes/bulk
ln -s /mnt/nas/kelso-bulk ~/kelso/volumes/bulk
```

**On a share that may not be mounted, link to a directory *inside* the share,
never to the mount point itself.** A dangling link is kelso's only sign that
the share is not mounted: kelso then refuses to start apps rather than fill
the volume root with empty folders.

## Backups

By default, kelsod backs up each hosted app's data volumes, configuration
and loaded copy every night at 3am. It saves these and kelso's own state
in `backups/` in the kelso root. What is
included is in [volumes](volumes.md). `kelso backup` shows where they go and
how the last run went; `kelso backup run` takes one now; `kelso restore <app>
<backup>` puts an app back.

The schedule is the `[backup]` table `kelso system init` writes into
`config.toml`. Remove the `schedule` line, or the whole table, and kelsod takes
no backups on its own; `kelso backup run` still works.

```toml
[backup]
schedule = "0 3 * * *"
```

**Workstations.** Setting `dev_mode = true` at the top of `config.toml`
enables `--dev` and pauses scheduled backups for the entire host. Removing
the setting resumes the configured schedule. Ordinary apps still get manual
backups and safety backups before updates and restores.

Kelso skips apps loaded with `--dev` even after you turn off `dev_mode`.
Updating or restoring a development app proceeds without saving its current
state. Kelso prints a note when it skips that backup. To include an app
in backups again, run `kelso load <path>` without `--dev`.
Existing backups stay subject to the usual retention rules.

Like a volume root, `backups/` is meant to be linked to another disk:

```
mv ~/kelso/backups /mnt/nas/kelso-backups
ln -s /mnt/nas/kelso-backups ~/kelso/backups
```

A link to nothing is refused, so an unmounted share is never filled from the
local disk. To insist that backups are on a mounted disk, add
`require_mount = true` to `[backup]`.

Backups are encrypted, and your recovery phrase is the only way to read them on
another machine. Keep it somewhere other than this machine.

## Restore one app

Choose a point in time with `kelso backup list <full-app-id>`. Restore puts
the loaded bundle, settings and backed-up data back together. Changes since
that time disappear from the live app. A host folder such as a photo library
has its own backup arrangements.

```bash
kelso stop com.example.notes
kelso restore com.example.notes <backup-id>
kelso start com.example.notes --wait
```

Use the full id and replace `<backup-id>` with the id you chose. If the app
is already stopped, skip the first command. Check its usual link afterward.
Kelso normally saves the current state before replacing it. Restoring the
newest such safety copy skips that extra backup so you can undo a restore
without starting another cycle. The source you edit on your workstation
stays as it was.

## Recovering a machine

To bring kelso back on a new or rebuilt machine from its backups:

1. Install kelso, then `kelso system init --with-phrase`. It asks for your
   recovery phrase instead of making a new one, so it can read the backups.
2. Link volume roots that should live on another disk, as above. This
   machine's disks need not match the old one's. Restore shows where each
   volume root and `backups/` pointed when the backup was taken next to where
   they point here, and asks before going on if a volume root differs.
3. `kelso restore <backups directory>`, for example
   `kelso restore /mnt/nas/kelso-backups`. It restores kelso's configuration
   and state, then every app, and points `backups/` at that directory so the
   next backup adds to it.
4. Check `config.toml`'s host volumes and `route_address` for this machine;
   `kelso doctor` reports paths that are not there. Then `kelso up`.

Restore refuses a kelso that already holds apps. `kelso system purge` deletes
every app, its data and its config, leaving config.toml, the phrase, repos,
`backups/` and the volume roots as they are. Or restore one app at a time with
`kelso restore <app> <backup>`.
