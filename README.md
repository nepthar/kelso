# Kelso Hosting Platform

**A declarative selfhosting platform for managing and distributing apps.**

Kelso is a self-hosting management system where apps are packages that describe *what* they need rather than *how* they get it. This, combined with a small amount of one time configuration allows for easy distribution, secrets, management, and backups of self-hosted apps.

![The kelso web UI: host resources and loaded apps](docs/images/kelso-ui.jpg)

- **Configure your system layout once, load any app.** Kelso uses the system layout you specify along with each app's manifest to tailor each app to your hardware.
- **No vendor lock-in by design.** Under the hood, each app is a docker compose project. If you erase `kelso` from your system, you'll still have an organized, functional folder tree of docker compose stacks that you can directly interact with. Try it!
- **LLMs can build and deploy apps in minutes** Kelso is uncomplicated and well documented. LLMs have no trouble reading the docs and creating deployment-ready, custom applications for you.
- **Backup and restore easily** `kelso backup run <app>` stops the app, backs up data + configuration and loaded copy together, and starts it again. If your app doesn't require 100% uptime, you can confidently back up/restore from a perfect frozen state.

## How does it work?
Kelso provides an "infrastructure as code" platform with just enough abstraction for self hosting. Each app is packaged as a kelso app bundle that 1) defines a `manifest.toml` which fully describes the app's containers and what they need and 2) optionally contains any helper scripts or files. A bundle is either a `<app_id>.klso` folder or, for small apps, a single `<app_id>.klso.md` markdown file with the same files embedded in code blocks (see [demo-markdown](demo-apps/net.klso.demo-markdown.klso.md)). Here's a simplified example:

net.klso.unifi-network-application.klso/manifest.toml:
```toml
[app]
description = "Unifi Network Application from linuxserver.io"
network_mode = "open"

[config]
# A secret that the user never has to set, generated on load and stored encrypted.
mongo_pass = { secret = true, default = "auto" }

[volumes]
db_data    = { kind = "data" }
app_config = { kind = "data" }

[run.unifi-db]
image   = "docker.io/mongo:8.0.11"
volumes = { db_data = "/data/db" }
env     = { MONGO_PASS = "${mongo_pass}", ... }

[run.main]
image   = "lscr.io/linuxserver/unifi-network-application:10.6.109"
volumes = { app_config = "/config" }
env     = { MONGO_HOST = "unifi-db", MONGO_PASS = "${mongo_pass}", ... }

[run.main.routes]
main = { port = "8443", scheme = "https" }
```

This describes everything that the Unifi Network Application needs to run on Kelso. You then bring it up with:
```
$ kelso load unifi-network-application
$ kelso start unifi-network-application
```

![kelso load, start and logs in a terminal](docs/images/kelso-demo.gif)

Under the hood, Kelso is using the manifest + your configuration to create a docker compose project.

Manifests are small enough to be digested in a few seconds. For a full, functioning example, see my [case study](docs/case_study.md) on the Unifi Network Application where we build the manifest from scratch in a few minutes.

## What Kelso provides

- **A web UI.** Host resources, loaded apps, volumes, backups, routes, cron and activity, served by the [kelso-ui](apps/net.klso.kelso-ui.klso) app over kelsod's admin socket.
- **Secrets.** Declared in the manifest, generated on load, stored encrypted. No hidden `.env` files.
- **Volumes.** Each app specifies what class of storage it needs: normal data, bulk data, logs, and temp.
- **Backups.** Nightly, deduplicated and encrypted, into `backups/` or wherever you link it. Each app is backed up at a coherent point in time and restored the same way; only your recovery phrase can read them. See [volumes](docs/volumes.md) for what is included.
- **Cron.** Scheduled commands inside an app, run by kelsod.
- **Routes.** Publish an app at a name of its own. [kelso-gw](apps/net.klso.kelso-gw.klso) is kelso's gateway: HTTPS on your domain with one wildcard certificate, and sign-in for the apps you choose. Cloudflare Tunnel, Nginx Proxy Manager and Pangolin work too.
- **Restricted networking.** An app in `restrict` mode reaches only the internet domains and addresses on your network that its manifest lists, through a proxy kelso runs beside it. `ask` holds anything else until you decide, and `watch` logs every host it reaches. You can put any app in one of these modes with `kelso config <app> network.mode=<mode>`. Needs docker 27 or newer.
- **App repos.** A repo is a folder of bundles pushed to git. `kelso repo add` makes every app in it a `kelso start` away.

The full list of what a manifest can say is in the [manifest](docs/manifest.md) docs.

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

The [demo apps](demo-apps) are small ones that each show off a feature, one readable file apiece. Writing your own takes a few minutes: see the [case study](docs/case_study.md).

## Getting Started
Kelso runs on Linux with systemd, on amd64 and arm64, and is tested on Ubuntu Server 26.04 and Raspberry Pi OS. It needs `git`, `docker` with the compose plugin, and `uv`, with your user in the `docker` group. Then:
```bash
uv tool install "git+https://github.com/nepthar/kelso@v1.0.1"
kelso init --yes
sudo reboot
```
`init --yes` sets kelso up in `~/kelso`, fetches its repo of apps, and runs `kelsod` as a systemd user service. For the web UI, choose its admin password and start it; it prints the address to open:
```bash
kelso config kelso-ui admin_pass=-   # asks for it, hidden
kelso start kelso-ui
```

The [install guide](docs/install.md) has the prerequisites for a fresh Ubuntu Server, why the reboot matters, a tour of the demo apps, and how to upgrade, uninstall, and move volumes onto other disks.

## Making your own app
Write a bundle, run it on your own machine with `kelso start --dev <path>`, which links the running app to your bundle folder so edits show as you make them, then put it on a box with `kelso deploy <path> <host>`. [Write an app, run it here, deploy it to a host](kelso/agent_help/write-app.md) walks through each step. It is written for agents, and is what `kelso agent-help write-app` prints, but it is the reference for people too.

## Why kelso?

- **Configure your system layout once, load any app**
Kelso places each app's data where you tell it. Apps describe "what" they need instead of "how" it's wired up.

- **Distributing apps you run yourself is hard today.**
Kelso makes it trivial to create and use app repositories. It's just a folder pushed to github, and the apps in it run on any properly configured install of kelso.

- **Running apps with docker compose by hand is time consuming.**
Once you start using docker compose to run your own apps, you end up managing each compose file individually. It's difficult to version control a folder of them properly. Each new app (except for super simple ones) has to be hand-configured and wired in to your system, with its secrets in `.env` files and its data in docker volumes you can't easily see into. I also personally hate .env files and never want to deal with them. **Kelso provides a simple mechanism to store/inspect secrets, application data, and logs. You configure it once, it wires every app automatically.**

- **Other solutions exist, but require you to be a sysadmin.**
Kelso is simple to reason about. It is mostly just a bunch of folders and text files.

- **Backing up containers SHOULD be trivial in 2026, but is not.**
Since kelso is designed for a single machine you own, it assumes that a few seconds of downtime is an acceptable price for a backup you can actually trust. `kelso backup run <app>` stops the app, backs up its volumes, configuration and loaded copy together, and starts it again if it was running — so what you get back is a coherent point in time rather than a copy of files that were being written to. Restoring is the same trade in reverse.

There are GUI options like Portainer and Dockge that help manage containers and stacks, but they basically wrap the problems above in a shiny UI rather than solve them.

## Why NOT kelso?
You may not want to use kelso if:

- You regularly run complicated, redundant container deployments that failover, have more than ~25 concurrent users, or have serious compute requirements.

- You are self-hosting to learn how to use specific technologies like Kubernetes

## See Also

- [Installing kelso](docs/install.md): prerequisites, upgrading, uninstalling, volume locations
- The anatomy of a kelso app [manifest](docs/manifest.md)
- [Volumes](docs/volumes.md): the kinds, and which are backed up
- [Security](docs/security.md): what kelso promises, and what it does not
- A [case study](docs/case_study.md): building one from scratch
- [Writing an app](kelso/agent_help/write-app.md): the dev workflow, from bundle to `kelso start --dev` to `kelso deploy`
- [Fitting an app to a gateway's sign-in](kelso/agent_help/sign-in.md): `[sign_in]`, for apps that can trust a header
- [The sign-in protocol](docs/sign-in.md): the request and result a gateway and an app exchange
- Our current [roadmap](docs/roadmap.md), with known issues and the todo list
- How the [test suite](docs/testing.md) is put together

## Contributing
Contributions are welcome under the Apache License 2.0; see [CONTRIBUTING.md](CONTRIBUTING.md) for the sign-off (DCO) and the checks to run before a PR.

## Why "Kelso"?
[Kelso](https://www.nps.gov/moja/learn/historyculture/kelso-depot.htm) was a small, unremarkable but important train stop in the Mojave desert. Like this app, it served a purpose with little to no fanfare.

## Philosophy & Bigger Picture
I want to enable more people to **run software like it's 1997**. Back in 1997, you bought a copy of Microsoft Word and MSFT had NO IDEA what crazy manifestos you were writing with it, because it was your copy running on hardware you controlled. You could pull the plug. You didn't lose access to your documents if you stopped paying a subscription. "I'm altering the deal, pray I don't alter it any further" was a fun line from Star Wars, not the *implication* of the latest "update" from Adobe Creative Cloud.
