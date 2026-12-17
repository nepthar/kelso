# Kelso Gateway (kelso-gw)

One HTTPS proxy for every app's routes, on ports 80 and 443, that can ask
visitors to sign in before they reach an app. A kelso gateway provider
(`kind = "kelso_gw"`): assign an app's route to it and the app answers at
`https://<name>.<domain>`, with one wildcard certificate from Let's Encrypt by
DNS-01.

Two containers, and a one-shot. `proxy` is the frontend, a small Go program
in `fe/`: it holds the certificates, tells the LAN from the internet, and
passes requests on to apps. Before it starts, `build` compiles `fe/` into the
`fe_bin` volume, or exits at once if the program there was compiled from the
same source, for the same machine, with the same Go. So the first start, and
the first after an update that changes `fe/`, needs the internet and takes
longer, most of all on a Raspberry Pi. `main` is the
gateway service in `gw/`: it receives routes from kelso over its admin API,
sends the frontend every route, serves the sign-in host and the admin page,
and tells the frontend whether a request may go through to apps behind
sign-in. Its state is one SQLite database, `gateway.db`, in the `data`
volume. The two trust each other by `link_key`, which kelso makes.

## Set it up

DNS-01 proves you control the domain by writing a DNS record, so no port has
to be open to the internet and the domain can be one you use only on your own
network. The certificate covers `<domain>` and `*.<domain>`. The domain's DNS
must be hosted at Cloudflare, the only provider kelso-gw knows.

```bash
kelso load kelso-gw
kelso config kelso-gw --edit     # domain, acme_email, dns_provider, dns_api_token, admin_password
kelso start kelso-gw
kelso route add-provider home --kind kelso_gw   # domain: yours
kelso config <app> route.main=home
kelso restart <app>
```

The app is now at `https://<its subdomain>.<domain>`, behind its auth
gateway: no one gets in until you grant it to a domain
account on the admin page, or turn its auth gateway off. An app routed here
before the auth gateway was on by default keeps it off.

kelso-gw's access card shows two DANGER items. `kelso.sign_in` lets it ask
kelsod to start app sign-ins for apps whose bundle declares
`[sign_in.<route>]`. `kelso.app` lets it read recorded metrics and app icons.
It never holds the admin socket.

On Docker Desktop a socket cannot be mounted into a container. Set
`sign_in_port = 9801` under `[kelsod]` in `config.toml`, restart kelsod, and
`kelso config kelso-gw sign_in_api_address=host.docker.internal:9801`.
Every visitor there arrives from Docker's own address, so every visitor,
yours included, is from the internet: turn on Direct internet under Settings,
and each app's Internet switch on Routes.

The admin page can also route to something kelso does not run, such as
another machine: a name, an address, a port and http or https. Over https the
destination's certificate is not checked. A name may be nested, such as
`tv.media`; kelso-gw gets a `*.media.<domain>` certificate for it.

### A DNS token for one zone

`dns_api_token` is a Cloudflare API token. The frontend uses it to look up the
zone's id and to write a `_acme-challenge` TXT record whenever it gets or
renews the certificate, about every 60 days. Make one that reaches only the
zone holding `<domain>`: for `apps.example.com` that is `example.com`, so the
token can change every record in `example.com`.

In Cloudflare's dashboard, under My Profile, API Tokens, Create Token, start
from the "Edit zone DNS" template or from scratch, and give it:

- **Permissions:** Zone, Zone, Read; and Zone, DNS, Edit. Nothing else.
- **Zone Resources:** Include, Specific zone, the one zone.
- **Client IP Address Filtering:** optional. Your home address, if it does
  not change.
- **TTL:** none, or remember to make a new token before it ends: renewals
  fail without one.

Cloudflare shows the token once. Paste it into `kelso config kelso-gw
--edit`. kelso-gw has not yet been tried with a token limited to a single
zone. If the certificate fails, the Status page and `kelso logs kelso-gw`
say why.

### Your own network

To use the domain on your own network, point `<domain>` and `*.<domain>` at
the kelso host's LAN address, in public DNS or your network's own DNS (see
[split DNS](#at-home-dns-picks-the-way-in)). Some routers refuse public names
that resolve to private addresses ("DNS rebinding protection"); their DNS
settings have an exception list for that.

## A link everyone at home can open

Use the DNS and certificate setup above even if you only serve the LAN.
On Routes, leave **Internet** off. New apps start with **Auth gateway**
on. For a shared page anyone at home can open, turn **Auth gateway** off
for that app. An app can still ask for its own login.

Try the HTTPS name from a second device on your network. Check that the
certificate is accepted and that you reach the page you intended. These
settings apply to this gateway. The app's own host port and any other
gateway provider are separate ways to reach it.

## The LAN and the internet

The frontend sorts every request by how it arrived, never by what it claims.
A request is from the LAN when it came straight from a private, loopback or
link-local address that is not the Docker network's own gateway, and carries
no header a proxy adds (`X-Forwarded-For`, `X-Real-IP`, `Forwarded`, `Via`,
`CF-Connecting-IP`, `CF-Ray`, `CDN-Loop` or `True-Client-IP`, in any
spelling). Anything else is the internet. [The sign-in
protocol](../../docs/sign-in.md#the-lan-and-the-internet) has the details.

**Direct internet**, under Settings, is off at first. Off, a visitor from the
internet who connects straight to this host's ports 80 and 443, as through a
forwarded router port, gets a page saying the gateway serves only its own
network this way, sign-in host included. On, each app's Internet switch
decides. On Docker Desktop every visitor looks like this.

### Through a Bouncer relay

A relay is a small public machine, such as a cheap VPS, that passes visitors
to this gateway through a tunnel the gateway dials out. No port is opened at
home, it works behind CGNAT, and HTTPS still ends here: the relay sees names,
addresses and how much traffic, never what is in it.

We recommend a dedicated VPS with **512 MiB of RAM** for the default
512 simultaneous visitor connections. See [Bouncer's memory measurements](../../bouncer/README.md#relay-memory-and-capacity)
before raising the limit.

1. On Settings, under Relay, open "Set up the relay machine" and run the
   command it shows on the public machine, which needs Docker. The command holds
   a key this gateway made: the relay takes only a gateway that has it, and the
   gateway only a relay that has it. Allow TCP 80, TCP 443 and UDP 43010 in the
   machine's firewall. [Bouncer's
   README](../../bouncer/README.md#running-the-relay) shows how to run it without
   Docker.
2. Enter the gateway domain there and Save. On each connection the gateway
   looks up `_bouncer-check.<domain>` through the public DNS servers it uses
   for CAA and connects on UDP 43010. To dial a specific machine
   instead, enter `host:port` (for example, `203.0.113.7:43010`).
   To share 10 Mbps per visitor in each direction on a 20 Mbps uplink, append
   `-mbps-per-address 10` to the relay command. The default is unlimited.
3. Add the CAA record Settings then shows to the domain's DNS, and remove any
   other. Whoever controls the machine public DNS points at could otherwise
   get a certificate for your names; with the record, only this gateway's ACME
   account can. In Cloudflare's DNS form, enter the domain as Name, pick
   `Only allow specific hostnames` (`issue`), and paste the text inside the
   quotes, without them, as CA domain name. The gateway never writes this
   record, only shows it, and offers the relay no name until it is in place.
   Until then it checks every minute, and afterwards every hour.
4. In Cloudflare, under SSL/TLS, Edge Certificates, turn **Universal SSL** off
   for the domain. While it is on, Cloudflare answers with CAA records of its
   own beside yours, and every name is refused.
5. Point public DNS at the relay: `*.<domain>` as an A record, and AAAA if it
   has IPv6, both "DNS only", not proxied. Keep [your own network's
   DNS](#at-home-dns-picks-the-way-in) answering with this host's address.
6. On Routes, turn on **Internet** for each app to publish. Nothing is offered
   to the relay before that.

**New key** replaces the key, for instance if the command was seen by someone it
should not have been. Run the new command on the relay machine after it: until
then the two refuse each other and no visitor gets through. The key alone
publishes nothing: the relay also asks for a certificate for each name.

Settings summarizes certificates, CAA and the relay for the domain. Only
names that need attention appear underneath, each with a reason. Turning
an app's Internet switch off
withdraws its name and ends the connections it has open from the internet.

A visitor through a relay is always from the internet, whatever address the
relay reports. An address of a private network is passed to apps as
`192.0.0.8`, which belongs to no one, so an app that trusts its own network
does not trust a relay's word for it.

### Through a Cloudflare Tunnel

New web gateway, on Settings, makes a name that identifies your tunnel, and
shows what to type into Cloudflare: the service, and an **Origin Server Name**
under the tunnel's TLS settings. Give the tunnel a public hostname for each app
with its Internet switch on, and one for the sign-in host. Connecting it
publishes nothing by itself. Treat the Origin Server Name as a secret: a
visitor who knows it can claim any address from the internet, never the LAN.
After connecting it, open an app through Cloudflare and check **Live** on the
admin page: the request should show `internet, web gateway` with the visitor's
own address (especially if Direct internet is on, where a missing Origin Server
Name otherwise falls through as a direct connection).

Cloudflare ends HTTPS on this path, so it can read what passes through. Its
proxied names need certificates from Cloudflare's own CAs, which the relay's
CAA record forbids, so one domain can use a relay or a Cloudflare Tunnel, not
both.

## At home, DNS picks the way in

A device at home goes wherever DNS sends it. If public DNS points the
domain's names somewhere other than the kelso host, such as a relay or a web
gateway, a phone at home follows it out and back, counts as a visitor
from the internet, and loses the app when the home's internet connection is
down. With split DNS, your network's own resolver answers with the kelso
host's LAN address instead, so devices at home connect straight to it and
count as the LAN, while the rest of the world keeps the public answer. Kelso
runs no DNS server; use your router's or AdGuard Home.

- **A router** with local DNS records (often "host overrides", "local DNS" or
  "static DNS"): add `<domain>` and a wildcard for `*.<domain>`, both to the
  kelso host's LAN address. Where it takes dnsmasq options, as OpenWrt does,
  `address=/apps.example.com/192.168.1.10` covers the name and every name
  under it.
- **AdGuard Home**: under Filters, DNS rewrites, add `apps.example.com` and
  `*.apps.example.com`, each answering `192.168.1.10`. Point the router's
  DHCP at AdGuard Home as the network's DNS server, so every device asks it.

Check from a phone on Wi-Fi: the admin page's Live lists its requests from
its LAN address. A device or browser set to its own encrypted DNS skips your
resolver and takes the public way.

## The admin page

The gateway's `main` route, on HTTPS with a self-signed certificate made at
first start and kept in the `admin_cert` temp volume, so the browser's warning
exception lasts until that volume is cleared. It answers before the domain's
certificate arrives, and when getting one fails. It asks for `admin_password`
(`kelso config kelso-gw --edit`). It answers only a request that came in
through its own port, and never one that came in on port 443, even through a
route whose address is the gateway itself. A
sign-in lasts 12 hours of use; restarting
kelso-gw signs everyone out, so a changed password takes effect.

The sidebar's Light or Dark button sets the theme for every page the gateway
draws, the sign-in host's too.

Six pages:

- **Status**: requests, errors, failed sign-ins and lockouts in the last hour
  and day; the top addresses by requests and the latest failed sign-ins; 24
  hours of history from kelso; every route, the certificates and their
  state and issuers, every visitor session (with a button to end it), and the
  clients an app vouched for by its `check` in the last hour.
- **Live**: the last 100 requests through the frontend, and the rule that
  blocked any of them. Clicking one from the internet opens the block dialog
  with its address and path ticked. All, Allowed and Denied filter them.
  Denied means the gateway turned the request away, or the app answered `401`,
  `403`, `421` or `429`. The frontend keeps the last 1000 of each kind, so a busy
  app does not push out the requests that led to a ban or lockdown.
- **Rules**: each rule as one sentence, until when, how much it blocked, and
  End; then the recently ended, with who ended them. A rule blocks matching requests from the internet with
  `403`, for an hour unless you choose 24 hours, 7 days or until ended. It
  never applies to a visitor on the LAN or to this admin page. Its conditions
  are addresses or ranges, hosts, methods, a path or path prefix, and text in
  the user agent; all given must hold. An IPv6 address stands for its whole
  `/64`, since one visitor can usually pick any address in it; write `/128`
  after it to block it alone. A path is compared as an app reads it:
  decoded, with `.` and `..` resolved, in any case. The dialog shows what the
  rule would have matched among the frontend's last 1000 requests before Block
  works. The gateway enforces every rule itself. Rules of only addresses and
  hosts also go to the relay, as many as it has room for, so that those
  connections are dropped before they reach home. The count adds both: requests
  blocked here and connections the relay dropped, which it reports every few
  seconds. Where Docker's port mapping
  shows every direct visitor as the container's gateway, the LAN cannot be
  told from the internet, and no rule applies to direct visitors; Live shows
  them as "LAN or internet".
- **Routes**: every app routed here, with its icon (for an app on this host),
  its auth gateway and Internet switches, and who made its route: `kelso`,
  `Added here` (added on this page), or a token's name. Any route can be removed;
  kelso puts its own back the next time the app is loaded or restarted.
  Turning an app's auth gateway off signs out its visitors. An app's open and
  login paths (its bundle's `[sign_in.<route>] open_paths` and `login_paths`)
  are counted under its switch, with the paths in a tooltip: requests there
  skip sign-in, and requests to login paths are counted. Where a route's bundle has a `check`, a request
  carrying the app's own token also skips sign-in once the app has said the
  token is real; each token the app refuses is counted like a login path request. Paths are matched in lower case. A path the app might
  read as another, such as `/api/../admin` or `/api/logi%6E`, is refused with
  `400` whoever asks, except on an app with its sign-in off, on the internet
  and with no login paths, which skips the gateway service. Pause stops anyone reaching an app until you resume it,
  and visitors see that it is paused. Pausing an app and turning its auth gateway
  on each end the connections it has open.
- **Internet**, on Routes: off, the default, a visitor from the internet is
  refused before any sign-in page. On, a request carrying a token the app
  accepts on its `check` passes from the internet as from the LAN. For an app
  with its auth gateway on and open or login paths, a second switch, "open and
  login paths too", decides whether the internet gets them or meets the sign-in
  there. A visitor from the LAN always gets them. [The sign-in protocol](../../docs/sign-in.md#the-lan-and-the-internet)
  says how a request is sorted. An app served to the internet before this
  switch existed is not served there until you turn it on.
- **Domain accounts**: every one, with deactivate and delete. A
  deactivated one is signed out everywhere and cannot sign in; its grants are
  kept. An account's own page has its owner, a button that makes a new
  password and shows it once, and its grants. A new domain account's first
  password is made the same way.
- **Settings**: the welcome message, how long a visitor stays signed in, when
  a lockdown starts and how long it and a ban last, tokens, the Direct internet
  switch, the relay and its CAA record, web gateways, and the ACME account the
  certificates are issued to.

kelso collects the gateway's counts from `http://<main>:8002/metrics`. The
Status page graphs the last 24 hours of them: requests, sign-in attempts, and
throttled requests by app, meaning every `429` the gateway answers itself, with
an app left out until it has been throttled. Each address's requests by hour,
and every sign-in attempt, stay in `gateway.db` for 30 days.

A token lets a program use the gateway's API under `/api` with
`Authorization: Bearer <key>`. The key is shown once, when the token is made,
with what it may do: add and remove routes, see live requests and rules, or
see them and add and end rules. The `kelso` token may do all three; `kelso
gateway` on this host uses it (`kelso agent-help gateway`). A token changes only
routes it made. Deleting a token stops it working; its routes and rules stay.

A token's address says where its apps are:

- **this host**: the token named `kelso`, which is kelso-gw's `api_token`
  config and what this host's kelso uses. Its apps go by their app ids.
- **another kelso host**, as `host` or `user@host`. The gateway asks kelsod to
  reach it over ssh before the token is made, and says why when it cannot.
- **none**: a program that is not kelso.

An app routed by any token but `kelso` is named `<app id>@<token name>`, so two
hosts can route the same app id. Only a token with an address may set
`sign_in`, and its apps' sign-ins are asked for at that address.

On the other host, this gateway is a provider of kind `kelso_gw_remote`, with
this gateway's admin URL and the token, both shown when the token is made:

```bash
kelso route add-provider den --kind kelso_gw_remote
```

kelsod here reaches the other host as the user it runs as, with that user's
ssh key, which the other host must accept.

Each app's **auth gateway** switch, on for a new route:

- **off**: visitors pass straight to the app, and to its own sign-in if it
  has one.
- **on**: a visitor must sign in with a domain account granted the app.

A domain account is a username and password for the whole domain, with a
**grant** for each app it may open: "grant johnny access to jellyfin as
family". One domain account can be `steve` in one app and `family` in
another. A grant with no account lets the visitor through to the app's own
sign-in. Grants only matter where the auth gateway is on; a domain account
with no grant for such an app is told it is unauthorized. A grant with an
account signs in as it only in apps whose bundle has a `[sign_in.<route>]`
`kind`.

With kind `header` the gateway sends the app's headers on every request.
With kind `session` it asks the app's host to start an app session for
each browser it links to the app, gives the browser the result's cookies, and
writes its browser storage from `/.kelso/handoff` on the app's own host. When
that browser's sign-in ends (sign-out, ended session, changed grant,
auth gateway turned off, removed route), the gateway asks for the
app session to be ended, within a minute, and keeps asking until it is. A
visitor who signs out inside such an app sees the app's own login; opening
the app from the sign-in host signs them in again.

## What a visitor sees

A visitor to an app whose auth gateway is on is sent to `https://home.<domain>`,
signs in with a domain account, and lands in the app. A sign-in ends after
14 days without a visit. An app with no grant says that no one can sign in to it yet.

The sign-in host's front page shows:

- **Signed out**: "Welcome to `<domain>`" (changed under Settings) and the
  username and password form.
- **Signed in**: a card for each granted app. Settings,
  beside Sign out, has its name, email and password, and every browser it is
  signed in from.

A card opens the app's `main` route, or its only route. Its other routes are
small links under it, by route name. An app with several routes and no `main`
has only those. A route
whose `accounts` leaves out the visitor's app account is not shown, and a card
with no route left says to ask whoever runs the gateway. The gateway does not
know which routes are for admins, so every visitor with a grant sees them.

The sign-in host says "username" and "user" to visitors; everywhere else it is
a domain account.

Signing out there signs that browser out of every app on the domain.

**Per-address limits**, fixed in the code, slow one noisy client (an IPv6
address counts by its `/64`), each minute: 5 wrong
domain account passwords, 5 wrong admin passwords, and 20
requests to login paths and tokens an app's `check` refuses, together. While
an address is over a limit, even its right answer of that kind is refused; on
a login path or a check the answer is `429` with no body. Addresses are
counted in 4,096 bins for each kind, so some share one and are limited
together, and visitors behind one address share its limits. An address on the
LAN and the same address reported from the internet are counted apart.

Past those, three things close, each for its own kind of trouble:

| What happens | What closes, for 5 minutes |
| --- | --- |
| One address is denied over and over | That address, for every app |
| Many addresses are denied by one app | That app, or domain account sign-in |
| The relay is full and more keep coming | The relay, to new visitors |

The gateway does the first two. It counts each denied request from the internet
once. An address's first 20 in ten minutes count against the app they were for,
or against domain account sign-in. The rest, and any for a host no app serves,
count against the address alone. So one address cannot lock an app down. What a
rule blocks, and requests to an app already locked down, do not count. Every
request to a login path does, whatever the app answers.

A **ban** starts at 100 of an address's own in a minute. The gateway closes its
connections without an answer and does not record them on Live, and the relay
drops them before they reach home, for up to 512 banned addresses at once.
Everyone behind a banned address is out, such as a whole household. Through
Docker's port mapping, which hides a direct visitor's address, and from an
address on a private network, such as a proxy the gateway was not told of, no
one is banned. The Rules page lists bans, each with a Lift button.

A **lockdown** starts at 300 denied requests in ten minutes, so it takes at least
15 addresses. A locked-down
app is closed to the internet, signed-in visitors and vouched-for tokens
included. The gateway ends open internet requests, including websockets and
streams. New requests get `429` with a `Retry-After` and a page for browsers.
Bouncer gets a temporary filter for the app's names. When the filter applies,
the relay drops connections before they reach the gateway, so the browser
gets a failed connection instead of the page.

A domain account sign-in lockdown stays at the gateway and refuses domain
account sign-ins from the internet. The Routes page lists each lockdown with a
Lift button. Anyone who keeps sending failures from enough addresses keeps the
app closed to the internet.

The **relay** closes to new visitors when it is flooded, for every gateway that
uses it; [Bouncer's README](../../bouncer/README.md#when-the-relay-is-flooded)
says when. Streams already open carry on. Every admin page says so while it
lasts. It has no Lift button: wait, or restart the relay. What it turns away
never reaches the gateway, so Live does not show it. Visitors who come through a
web gateway or straight to this host are not affected.

The LAN is never banned or locked down, and nothing it sends counts. Restarting
the gateway lifts every ban and lockdown. Every attempt, ban and lockdown is one
line in `kelso logs kelso-gw`.
The 14 days, the lockdown's 300 and the 5 minutes are set under Settings.

Signing out or changing a grant affects the next
request. To end running websockets and streams too, pause the app.

## Before you put it on the internet

kelso-gw has not had a security review. Until the two lists below are done,
open it to the internet at your own risk, by any of the ways above: a domain
account signs in from the internet with a password alone. The goal:
a stranger can reach only the gateway's sign-in pages and the apps whose auth
gateway you turned off.

That is about who gets in, not staying up. The gateway should shrug off the
scans every public address gets and come back unharmed after a flood, but it
will not stay up through a flood aimed at it, least of all on a small
machine: apps, or the whole relay, close to the internet, and the LAN keeps
working. Anyone with enough addresses can cause that. If you need more, put a service such as Cloudflare in front of it,
or reach it only over a VPN.

### Design changes still to make

- **A second factor for domain accounts.** A password alone is the weakest
  part of signing in from the internet.
- **A way to get security updates.** The frontend is compiled with a Go image
  pinned by version, from modules pinned in `fe/go.sum`, and runs on an Alpine
  image pinned by version; nothing says when they need newer ones.

### Still to verify

- **The LAN and the internet:** that a Cloudflare Tunnel's requests carry
  its headers, and that a connection through Docker's userland proxy arrives
  from the network gateway the frontend reads from its default route.
- **Browser hardening:** HSTS and the usual response headers.

## Working on it

The gateway and kelso-ui share the Jinja setup, document, frame, centered
card, component macros, styles, icons, themes, fonts and scripts for
confirmation, polling and graphs. Edit the originals in `shared-ui/files/`
at the repo root, run `shared-ui/sync.py` and check both apps. The script
copies each file to the same path under `gw/` and kelso-ui's `ui/`.
Gateway pages load their own browser modules from `static/js/`.
`gw.css` holds only what the gateway adds.

Use `dev.sh`, which keeps the virtualenv out of `gw/`. Its `test` runs the
gateway service's tests, then the frontend's with Go:

```bash
apps/net.klso.kelso-gw.klso/dev.sh test
apps/net.klso.kelso-gw.klso/dev.sh preview visitor   # pages with made-up data, over plain http
apps/net.klso.kelso-gw.klso/dev.sh preview admin
apps/net.klso.kelso-gw.klso/dev.sh rig               # the whole gateway and a relay, to visit with curl
```
