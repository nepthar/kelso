# Security: what kelso promises, and what it does not

Kelso runs apps on a machine you own, for you and the people you let in. This
page says plainly what kelso protects, what it leaves to you, and what it has
no way to protect at all. Where a fact is technical, the line after it says
what it means for you.

If something here surprises you, that is the page working. Nothing below is
hidden elsewhere in smaller print.

## Kelso has full control of the machine

**Kelso can run any program as root and read every file on the kelso host.**
It needs your user to be in the `docker` group, and being able to start a
container is the same as being root: a container can be given the whole disk.
This is true of every tool that manages docker for you, such as Portainer or
Dockge. It is not special to kelso, but it is rarely said.

What follows from it:

- **Anyone who can log in as your user owns the machine.** Kelso has one
  operator and no roles. It does not try to protect the kelso host from the
  account that runs it.
- **kelsod's admin socket is full control of kelso.** Anything that can open
  it can start, stop, restore or delete any app. Only your user can open it.
- **kelso-ui has that same control.** It is the one app that should be given
  the admin socket. Its admin password is what stands between your network and
  everything kelso can do, so choose a real one. It serves HTTPS itself, so
  the password never crosses your network in the clear; the certificate is one
  it made, which is why your browser warns the first time.
  It runs in `restrict`, reaching kelsod and `pythonhosted.org` for its
  packages and nothing else, so a flaw in it does not reach the rest of
  your network or the internet directly. On Docker Desktop it reaches kelsod
  over TCP and has to be `open`.
- **kelsod asks apps for their icons.** It asks an app only on that app's own
  host port, follows a redirect or an icon link only to that same port, and
  keeps an answer only if it is an image under 256 KB, until the app is next
  loaded. kelso-ui and kelso-gw serve the icon so a browser will not run
  anything in it.
- **An agent you let run `kelso` has what you have.** Kelso is written so an
  agent never needs to see a secret, and it refuses to load an app that asks
  for something dangerous until a person says yes. Those are guard rails for
  an honest agent, not a cage.

## An app is code you chose to run

Kelso does not review apps, and a repo is only a folder someone pushed to git.
What kelso does is show you what an app asks for before it loads.

- **The access card.** Before an app loads, kelso lists what it will be able
  to reach: its network mode, folders of yours it wants, sockets, and docker
  options kelso does not check. Read it. `kelso status <app> --all` shows it
  again later.
- **Dangerous items need your yes.** The docker socket, kelsod's own sockets,
  the host's network, and unchecked docker options are marked `[DANGER]`, and
  the app does not load until you accept them. An app with the docker socket
  has the same control of the machine that kelso has.
- **`open` means open.** An app in `open` network mode can reach anything on
  the internet and anything on your network, and kelso keeps no record of it.
  Most apps today are `open`.
- **You can confine an app.** `kelso config <app> network.mode=restrict` lets
  it reach only the destinations its manifest lists. `ask` holds anything
  unlisted until you decide, and `watch` allows everything and logs each host.
  These need docker 27 or newer. Some apps misbehave when confined; see
  [the manifest reference](manifest.md).
- **Apps are kept apart, as far as docker keeps them apart.** Each app has its
  own private network and its own folders. That is docker's isolation and no
  more. Most containers run as root inside, and a flaw in docker or the kernel
  is a flaw in the wall.

## Your network can reach your apps directly

**Kelso does not protect your apps from other devices on your network.** This
is the one people most often assume, so it is worth being exact.

- **Every route is also an address and a port.** An app with a route is
  published on the kelso host's address, such as `http://10.0.0.5:41001`.
  Anything on your network can open that, whether or not a gateway sits in
  front of the app.
- **The gateway is a front door, not a wall.** kelso-gw decides who gets in
  through the names it serves. It does nothing about the address and port
  behind it. A visitor on your network who knows the port walks around it.
- **A port in `[ports]` is published on every address the host has.** Routes
  are published only on `route_address`. An app's metrics port is published
  only to the host itself.
- **Traffic to an address and port is usually plain HTTP.** So is traffic
  between the gateway and the app. Anyone who can watch your network can read
  it.

Kelso cannot honestly claim to guard you from a hostile device on your own
network, such as a compromised camera or a guest's laptop, and it does not
try. If that worries you, the tools are outside kelso: a firewall on the kelso
host (below), or a separate network for devices you do not trust.

### Closing the app ports

This makes the kelso host drop connections from your network to the ports
kelso assigns, while the gateway on the same host still reaches them. Replace
`eth0` with the adapter your network is on, and `41000:41999` if you changed
`port_base` in `config.toml` (kelso assigns 1000 ports from it).

```bash
sudo iptables -I DOCKER-USER -i eth0 -p tcp -m conntrack --ctorigdstport 41000:41999 --ctdir ORIGINAL -j DROP
```

```bash
sudo iptables -I DOCKER-USER -i eth0 -p udp -m conntrack --ctorigdstport 41000:41999 --ctdir ORIGINAL -j DROP
```

What to know before relying on it:

- **`ufw` will not do this.** Docker publishes ports ahead of `ufw`'s rules,
  so a `ufw deny` on an app's port has no effect. `DOCKER-USER` is the place
  docker leaves for rules of your own.
- **It lasts until the next reboot.** Save it the way your system saves
  firewall rules; on Ubuntu that is the `iptables-persistent` package.
- **It covers only the ports kelso assigned.** An app that pins a port of its
  own, as Jellyfin does with 8096, is outside the range and needs its own
  rule. `kelso status <app>` shows each app's ports.
- **It closes them to every other machine,** including a gateway or reverse
  proxy that runs on a different one. To let one through, add an `ACCEPT` rule
  for its address above these.
- **kelso-ui's own port is in the range too.** Reach it through the gateway,
  or leave its port out.

Checked on Ubuntu Server with docker's default iptables setup: the app's
address and port stopped answering from another machine, and the same app
still answered through kelso-gw on that host.

## Putting an app on the internet

- **kelso-gw has not had a security review.** Forward ports 80 and 443 to it
  at your own risk. Its README lists
  [what is still to be done](../apps/net.klso.kelso-gw.klso/README.md#before-you-put-it-on-the-internet).
- **A new route has no sign-in until you turn one on.** Giving an app a route
  on the gateway publishes it. Turn on the gateway's sign-in for the app, or
  be sure the app's own login is enough.
- **An app's `open_paths` skip the gateway's sign-in.** Its bundle lists them
  in `[sign_in]`, for API clients and `/.well-known/` files, and the app's
  access card shows them before it loads. Anyone who reaches the gateway
  reaches those paths. A visitor without a gateway sign-in arrives there
  with no cookies and no account headers, so the app must check those
  requests itself, such as by a token in `Authorization`. An open path that
  holds the app's own login endpoint puts that login on the internet without
  the gateway's throttling of wrong guesses. The gateway's Routes page lists
  open paths for each app.
- **A domain account is a password and nothing else.** There is no second
  factor. Someone who learns the password is in.
- **The gateway will not stay up through a flood aimed at it.** It is meant to
  shrug off the scanning every public address gets. For more than that, put a
  service such as Cloudflare in front, or keep the ports closed and use a VPN.
- **The gateway holds a token for your domain's DNS.** Give it one limited to
  the one zone, so that losing it costs you one domain's records and not your
  whole account.

## Secrets

- **Secrets are encrypted on disk.** An app's secrets are stored encrypted and
  decrypted only to hand them to its containers.
- **The key is on the same machine.** It is a file only your user can read,
  made from your recovery phrase. Encryption protects a copied folder, a
  leaked repo or a stolen backup. It does not protect against someone who is
  already on the kelso host as you, or as root.
- **A running app can read its own secrets,** because it needs them. Someone
  who can run `docker inspect` can read them too.
- **Kelso never takes a secret on a command line,** so none ends up in your
  shell history or a process list. You type it at a prompt or in kelso-ui.

## Backups

- **Backups are encrypted, and only your recovery phrase opens them.**
  Whoever holds a copy of `backups/` holds nothing readable without it.
- **Lose the recovery phrase and the backups are gone.** Kelso keeps no other
  copy and nobody can reset it. Write it down somewhere that is not the kelso
  host. `kelso secret recovery-phrase` shows it.
- **A backup on the same disk is not a backup against that disk failing.**
  `backups/` is meant to be linked to another disk; see
  [installing kelso](install.md).
- **`bulk` volumes are not backed up unless you turn it on.** See
  [volumes](volumes.md) for exactly what is included.

## Updates

- **Kelso does not update your apps on its own.** An app runs the image its
  bundle names until you run `kelso update`. A security fix upstream reaches
  you only when the bundle is updated and you apply it.
- **Kelso does not update itself, docker, or the operating system.** Those are
  yours to keep current.

## What leaves your machine

Kelso sends nothing about you or your apps to anyone. It has no telemetry and
no account. It reaches out only to:

- the git repos you added, to fetch bundles;
- the registries your apps' images come from, to pull them and to see whether
  a newer one exists;
- the gateway providers you configured, such as Cloudflare, to publish routes.

What your apps send is up to them. `watch` mode shows you.

## Reporting a problem

If you find a way around something this page promises, contact me:
jordan@parker.sh.
