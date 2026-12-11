# Installing kelso

Kelso runs on Linux with systemd. One command installs docker, `uv` and kelso,
sets kelso up in `~/kelso`, and ends with an address to open in a browser:

```bash
curl -fsSL https://raw.githubusercontent.com/nepthar/kelso/latest/install.sh | bash
```

Run it as the user kelso should run as, not root; it uses `sudo` where it needs
to. It asks before it installs anything, because the web UI it starts controls
kelso and every app; `KLSO_HUMAN_YES=true`, set for `bash`, answers that for a
person who has already agreed. It knows Ubuntu, Raspberry Pi OS and Debian, and can be pasted again after
a failure: it skips what is already installed, and on an existing `~/kelso` it
only brings kelsod and kelso's own apps up to the kelso it installed. It installs the newest release; `KLSO_VERSION`, set for `bash`, names
another tag or a branch (`| KLSO_VERSION=main bash`). The rest of this section
is the same steps, to run by hand.

Kelso needs `git`, `docker` with the compose plugin, and `uv`, and `kelso system init
--web` needs `openssl`. Docker must run
as root, with your user in the `docker` group: rootless docker and podman are
not supported yet. `kelso system init` checks all of this and refuses to run until it
holds.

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
`latest` is a tag that moves to each release as it is cut. Name another tag or
a branch there instead to install that: `@v1.0.1` stays on one release, `@main`
is the newest kelso, and `kelso --version` shows the commit you got. Kelso
follows a release or a branch from then on; it does not follow a commit id, and
a branch with a `/` in its name is not supported.

`kelso system init` copies kelso's own apps out of the install into
`repos/staples`, the `[repo.staples]` entry in `config.toml`. That folder is a
git repository kelso commits to once per version, and replaces when it updates
itself. To change one of those apps, copy it to `repos/local` and change the
copy. A repo you add from GitHub may end its url in `@<branch or tag>`; without
one it is the repository's default branch.

The install carries two commands: `kelso`, the CLI, and `kelsod`, the daemon
that starts apps at boot, runs their cron jobs, records metrics, and serves the
admin API the web UI talks to.

`init --yes` sets kelso up in `~/kelso`, copies its own apps into
`repos/staples`, and runs `kelsod` as a systemd service that runs as you. Installing that service takes
`sudo`, which may ask for your password. Plain `kelso system init` asks where to put
the root instead. It also sets `route_address` in `~/kelso/config.toml` to the
network adapter carrying this machine's LAN address. Apps with routes are
published there and do not start without it, so if `init` says it found none,
set it yourself: one IP address, or adapter names such as `"eth0"`.

`init` shows a twelve-word recovery phrase. Every key kelso encrypts your
apps' secrets with is derived from it, and it is the only way to read them, or
a backup of them, on another machine. Save it in a password manager. `kelso
secret recovery-phrase` shows it again.

With `--web`, `init` then prints an address and waits. The page there asks for
two words of the phrase, to check you have it, and for the web UI's admin
password; then, in the terminal, `init` shows what the web UI is allowed to
do, asks, starts it and prints where it is. `--human-yes` skips that question,
as `install.sh` does once you have agreed at its own. The page is
https with a certificate `init` makes for it, so your browser warns once
here and once at the web UI, which makes its own. The phrase itself never
leaves the terminal: what crosses the network is those two words and the
password. Ctrl-C at the wait skips the
page, and kelso is set up either way. Without `--web`, `init` stops after the
phrase, and the web UI is two commands: `kelso config kelso-ui admin_pass=-`,
which asks for the password, then `kelso start kelso-ui`.

Without systemd, `kelso system init` skips the service: run `kelsod` in a terminal
when you want apps started, cron run, or the web UI. `kelso system service`
installs the service for a root that already exists.

## macOS with Docker Desktop

A Mac is a workstation for writing apps, not a kelso host, and `install.sh`
refuses to run on one. Install Docker Desktop and `uv` yourself, then:

```bash
uv tool install "git+https://github.com/nepthar/kelso@latest"
kelso system init --yes
```

There is no systemd, so `init` installs no service and `--web` is refused.
Run `kelsod` in a terminal when you want apps started, cron run, or the web
UI. Docker Desktop cannot carry kelsod's admin socket into a container, so
the web UI reaches it over TCP: set `port = 9800` under `[kelsod]` in
`config.toml`, restart `kelsod`, then run the commands below. The second puts
the web UI in `open` network mode, because its usual `restrict` lets nothing
reach the host, kelsod included.

```bash
kelso config kelso-ui api_address=host.docker.internal:9800
kelso config kelso-ui network.mode=open
kelso config kelso-ui admin_pass=-
kelso start kelso-ui
```

How a machine's kelsod runs is the `[kelsod]` table in `config.toml`; a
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
`kelso system init` sets up one repo, `staples`: the apps kelso maintains. Kelso's demo
apps are small ones that each show off a feature; add them, then start one and
run its commands:
```bash
kelso repo add github://nepthar/kelso/demo-apps --name demos
kelso start demo-cron
kelso cmd demo-cron
kelso cmd demo-cron stamp hello
kelso cmd demo-cron show
kelso logs demo-cron
kelso stop demo-cron
```
Each demo is one readable file: `repos/demos/demo-apps/net.klso.demo-cron.klso.md` is the
one above. `kelso repo list` shows every app you can start, and when you are
done exploring, `kelso unload demo-cron` and `kelso repo remove demos` tidy up.

## Upgrading kelso
```bash
kelso system update
```
This looks up the release the `latest` tag names. If it is newer than yours, it
asks you, installs it with `uv`, replaces `repos/staples` with the new kelso's
own apps, and restarts kelsod with `sudo`. Apps keep running throughout, except
those in run_group `always`, which stop and start with kelsod. Loaded apps keep the
version they were loaded at; `kelso update <app>` moves one to what its repo
holds now.

A fix to one of kelso's own apps arrives the same way, as a point release such
as `v1.0.2` to `v1.0.3`. Kelso will not replace a `repos/staples` that someone
changed: it leaves the folder and says what to do.

A kelso installed from a branch, such as `@main`, follows that branch instead.
To move to another tag or branch, install it by name, then let it take over:
```bash
uv tool install --force "git+https://github.com/nepthar/kelso@<tag or branch>"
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
`kelso system uninstall` prints these for your machine, with your kelso root
in them, and removes nothing itself.

`kelso down` stops every app but kelso-ui (run_group `always`), which stops
with kelsod in the second command. The fourth command deletes all of kelso's data,
app volumes included; `sudo`, because containers write volume files as root.
Skip it to keep the root, which stays a folder of ordinary compose projects.
Backups go with the root unless `backups/` is a link to another disk, and a
backup you keep can only be read with the recovery phrase, so save it first.
Docker images kelso pulled stay until you remove them (`docker image prune -a`).

## Volume storage locations

App volumes live in `<kelso_root>/volumes/<kind>/<app>/<volume>` where `<kind>`
is one of `data`, `temp`, `bulk` and `logs`. You probably want to change where
some of these volumes are stored and you can do so with symlinks.

For example:
```
mv ~/kelso/volumes/bulk/* /mnt/nas/kelso-bulk/
rmdir ~/kelso/volumes/bulk
ln -s /mnt/nas/kelso-bulk ~/kelso/volumes/bulk
```

**Note: On a share that may not be mounted, link to a directory *inside* the share,
never to the mount point itself.** Kelso checks for dangling links and this is its
only signal that the volume has not been mounted yet.

If kelso finds dangling links to volume roots, it will refuse to start apps
rather than re-populate with empty folders.

## Backups

Every night at 3am, kelsod backs up each app's data volumes, configuration and
loaded copy, and kelso's own state, into `backups/` in the kelso root. What is
included is in [volumes](volumes.md). `kelso backup` shows where they go and
how the last run went; `kelso backup run` takes one now; `kelso restore <app>
<backup>` puts an app back.

The schedule is the `[backup]` table `kelso system init` writes into `config.toml`:

```toml
[backup]
schedule = "0 3 * * *"
```

Remove the `schedule` line, or the whole table, and kelsod takes no backups on
its own; `kelso backup run` still works.

Like a volume root, `backups/` is meant to be linked to another disk:

```
mv ~/kelso/backups /mnt/nas/kelso-backups
ln -s /mnt/nas/kelso-backups ~/kelso/backups
```

A link to nothing is refused, so an unmounted share is never filled from the
local disk. To insist that backups are on a mounted disk, set it in
`config.toml`:

```toml
[backup]
require_mount = true
```

Backups are encrypted, and your recovery phrase is the only way to read them on
another machine. Keep it somewhere other than this machine.

## Recovering a machine

To bring kelso back on a new machine, or a rebuilt one, from its backups:

1. Install kelso, then `kelso system init --with-phrase`. It asks for your recovery
   phrase instead of making a new one, so it can read the backups.
2. Point volume roots that should live on another disk at it, as above. This
   machine's disks need not match the old one's. Restore shows where each
   volume root and `backups/` pointed when the backup was taken, next to where
   they point here, and asks before going on if a volume root differs.
3. `kelso restore <backups directory>`, for example
   `kelso restore /mnt/nas/kelso-backups`. It restores kelso's configuration
   and state, then every app, and points `backups/` at that directory so the
   next backup adds to it.
4. Check `config.toml`'s host volumes and `route_address` for this machine;
   `kelso doctor` reports paths that are not there. Then `kelso up`.

Restore refuses a kelso that already holds apps. `kelso system purge` deletes
every app, its data and its config, leaving config.toml, the phrase, repos,
`backups/` and the volume roots as they are; restore one app at a time instead
with `kelso restore <app> <backup>`.
