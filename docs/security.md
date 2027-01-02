# Security: what kelso promises, and what it does not

What kelso protects, what it leaves to you, and what it cannot protect at
all. Where a fact is technical, the line after it says what it means for you.

## Kelso has full control of the machine

**Kelso can run any program as root and read every file on the kelso host.**
It needs your user to be in the `docker` group, and being able to start a
container is the same as being root: a container can be given the whole disk.
The same is true of every docker manager, such as Portainer or Dockge.

- **Anyone who can log in as your user owns the machine.** Kelso has one
  operator and no roles, and does not protect the kelso host from the account
  that runs it.
- **kelsod's admin socket is full control of kelso.** Anything that can open
  it can start, stop, restore or delete any app. Only your user can open it.
- **kelso-ui has that same control.** It is the one app that should be given
  the admin socket. Its admin password is all that stands between your network
  and everything kelso can do, so choose a real one. It serves HTTPS with a
  certificate it made (hence the browser's first warning), so the password
  never crosses your network in the clear. It runs in `restrict`, reaching
  only kelsod and `pythonhosted.org` for its packages, so a flaw in it does not
  reach the rest of your network or the internet directly. On Docker Desktop
  it reaches kelsod over TCP and has to be `open`.
- **kelsod asks apps for their icons.** It asks an app only on that app's own
  host port, follows a redirect or an icon link only to that same port, and
  keeps an answer only if it is an image under 256 KB, until the app is next
  loaded. kelso-ui and kelso-gw serve the icon so a browser will not run
  anything in it.
- **An agent you let run `kelso` has what you have.** An agent never needs to
  see a secret, and kelso refuses to load an app that asks for something
  dangerous until a person says yes. Those are guard rails for an honest
  agent, not a cage.

## An app is code you chose to run

Kelso does not review apps; a repo is only a folder someone pushed to git.
Kelso shows you what an app asks for before it loads.

- **The access card.** Before an app loads, kelso lists what it will be able
  to reach: its network mode, folders of yours it wants, sockets, and docker
  options kelso does not check. Read it. `kelso status <app> --all` shows it
  again.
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
  These need docker 28 or newer. Some apps misbehave when confined; see
  [the manifest reference](manifest.md).
- **Apps are kept apart, as far as docker keeps them apart.** Each app has its
  own private network and its own folders. That is docker's isolation and no
  more. Most containers run as root inside, and a flaw in docker or the kernel
  is a flaw in the wall.

## Your network can reach your apps directly

**Kelso does not protect your apps from other devices on your network.**
People most often assume it does.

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

Kelso does not try to guard you from a hostile device on your own network,
such as a compromised camera or a guest's laptop. The tools for that are
outside kelso: a firewall on the kelso host (below), or a separate network for
devices you do not trust.

### Closing the app ports

These rules make the kelso host drop connections from your network to the
ports kelso assigns; the gateway on the same host still reaches them. Replace
`eth0` with the adapter your network is on, and `41000:41999` if you changed
`port_base` in `config.toml` (kelso assigns 1000 ports from it).

```bash
sudo iptables -I DOCKER-USER -i eth0 -p tcp -m conntrack --ctorigdstport 41000:41999 --ctdir ORIGINAL -j DROP
sudo iptables -I DOCKER-USER -i eth0 -p udp -m conntrack --ctorigdstport 41000:41999 --ctdir ORIGINAL -j DROP
```

What to know before relying on it:

- **`ufw` will not do this.** Docker publishes ports ahead of `ufw`'s rules,
  so a `ufw deny` on an app's port has no effect. `DOCKER-USER` is docker's
  chain for your own rules.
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

- **kelso-gw has not had a security review.** Turn on Internet access and
  forward ports 80 and 443 (or connect a relay/tunnel) at your own risk. Its README lists
  [what is still to be done](../apps/net.klso.kelso-gw.klso/README.md#before-you-put-it-on-the-internet).
- **A new route is open at home and closed to the internet.** A route that is
  not marked `admin` starts with one grant: Anyone, Local, Normal. Normal
  leaves sign-in to the app, so an app with none is open to everyone on your
  network until you remove that grant. An `admin` route, or one you add by
  hand, starts with no grant, and no one gets in.
- **The gateway serves no app to the internet until you say so.** Internet
  access starts off on a fresh gateway. Turn it on under Status and add an
  Internet or Any network grant for each hostname you want to expose; every
  grant change previews who gains or loses access before you save it. While
  Internet is off or no route has an Internet grant, direct internet visitors
  get `403` for every name, the sign-in host included. Anyone with Normal there means every page of that hostname is as
  safe as the app's own sign-in. App only opens the paths the app declares,
  and the rest to a client carrying a token the app vouches for.
- **Every request to an app passes through the gateway service.** It sees the
  requests' headers, cookies included, though it keeps none of them, except,
  for a client an app vouched for, its address and the first word of its
  User-Agent, in memory for an hour. If it is down, the frontend answers `502`
  rather than passing the request on, from the LAN as well.
- **The gateway decides the LAN from the connection.** Its frontend decides,
  and a visitor cannot claim it. A private address with no front proxy's
  headers is the LAN; [the sign-in
  protocol](sign-in.md#the-lan-and-the-internet) lists the rule. The address
  of the gateway's own Docker network never counts, so a connection Docker's
  userland proxy or a forwarder on the host carries is from the internet. On
  Docker Desktop that is every visitor. One thing it cannot see: a front proxy
  on your network that adds none of those headers, such as one passing TCP
  straight through, makes every visitor look like the LAN. On a live Linux
  host, LAN visitors arrived with their own addresses, and a tunnel
  connector on the host arrived from the Docker network's address and
  counted as the internet. A forwarded port has not been checked.
- **An app's `open_paths` and `login_paths` skip the gateway's sign-in.** Its
  bundle lists them in `[sign_in.<route>]`, for API clients, `/.well-known/` files and
  the app's own login, and the app's access card shows them before it loads.
  Anyone on the LAN reaches those paths, and the internet too once you turn
  on "open and login paths too" for the app, with no cookies and no account
  headers, so the app must check those requests itself, such as by a token in
  `Authorization`. The gateway counts requests to login paths per address and
  refuses past the limit, but cannot tell a wrong password from a right one;
  visitors behind one address (such as a household router or an unconfigured
  tunnel) share its limit, while a [source](../apps/net.klso.kelso-gw.klso/README.md#sources)
  is trusted to supply each visitor's address. Many
  addresses together trip the app's lockdown instead. An app login endpoint listed in `open_paths` instead has no limit
  at all. Paths are matched in lower case, so on an app that tells `/API`
  from `/api`, opening `/api` opens both. The gateway refuses a path the app
  might read as another, such as `/api/../admin` or `/api/logi%6E`, with
  `400` for everyone; an app with its sign-in off and
  no login paths skips the gateway service and that check. The gateway's
  Apps page lists these paths under each hostname’s **Route details**. Details are in
  [the sign-in protocol](sign-in.md#paths-kelso-gw-leaves-open).
- **An app's own token gets a client past the gateway's sign-in, where the
  bundle has a `check`.** A request carrying one in a header or parameter the
  bundle names passes once the app's check path has said it is real, and for
  five minutes after without asking again. The gateway then relies on the app
  to refuse a token it has since revoked. Anyone who reaches the app, from
  the internet too once its Internet switch is on, can make the gateway ask
  the app about a token they made up: 20 a minute per address, with login
  paths, and the app's lockdown past that.
- **Guessing from the internet ends in a lockdown, not a fight.** 300 possible
  guesses in ten minutes, at most 20 of them from one network (a `/24`, or a
  `/56` for IPv6), close the app, or domain account sign-in, to the internet for 5
  minutes. Anyone with enough networks can keep it closed, and real visitors from
  the internet with it; the LAN is never locked down, and the gateway's Status
  page lifts a lockdown. An address refused 250 times in a minute is turned away
  for a minute, with everyone behind it.
- **Domain accounts start with password-only sign-in.** Anyone with the
  password can sign in and set up the first authenticator from either
  network. Once set up, new internet sign-ins require a TOTP code after
  the password. Local sign-in needs only the password.
  Replacing an authenticator requires local access, the password and a
  code from the new authenticator. Existing sessions keep working
  wherever grants allow. The gateway encrypts authenticator keys in its
  database with the `totp_key` secret.
- **The gateway will not stay up through a flood aimed at it.** It is meant to
  shrug off the scanning every public address gets. For more than that, put a
  service such as Cloudflare in front, or keep the ports closed and use a VPN.
- **Both gateway containers run without root.** Read-only, with no
  capabilities, as uid 65534, so a flaw in the frontend or the gateway service can
  write only the gateway's own volumes. The gateway service can still open
  kelso's sign-in socket, and so start a sign-in to any app as any of its
  accounts.
- **The gateway holds a token for your domain's DNS.** Give it one limited to
  the one zone, so that losing it costs you one domain's records and not your
  whole account. kelso-gw's README says
  [what to create](../apps/net.klso.kelso-gw.klso/README.md#a-dns-token-for-one-zone).

## Secrets

- **Secrets are encrypted on disk,** and decrypted only to hand them to the
  app's containers.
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

Kelso has no telemetry and no account, and sends nothing about you or your
apps to anyone. It reaches out only to:

- the git repos you added, to fetch bundles;
- the registries your apps' images come from, to pull them and to see whether
  a newer one exists;
- the gateway providers you configured, such as Cloudflare, to publish routes.

What your apps send is up to them. `watch` mode shows you.

## Reporting a problem

If you find a way around something this page promises, contact me:
jordan@parker.sh.
