# Kelso: a small cloud you own

**No sign-ups. No terms. No privacy policy. Run software like it's 1997.**

Kelso is a platform for running apps on a computer you own: the hosting tool, an app format you can read in a minute, a gateway with sign-in, backups and metrics. It is for anyone who could set up Home Assistant: happy to paste a few commands, and roughly aware of what Docker is.

![The kelso web UI: host resources and loaded apps](docs/images/kelso-ui.jpg)

- **Set up your machine once; every app after that just fits.** An app says what it needs, and Kelso says how. You tell Kelso about your disks and your network one time, and it tailors each app to them.
- **Best practices built in.** Encrypted backups taken at a coherent point in time, restore, updates that back up first, health and metrics in the web UI, and a gateway with sign-in.
- **It grows with you.** Start on a Raspberry Pi. Add a NAS, a domain or a faster disk later, without changing a single app.
- **Copy, modify, share.** An app is a few files layered onto an existing container image. Remixing someone's app is editing a text file.

> **1.1 is in progress.** This page describes kelso as of 1.1. Until it is tagged, the one-line install below is not there yet: follow the [install guide](docs/install.md). The [roadmap](docs/roadmap.md) says what is left.

## Try it

Kelso runs on Linux with systemd, on amd64 and arm64, and is tested on Ubuntu Server 26.04 and Raspberry Pi OS.

```bash
curl -fsSL https://raw.githubusercontent.com/nepthar/kelso/v1.1.0/install.sh | bash
```

It installs docker and kelso, then prints an address. Open it in a browser to choose your admin password and write down your recovery phrase. From there, starting an app is two clicks, or one command:

```bash
kelso start mealie
```

![kelso load, start and logs in a terminal](docs/images/kelso-demo.gif)

Would you rather not pipe a script into a shell? The [install guide](docs/install.md) lists the same steps to run by hand.

## What an app looks like

An app is a *bundle*: a `manifest.toml` and any files it ships. The manifest says what the app needs and nothing about your machine. This is the [weather board](demo-apps/net.klso.weatherboard.klso) demo, lightly trimmed:

```toml
[app]
version      = "0.1.0"
description  = "A weather board for the hallway tablet"
network_mode = "restrict"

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

Read it as a list of needs, each of which Kelso fills in on your machine:

| The app says | Kelso provides |
| --- | --- |
| It may reach one site on the internet | A network where nothing else is reachable |
| It has two settings | A form in the web UI, or `kelso config` |
| It ships one file of its own | That file, layered read-only onto a stock Python image |
| It keeps state it must not lose | A folder on the disk you chose for data, backed up nightly |
| It keeps a cache | A folder on the disk you chose for scratch, never backed up |
| It serves a web page | A port, and a name on your gateway if you have one |

Under the hood each app is a docker compose project. Erase kelso and you still have an organized folder of them that run on their own.

The [case study](docs/case_study.md) builds a real two-container app from its upstream instructions, step by step. The [manifest reference](docs/manifest.md) lists everything a manifest can say.

## It grows with you

Nothing here changes an app. Each step is a setting on the host.

1. **Start small.** One machine, everything on one disk.
2. **Got a NAS?** Point `backups/` at it. Your backups now survive the machine.
3. **Family wants in?** Add [kelso-gw](apps/net.klso.kelso-gw.klso) and a domain. Apps get HTTPS names, and people get accounts.
4. **Got a faster disk?** Stop kelso, copy the `data` folder over, repoint one link, start kelso.

[Volumes](docs/volumes.md) and the [install guide](docs/install.md) cover moving things.

## Share and remix

A repo of apps is a folder pushed to git. `kelso repo add` makes every app in it one `kelso start` away.

To change someone's app, copy its bundle and edit it. To add your own script or config to an existing image, put the file in the bundle and mount it. There is no image to build and nothing to host.

## Write your own, with an agent's help

Write a bundle on your own computer, run it there with `kelso start --dev <path>` so edits show as you make them, then put it on your kelso host with `kelso deploy <path> <host>`. [Writing an app](kelso/agent_help/write-app.md) walks through each step.

Kelso is built so an AI agent can do this with you:

- **It doesn't leave you stranded.** An error states the problem and the next step to fix or undo it.
- **No surprise hangs.** Nothing waits on input an agent can't give. Failures are fast and say why, and loading anything dangerous needs a flag a person approved.
- **Everything is inspectable.** Folders, text files, and a log of what kelso ran and what it printed.
- **Secrets are cared for.** An agent never sees one, kelso never writes one to disk unencrypted, and none is accepted as a command-line argument.
- **A manifest is small and strict.** It fits in context, and a typo is an error.
- **The docs ship with the tool.** `kelso agent-help` describes the version that is installed.

## What kelso does not do

Kelso is plain about its limits. The [security page](docs/security.md) says what it protects and what it leaves to you. Two to know up front: Kelso has full control of the machine it runs on, and a gateway does not stop devices on your own network from reaching an app directly.

Kelso is probably not for you if:

- You want a one-click app store.
- You need failover, more than about 25 people using it at once, or serious compute.
- You are self-hosting to learn a specific technology such as Kubernetes.
- You are happy tending docker compose files by hand.

## Apps today

`kelso init` adds the [staples](apps) repo, the apps kelso maintains:

| App | |
| --- | --- |
| [kelso-ui](apps/net.klso.kelso-ui.klso) | Web interface for kelso, over the kelsod admin socket |
| [kelso-gw](apps/net.klso.kelso-gw.klso) | An HTTPS proxy for your apps on ports 80 and 443, with sign-in for the apps you choose |
| [immich](apps/net.klso.immich.klso.md) | Self-hosted photo and video backup |
| [jellyfin](apps/net.klso.jellyfin.klso.md) | Stream your own movies, shows and music to any device |
| [mealie](apps/net.klso.mealie.klso.md) | Manage, save, share recipes and make shopping lists |
| [nginx-proxy-manager](apps/net.klso.nginx-proxy-manager.klso.md) | Reverse proxy, w/ ssl certs managed by letsencrypt |
| [cloudflared](apps/net.klso.cloudflared.klso.md) | Cloudflare Tunnel connector for the cloudflare_tunnel gateway provider |
| [unifi-network-application](apps/net.klso.unifi-network-application.klso) | Unifi Network Application from linuxserver.io |
| [adguard-pause](apps/net.klso.adguard-pause.klso) | A service that pauses adguard DNS blocking for a while via giant button |
| [mirror](apps/net.klso.mirror.klso) | Keeps mirrors of git repositories, updated every so many minutes |

The [demo apps](demo-apps) are small ones that each show off a feature, one readable file apiece.

## Docs

- [Installing kelso](docs/install.md): prerequisites, upgrading, uninstalling, volume locations
- The anatomy of a kelso app [manifest](docs/manifest.md)
- [Volumes](docs/volumes.md): the kinds, and which are backed up
- [Security](docs/security.md): what kelso promises, and what it does not
- A [case study](docs/case_study.md): building an app from scratch
- [Writing an app](kelso/agent_help/write-app.md): the dev workflow, from bundle to `kelso start --dev` to `kelso deploy`
- [Fitting an app to a gateway's sign-in](kelso/agent_help/sign-in.md): `[sign_in]`, for apps that can trust a header
- [The sign-in protocol](docs/sign-in.md): the request and result a gateway and an app exchange
- The [roadmap](docs/roadmap.md), with known issues and the todo list
- How the [test suite](docs/testing.md) is put together

## Contributing
Contributions are welcome under the Apache License 2.0; see [CONTRIBUTING.md](CONTRIBUTING.md) for the sign-off (DCO) and the checks to run before a PR.

## Why "Kelso"?
[Kelso](https://www.nps.gov/moja/learn/historyculture/kelso-depot.htm) was a small, unremarkable but important train stop in the Mojave desert. Like this app, it served a purpose with little to no fanfare.

## Run software like it's 1997
I want to enable more people to **run software like it's 1997**. Back in 1997, you bought a copy of Microsoft Word and MSFT had NO IDEA what crazy manifestos you were writing with it, because it was your copy running on hardware you controlled. You could pull the plug. You didn't lose access to your documents if you stopped paying a subscription. "I'm altering the deal, pray I don't alter it any further" was a fun line from Star Wars, not the *implication* of the latest "update" from Adobe Creative Cloud.
