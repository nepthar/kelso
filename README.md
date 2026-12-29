# Kelso: a small cloud you own

**No sign-ups. No terms. No privacy policy. Run software like it's 1997.**

Kelso is a "small cloud" platform for running apps on a computer you own: a hosting tool, an easy to skim app format, a gateway with sign-in, backups and metrics, and outgoing connections locked down for apps you might not fully trust. If you can paste a few commands and roughly know what Docker is, it is about as hard to set up as Home Assistant, and easier to add apps to.

![The kelso web UI: host resources and loaded apps](docs/images/kelso-ui.jpg)

- **Set up your machine once; every app after that just fits.** An app says what it needs; you tell Kelso about your disks and network once, and it tailors each app to them.
- **Best practices built in.** Encrypted backups taken at a coherent point in time, restore, updates that back up first, health and metrics in the web UI, and a gateway with sign-in.
- **It grows with you.** Start on a Raspberry Pi. Add a NAS for backups, and a domain or a faster disk later, without changing a single app.
- **Copy, modify, share.** An app is a few files layered onto an existing container image. Remix one by editing a few lines of text (or have AI do it).
- **Build your own.** Run an app live on your own computer while you work on it, then push it to your machine with one command.

> **0.6 is in progress.** Kelso is not 1.0: its security, the gateway's above all, has not been reviewed, so don't rely on it yet. The [roadmap](docs/roadmap.md) says what is left.

## Try it

Already have a host? [Set up a workstation](kelso/agent_help/workstation.md)
to write apps. The command below sets up a new host.

Linux with systemd, amd64 or arm64; tested on Ubuntu Server 26.04 and Raspberry Pi OS.

```bash
curl -fsSL https://raw.githubusercontent.com/nepthar/kelso/latest/install.sh | bash
```

It installs docker and kelso, shows your recovery phrase to write down, and prints an address. Open it in a browser to choose your admin password. Then starting an app is two clicks, or:

```bash
kelso start mealie
```

![kelso load, start and logs in a terminal](docs/images/kelso-demo.gif)

To run the steps by hand instead of piping a script into a shell, see the [install guide](docs/install.md).

## What an app looks like

An app is a *bundle*: a `manifest.toml` and any files it ships. The manifest says what the app needs and nothing about your machine. The [weather board](demo-apps/net.klso.weatherboard.klso) demo, lightly trimmed:

```toml
[app]
version      = "0.1.0"
description  = "A weather board for the hallway tablet"
network_mode = "restrict" # No access except the connection below

[connections]
weather = { kind = "web", hosts = ["open-meteo.com"] }

[config]
place = { default = "Kelso Mountains, California" }
units = { default = "fahrenheit" }

[volumes]
board = { kind = "app", src = "board.py" }
data  = { kind = "data" }
cache = { kind = "temp" }

[run.main]
image   = "python:3.12-alpine"
cmd     = ["python", "/app/board.py"]
volumes = { board = "/app/board.py", data = "/data", cache = "/cache" }
env     = { PLACE = "${place}", UNITS = "${units}" }

[run.main.routes]
main = { port = "8080" }
```

| The app says | Kelso provides |
| --- | --- |
| It may reach one site on the internet | A network where nothing else is reachable |
| It has two settings | A form in the web UI, or `kelso config` |
| It ships one file of its own | That file, layered read-only onto a stock Python image |
| It keeps state it must not lose | A folder on the disk you chose for data, backed up nightly |
| It keeps a cache | A folder on the disk you chose for scratch, never backed up |
| It serves a web page | A port, and a name on your gateway if you have one |

Each app is a docker compose project underneath. Erase kelso and you still have an organized folder of them that run with standard docker compose commands.

The [case study](docs/case_study.md) builds a real two-container app from its upstream instructions. The [manifest reference](docs/manifest.md) lists everything a manifest can say.

## It grows with you

`kelso doctor` suggests ways to make your setup more reliable or reachable as it changes.

1. **Start small.** A Raspberry Pi, a small VM, or an old Linux laptop.
2. **Got a NAS?** Point `backups/` at it. Backups now survive a drive failure.
3. **Family wants in?** Add [kelso-gw](apps/net.klso.kelso-gw.klso) and a domain. Apps get HTTPS names, and people get accounts.
4. **Got a faster disk?** Stop kelso, copy the `data` folder over, repoint one link, start kelso.

[Volumes](docs/volumes.md) and the [install guide](docs/install.md) cover moving things.

## Share and remix

A repo of apps is a folder pushed to git. `kelso repo add` makes every app in it one `kelso start` away.

To change someone's app, copy its bundle and edit it. To add your own script or config to an existing image, put the file in the bundle and mount it. No image to build, nothing to host.

## Build your own apps

Already have a Kelso host? Start on the computer where you'll write the
app. The [workstation guide](kelso/agent_help/workstation.md) covers installing
the tool and previewing an app with `kelso start --dev`. You can hand the
finished folder to the operator for `kelso deploy`. Only the operator needs
access to the host.

Once installed, `kelso agent-help` works even before initialization. The
guides travel with the version you installed.

```bash
kelso agent-help workstation
kelso agent-help write-app
```

[Writing an app](kelso/agent_help/write-app.md) starts with a working form
that saves entries in SQLite. It walks through a local preview, deployment,
checking the link on your network, taking a backup and making a second change.
The [weather board](demo-apps/net.klso.weatherboard.klso) also shows how to
let an app reach one site for data.

### With an agent's help

- **No dead ends.** An error states the problem and the next step to fix or undo it.
- **No surprise hangs.** Nothing waits on input an agent can't give. Failures are fast and say why; loading anything dangerous needs a flag a person approved.
- **Everything is inspectable.** Folders, text files, and a log of what kelso ran and printed.
- **Secrets stay hidden.** An operator (or agent) never needs to see a secret. Kelso never writes one to disk unencrypted, and none can be set as a command line argument.
- **A manifest is small and strict.** It fits in context, mistakes are loud errors, and a human can read its needs at a glance.
- **The docs ship with the tool.** `kelso agent-help` describes the installed version.

## What kelso does not do

The [security page](docs/security.md) says what kelso protects and what it leaves to you. Two to know up front: kelso has full control of the machine it runs on, and a gateway does not stop devices on your own network from reaching an app directly. That is fine for running Mealie or Home Assistant on your home network.

Kelso is probably not for you if:

- You want a one-click app store.
- You need failover, more than about 25 people using it at once, or serious compute.
- You are self-hosting to learn a specific technology such as Kubernetes.
- You are happy writing and managing docker compose files by hand.

## Apps today

`kelso system init` adds the [staples](apps) repo, the apps kelso maintains:

| App | |
| --- | --- |
| [kelso-ui](apps/net.klso.kelso-ui.klso) | Web interface for kelso, over the kelsod admin socket |
| [kelso-gw](apps/net.klso.kelso-gw.klso) | HTTPS proxy for your apps on ports 80 and 443, with sign-in for the apps you choose |
| [immich](apps/net.klso.immich.klso.md) | Photo and video backup |
| [jellyfin](apps/net.klso.jellyfin.klso.md) | Stream your movies, shows and music to any device |
| [mealie](apps/net.klso.mealie.klso.md) | Recipes and shopping lists |
| [nginx-proxy-manager](apps/net.klso.nginx-proxy-manager.klso.md) | Reverse proxy with Let's Encrypt certificates |
| [cloudflared](apps/net.klso.cloudflared.klso.md) | Cloudflare Tunnel connector for the cloudflare_tunnel gateway provider |
| [unifi-network-application](apps/net.klso.unifi-network-application.klso) | Unifi Network Application from linuxserver.io |
| [adguard-pause](apps/net.klso.adguard-pause.klso) | A giant button that pauses AdGuard DNS blocking for a while |
| [mirror](apps/net.klso.mirror.klso) | Mirrors of git repositories, updated every so many minutes |

The [demo apps](demo-apps) each show off one feature in one readable file.

## Docs

- [Vision](docs/vision.md) — what it means to own the software you use together
- [Installing kelso](docs/install.md): prerequisites, upgrading, uninstalling, volume locations
- [Manifest](docs/manifest.md): the anatomy of an app's manifest
- [Volumes](docs/volumes.md): the kinds, and which are backed up
- [Security](docs/security.md): what kelso promises, and what it does not
- [Case study](docs/case_study.md): building an app from scratch
- [Setting up a workstation](kelso/agent_help/workstation.md) for an existing host
- [Writing an app](kelso/agent_help/write-app.md): from bundle to `kelso start --dev` to `kelso deploy`
- [Fitting an app to a gateway's sign-in](kelso/agent_help/sign-in.md): when to let the gateway handle sign-in and when to add an app account
- [The sign-in protocol](docs/sign-in.md): the request and result a gateway and an app exchange
- [Roadmap](docs/roadmap.md): known issues and the todo list
- [Test suite](docs/testing.md): how it is put together

## Contributing

Contributions are welcome under the Apache License 2.0; see [CONTRIBUTING.md](CONTRIBUTING.md) for the sign-off (DCO) and the checks to run before a PR.

## Why "Kelso"?

[Kelso](https://www.nps.gov/moja/learn/historyculture/kelso-depot.htm) was a small, unremarkable but important train stop in the Mojave desert. Like this app, it served a purpose with little fanfare.

## Run software like it's 1997

I want to enable more people to **run software like it's 1997**. Back in 1997, you bought a copy of Microsoft Word and MSFT had NO IDEA what crazy manifestos you were writing with it, because it was your copy running on hardware you controlled. You could pull the plug. You didn't lose access to your documents if you stopped paying a subscription. "I'm altering the deal, pray I don't alter it any further" was a fun line from Star Wars, not the *implication* of the latest "update" from Adobe Creative Cloud.

What I want to keep from today is the ability to send someone a link and work together. [That’s the other half of the vision for Kelso.](docs/vision.md)
