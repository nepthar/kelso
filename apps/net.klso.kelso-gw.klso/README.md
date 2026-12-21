# Kelso Gateway (kelso-gw)

One HTTPS proxy for every app's routes, on ports 80 and 443, that can ask
visitors to sign in before they reach an app. A kelso gateway provider
(`kind = "kelso_gw"`): assign an app's route to it and the app answers at
`https://<name>.<domain>`, with a wildcard certificate for each of your
domains from Let's Encrypt by DNS-01.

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

DNS-01 proves you control a domain by writing a DNS record, so no port has
to be open to the internet and the domain can be one you use only on your own
network. The certificate covers `<domain>` and `*.<domain>`. The domain's DNS
must be hosted at Cloudflare, the only provider kelso-gw knows.

```bash
kelso load kelso-gw
kelso config kelso-gw --edit     # acme_email, dns_provider, admin_password
kelso start kelso-gw
```

The gateway starts with no domain and serves only its admin page. Open [it](#the-admin-page),
the app's `main` route, and on Settings choose **Add domain**:
the domain's name and [a Cloudflare token for its zone](#a-dns-token-for-one-zone).
The Domains card then shows its certificate arriving. Then tell kelso to send
routes there:

```bash
kelso route add-provider home --kind kelso_gw   # domain: the one you added
kelso config <app> route.main=home
kelso restart <app>
```

The app now answers at `https://<its subdomain>.<domain>`. A new hostname
under the sign-in domain starts with its auth gateway on and Internet off: no
one gets in until you grant it to a domain account on the admin page, or turn
its auth gateway off. A port the app publishes separately still has only the
app's own security.

kelso-gw's access card shows two DANGER items. `kelso.sign_in` lets it ask
kelsod to start app sign-ins for apps whose bundle declares
`[sign_in.<route>]`. `kelso.app` lets it read recorded metrics and app icons.
It never holds the admin socket.

On Docker Desktop a socket cannot be mounted into a container. Set
`sign_in_port = 9801` under `[kelsod]` in `config.toml`, restart kelsod, and
`kelso config kelso-gw sign_in_api_address=host.docker.internal:9801`.
Every visitor there arrives from Docker's own address, so every visitor,
yours included, is from the internet: turn on Direct internet under Settings,
and each route's Internet switch on Internet Routes.

The admin page can also route to something kelso does not run, such as
another machine: a name, an address, a port and http or https. Over https the
destination's certificate is not checked. A name may be nested, such as
`tv.media`; kelso-gw gets a `*.media.<domain>` certificate for it.

### Several domains

Add domain again for each further domain, each with its own token. Every
domain gets its own certificates, and a name under any of them can have
routes. For kelso's apps, add one gateway provider per domain, all to this
gateway: `kelso route add-provider journal --kind kelso_gw` with the second
domain, and assign routes to whichever you mean.

- **One domain provides sign-in.** The first you add, or the one chosen as
  **Sign-in domain** on Settings. Visitors sign in at `home.<that domain>`,
  and only names under it can have the auth gateway. A browser keeps a sign-in
  for one domain only, so the gateway cannot carry it to another.
- **Names under any other domain are open.** The gateway forwards their
  requests and shows them on Live, and that is all: anyone who can reach the
  name reaches the app. Local Routes says so in place of the Auth gateway
  switch. Such a route starts on your network only, like every route. Its
  **Internet** switch is then the one control the gateway has over it, so
  turn that on only for an app with a sign-in of its own, or none to need.
- **An app's `[sign_in.<route>]` does nothing there.** The gateway signs no
  one in to it and passes it no identity header. Its login paths still count
  toward a lockdown, and rules, lockdowns and the relay's filters work the
  same on every domain.
- **Changing the sign-in domain** signs every visitor out, takes the auth
  gateway from names under the old one and changes each web gateway's Origin
  Server Name. It is refused while a name has both Auth gateway and Internet
  on.
- **No change of domains opens a protected name to the internet.** A name
  kept with its Auth gateway on, and now outside the sign-in domain, is on
  your network only until you turn its Internet switch on again, which then
  says it has no sign-in.
- **A domain under another one**, such as `lab.example.com` beside
  `example.com`, takes the names under it: they get its certificate and
  token, and are outside the sign-in domain if the other one is it. It
  cannot be added while such a name is already routed under the other
  domain. Remove that route first, then add it under the new domain.
- **A domain is removed only when no route uses it.** Remove its routes first.
- **Upgrading from a gateway whose domain was in `kelso config`** is done by
  hand, and its routes start over. Update kelso on every host that sends this
  gateway routes, a `kelso_gw_remote` host included. Add the domain again
  with Add domain, before any other, so that it is the sign-in domain: its
  stored certificates are used. Restart each app so kelso sends its routes
  again, and add manual routes again. Each route's switches come back with
  its name.

### A DNS token for one zone

Each domain has a Cloudflare API token, entered with Add domain. The frontend
uses it to look up the zone's id and to write a `_acme-challenge` TXT record
whenever it gets or renews the certificate, about every 60 days. Make one that
reaches only the zone holding the domain: for `apps.example.com` that is
`example.com`, so the token can change every record in `example.com`.

The token is kept in `gateway.db`, in the gateway's `data` volume, as the relay
key is: not in kelso's encrypted config, so a backup of that volume holds it,
and whoever has the admin password can replace it but never read it back.
Entering a domain that is already there, with a new token, replaces its token.

In Cloudflare's dashboard, under My Profile, API Tokens, Create Token, start
from the "Edit zone DNS" template or from scratch, and give it:

- **Permissions:** Zone, Zone, Read; and Zone, DNS, Edit. Nothing else.
- **Zone Resources:** Include, Specific zone, the one zone.
- **Client IP Address Filtering:** optional. Your home address, if it does
  not change.
- **TTL:** none, or remember to make a new token before it ends: renewals
  fail without one.

Cloudflare shows the token once. Paste it into Add domain. If the certificate
fails, the Domains card on Settings and `kelso logs kelso-gw` say why.

### Your own network

To use a domain on your own network, point `<domain>` and `*.<domain>` at
the kelso host's LAN address, in public DNS or your network's own DNS (see
[split DNS](#at-home-dns-picks-the-way-in)). Some routers refuse public names
that resolve to private addresses ("DNS rebinding protection"); their DNS
settings have an exception list for that.

## A link everyone at home can open

Use the DNS and certificate setup above even if you only serve the LAN.
On Internet Routes, leave **Internet** off. New routes start with **Auth gateway**
on. For a shared page anyone at home can open, turn **Auth gateway** off
for that route on Local Routes. An app can still ask for its own login.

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
network this way, sign-in host included. On, each route's Internet switch
decides. On Docker Desktop every visitor looks like this.

### Through a Bouncer relay

A relay is a small public machine, such as a cheap VPS, that passes visitors
to this gateway through a tunnel the gateway dials out. No port is opened at
home, it works behind CGNAT, and HTTPS still ends here: the relay sees names,
addresses and how much traffic, never what is in it. Its port 80 only
redirects to HTTPS. While the relay is down, the household still reaches apps
directly, as long as your own network's DNS points at this host.

We recommend a dedicated VPS with **512 MiB of RAM** for the default
256 simultaneous visitor connections. See [Bouncer's memory measurements](fe/bouncer/README.md#relay-memory-and-capacity)
before raising the limit.

1. On Settings, under Relay, open "Set up the relay machine". On the VPS
   allow TCP 80, TCP 443 and UDP 43010. We recommend Linux with systemd 250
   or newer, sudo, Git and Go 1.21 or newer with toolchain downloads enabled.
   Run the systemd command and paste the key at the prompt. The command builds
   the latest release and installs a non-root service. Settings also has a
   Docker alternative. Use only one. For an unreleased gateway, build the
   matching checkout as described in [Bouncer's README](fe/bouncer/README.md#running-the-relay).
2. Enter one of the gateway's domains there and Save. On each connection the
   gateway looks up `_bouncer-check.<that domain>` through the public DNS
   servers it uses for CAA and connects on UDP 43010. To dial a specific
   machine instead, enter `host:port` (for example, `203.0.113.7:43010`).
   One relay carries every domain: it routes by name.
3. For each domain with a name to publish, add the CAA record Settings shows
   under Certificates to that domain's DNS, and remove any other. Whoever controls the machine public DNS points at could otherwise
   get a certificate for your names; with the record, only this gateway's ACME
   account can. In Cloudflare's DNS form, enter the domain as Name, pick
   `Only allow specific hostnames` (`issue`), and paste the text inside the
   quotes, without them, as CA domain name. The gateway never writes this
   record, only shows it, and offers the relay no name until it is in place.
   Until then it checks every minute, and afterwards every hour.
4. In Cloudflare, under SSL/TLS, Edge Certificates, turn **Universal SSL** off
   for the domain. While it is on, Cloudflare answers with CAA records of its
   own beside yours, and every name is refused.
5. Point public DNS at the relay: `*.<domain>` for each such domain as an A
   record, and AAAA if it has IPv6, both "DNS only", not proxied. Keep [your own network's
   DNS](#at-home-dns-picks-the-way-in) answering with this host's address.
6. On Internet Routes, turn on **Internet** for each route to publish. Nothing is offered
   to the relay before that.

**New key** replaces the key if someone else saw it or the Docker command.
Repeat setup with the new key. Until then the two ends refuse each other and
no relay visitor gets through. Anyone with the key can take
over the relay and publish any name. The gateway checks certificates and CAA
before it sends names to the relay.

The Domains card on Settings has a row for each domain: whether its
certificate is ready, whether its CAA record is in public DNS, where public
DNS and this gateway's own resolver point one of its names, and whether the
relay carries any of them. The resolver the gateway asks may not be the one
your devices use, so check LAN DNS from a device when it matters. The card is
not live: the gateway looks again each minute while a lookup fails or a
record needs changing, and each hour after. Under Relay,
only names that need attention appear, each with a reason. Turning
a route's Internet switch off
withdraws its name and ends the connections it has open from the internet.
A name the relay carries has been sent to the connected relay, which does
not show that a visitor can reach it: open the app from outside your network
before sharing its link.

A visitor through a relay is always from the internet, whatever address the
relay reports. An address of a private network is passed to apps as
`192.0.0.8`, which belongs to no one, so an app that trusts its own network
does not trust a relay's word for it.

### Through a Cloudflare Tunnel

New web gateway, on Settings, makes a name that identifies your tunnel, and
shows what to type into Cloudflare: the service, and an **Origin Server Name**
under the tunnel's TLS settings, a name under the sign-in domain. Give the tunnel a public hostname for each route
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

Seven pages

- **Status** shows requests per second, throttled requests and server errors
  over the last minute. It refreshes every five seconds. Check the relay's
  accepted hosts and active connections through this gateway over five minutes.
  The relay does not report its shared connection limit. Visitor sessions and
  the 20 latest sign-in results follow. Expand certificates, app sessions or
  24-hour history for details.
- **Live** sorts routes by outgoing response bytes per second, including
  streams and WebSockets. Click a column heading to change the sort order.
  A dash means no rate is available yet. Live also shows
  the busiest addresses and the latest 100 matching entries by event time.
  Relay refusals arrive in batches and appear at the time they happened.
  Click an internet request to block similar requests.
  All, Allowed and Denied filter requests.
  Denied includes sampled relay refusals, requests the gateway turned away and app responses of `401`,
  `403`, `421` or `429`. Denied also shows requests from the internet to login
  paths, which count toward a lockdown whatever the app answers. The frontend
  keeps the last 1000 allowed and the last 1000 denied, so a busy app does not push
  out what led to a lockdown. `GET /api/requests?show=denied&limit=1000` reads
  the retained denied entries, oldest first. The API defaults to 100 entries.
- **Rules** shows active and recently ended rules. Click an active rule to
  edit it. Saving keeps its expiration unless you choose another duration.
  A change to the conditions ends the original and starts a new rule with
  its own ID and counts. The original retains the last reported counts.
  Editing just the note or duration keeps the current rule.
  Reapply starts a new rule with the same conditions, note and full duration.
  A rule blocks matching requests from the internet with
  `403`, for an hour unless you choose 24 hours, 7 days or until ended. It
  never applies to a visitor on the LAN or to this admin page. Its conditions
  are addresses or ranges, hosts, methods, a path or path prefix, and text in
  the user agent; all given must hold. An IPv6 address stands for its whole
  `/64`, since one visitor can usually pick any address in it; write `/128`
  after it to block it alone. A path is compared as an app reads it:
  decoded, with `.` and `..` resolved, in any case. The dialog shows what the
  rule would have matched among the frontend's last 1000 requests, or the last
  1000 denied when opened from there, before Block works. The gateway enforces every rule itself. Rules of only addresses and
  hosts also go to the relay, as many as it has room for, so that those
  connections are dropped before they reach home. The count adds both: requests
  blocked here and connections the relay dropped, which it reports every few
  seconds. Where Docker's port mapping
  shows every direct visitor as the container's gateway, the LAN cannot be
  told from the internet, and no rule applies to direct visitors; Live shows
  them as "LAN or internet".
- **Local Routes** lists each hostname, route name and description, grouped
  by app. Pause and authentication apply to the selected hostname on both
  networks. Turning off the auth gateway ends sign-ins on that hostname
  and clears its **Public & login** setting. Pausing keeps sign-ins.
  Kelso manages its own routes. Remove individual manual or token-created routes here.
  A route's open and login paths (its bundle's `[sign_in.<route>] open_paths` and `login_paths`)
  appear in the route status dialog. Requests there
  skip sign-in, and requests to login paths are counted. Where a route's bundle has a `check`, a request
  carrying the app's own token also skips sign-in once the app has said the
  token is real; each token the app refuses is counted like a login path request. Paths are matched in lower case. A path the app might
  read as another, such as `/api/../admin` or `/api/logi%6E`, is refused with
  `400` whoever asks, except on an app with its sign-in off
  and no login paths, which skips the gateway service. Pausing a route or
  turning its auth gateway on ends its open connections.
- **Internet Routes** controls internet access by hostname. For example, publish
  `mealie.example.com` and keep `kiosk-mealie.example.com` on the LAN.
  With **Internet** off, the gateway refuses internet requests before sign-in.
  With it on, a token the app accepts on its `check` passes as on the LAN.
  For protected routes, **Public & login** lets internet visitors reach the
  route's declared public and login paths without gateway sign-in. LAN
  visitors always get those paths. See [the sign-in protocol](../../docs/sign-in.md#the-lan-and-the-internet).

  Upgrading copies the app's settings to each registered hostname. Settings
  survive restarts for the same app and hostname. A new hostname or a new
  owner starts protected, unpaused and LAN-only. Grants and app lockdowns
  still cover the whole app.
- **Domain accounts**: every one, with deactivate and delete. A
  deactivated one is signed out everywhere and cannot sign in; its grants are
  kept. An account's own page has its owner, a button that makes a new
  password and shows it once, and its grants. A new domain account's first
  password is made the same way.
- **Settings**: the welcome message, how long a visitor stays signed in, how
  long a lockdown lasts, tokens, the Direct internet
  switch, the relay and its CAA record, web gateways, and the ACME account the
  certificates are issued to.

kelso collects the gateway's counts from `http://<main>:8002/metrics`. The
Status page graphs the last 24 hours of them: requests, sign-in attempts, and
throttled requests by app, meaning every `429` from a per-address limit or a
sign-in refused for a lockdown, with
an app left out until it has been throttled. The frontend answers for a
locked-down app, and for an address it is turning away, without counting those.
Each address's requests by hour,
and successful and failed sign-ins stay in `gateway.db` for 30 days.
The Auth Log shows the latest 20 attempts, including requests to declared
app login paths. Successful GETs and GET redirects are omitted because they
can simply load a form. App login results are HTTP responses. Accepted means a 2xx
response, which can also start a multi-step login such as Quick Connect.
The gateway records the client address, app, hostname and status without inspecting
credentials. Gateway-blocked and throttled sign-ins appear in the Auth Log only until they roll off or the gateway restarts.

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

Each route's **auth gateway** switch, on for a new route:

- **off**: visitors pass straight to the app, and to its own sign-in if it
  has one.
- **on**: a visitor's browser must sign in with a domain account granted the
  app. The route's **Public & login** paths and an app's own token checks
  still let requests through without it.

Only a route under the [sign-in domain](#several-domains) has the switch. A
route under any other domain is always open.

A domain account is a username and password for the whole sign-in domain, with a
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

A visitor to an app whose auth gateway is on is sent to `https://home.<sign-in domain>`,
signs in with a domain account, and lands in the app. A sign-in ends after
14 days without a visit. An app with no grant says that no one can sign in to it yet.

The sign-in host's front page shows:

- **Signed out**: "Welcome to `<sign-in domain>`" (changed under Settings) and the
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

Past those, the gateway counts what it or an app turns away from the internet.
Each request counts once at most:

| What happens | What closes |
| --- | --- |
| One address is refused 250 times in a minute | That address, for a minute |
| Many networks may be guessing at one app | That app, or domain account sign-in, for 5 minutes |

**An address that hammers** gets `429` with a `Retry-After` from every app and
the sign-in host for a minute, and a browser a line saying why. This starts at once, costs
the gateway little, and shows in `kelso logs kelso-gw` but not on Live. Any
refusal counts: no sign-in, a wrong password, a host no app serves. A whole `/24`,
or `/56` for IPv6, is turned away at 500, which takes at least two of its
addresses. Connections already open carry on. Everyone behind the address is
out with it, such as a whole household. No one is turned away where the gateway
cannot tell visitors apart: through Docker's port mapping, or from a proxy on
this host or a private network.

**A lockdown** starts at 300 possible guesses in ten minutes. Those are wrong
domain account passwords, tokens an app's `check` refuses, every request to a
login path, and a `401`, `403` or `429` from the app itself. A network adds 20
at most, so it takes at least 15; the rest of what it sends counts against its
addresses. Requests that only lack a sign-in never count, so the internet's usual
scans do not lock an app down.

A locked-down app is closed to the internet, signed-in visitors and vouched-for
tokens included. The gateway ends open internet requests, including websockets
and streams. New requests get `429` with a `Retry-After`, and browsers a line of
text. Bouncer gets a temporary filter for the app's names. When the filter
applies, the relay drops connections before they reach the gateway, so the
browser gets a failed connection instead.

A domain account sign-in lockdown stays at the gateway and refuses domain
account sign-ins from the internet. Internet Routes lists each lockdown with a
Lift button. Anyone who keeps guessing from enough networks keeps the app closed
to the internet.

What a rule blocks, or a lockdown refuses, counts nowhere. The LAN is never
turned away or locked down, and nothing it sends counts. Restarting the gateway
lifts every lockdown. Every attempt and lockdown is one line in
`kelso logs kelso-gw`. The 14 days and a lockdown's 5 minutes are set under
Settings.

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
machine: apps close to the internet, and the LAN keeps working. Anyone with
enough addresses can cause that. If you need more, put a service such as
Cloudflare in front of it, or reach it only over a VPN.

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

### Plan for hostname grants and groups

This is the implementation plan. The current admin preview experiments
with app-wide grants and shared app identities. Both change below. Keep
the preview as sample data and move it onto the real resolver and editors
as they land. Remove its separate policy code when the switch is complete.

**The unit of access is one hostname owned by one full app ID.** A grant
on `notes.example.com` says nothing about `admin-notes.example.com`, even
if one app owns both. Pause stops gateway access on both networks. The
hostname and global Internet switches limit where a grant works. They
never grant access by themselves. Direct host and port connections remain
outside the gateway.

| Who gets the grant | Choices on the sign-in domain |
| --- | --- |
| Domain account | Pass through, optionally sign in as an app account |
| Named group such as Family | Pass through |
| Everyone on LAN | App API only or pass through |
| Everyone on the internet | App API only or pass through |

Remove a grant to withdraw that source of access. Grants add together.
There are no deny grants, group priorities or nested groups. Network
groups match the connection, including signed-in visitors. Neither network
group implies the other. Pass through admits ordinary requests and leaves
authentication to the app. It already includes API access. API only bundles
the route's declared public and login paths and valid app tokens into one
permission. Offer it only where the route supports it. Anyone using an app
account supplied by Kelso needs a personal grant. No group can supply one.

Review the PRs in order on one integration branch. Deploy the new
schema, enforcement and both interfaces together after PR 5. Never run
the old switches against the new policy.

#### Investigation before enforcement — Prove logout on a shared browser

Run this on a test host with Jellyfin before implementing PR 3. PR 1 can
record defaults independently because it does not change admission.
Launch an Admin session from Home, sign out and revisit on LAN pass
through and with API access enabled. Check cookies, local storage, old
tokens, pending handoffs and open streams with normal, slow and failed
app cleanup. Verify a separate TV login and a second browser survive.
Record what stops immediately and what depends on the app. Dropping
a gateway link alone cannot revoke an app token. Resolve stale identity
reuse before enabling that combination.

#### PR 1 — Carry route ownership and defaults through registration

Keep Kelso's existing publication policy. On first load, admin routes
skip the default provider. An operator can still assign one deliberately.
An assignment can also predate a change to `admin = true`. Registration
alone therefore cannot imply consent to LAN pass through.

Extend `RouteSpec` in `kelso/lib/gateways/base.py` with a proposed
`initial_lan_passthrough` boolean, default false. In
`kelso/lib/lifecycle/routes.py`, set it only for a known non-admin app
route. Forward it in `kelso/lib/gateways/kelso_gateway.py` to the route
payload in `gw/api.py`. Keep the `GatewayProvider.register_route(route)`
signature. Other providers can ignore the field. A manual registration
or missing route spec never opts in implicitly. Test the payload for
default and explicit assignments, including an explicitly published
admin route. Never infer policy from names like main, admin or metrics.

For a new Kelso-managed, non-admin hostname on the sign-in domain, seed
**Everyone on LAN → Pass through** once. Keep Internet off. The URL printed
by Kelso should work at home. A removed default stays removed across starts,
port changes and re-registration. Record initialization separately from
the presence of grants. Changing the flag later does not rewrite an
operator's saved grants. Use the existing update review and Gateway
Status to flag an assigned route becoming admin. Add no update prompt.
Manually added routes on this domain start with no grants. Offer LAN
access at creation in PR 4.

Key saved settings and grants by hostname and full owning app ID. Keep
them inactive when the route disappears or changes owners. Show the old
ID and explain why its grants do nothing. Restore them only when that
same pair returns. Reusing the same ID, even a bare ID like `tacos`, counts
as the same app. A new owner gets its own defaults. Never carry an old
owner's Internet selection across. Test removal, reassignment and return.

On other domains, use pass through for every reachable route. Pause and
the Internet switches still apply. Show this explicitly before publishing.
Do not offer account grants or cross-domain sign-in. Keep the guard
against exposing protected hosts when changing sign-in domains. Require
each affected Internet switch off even if paused or globally off. Explain
which hosts would become LAN pass through. A returning inactive route
must not regain public access merely because the sign-in domain changed.

**PR 1 update note.** The saved access row records initialization, even
without a LAN grant. Registration stores the default only. The existing
sign-in rules still govern traffic until enforcement lands. For a test
database already initialized through schema 0019, stop the gateway,
back up `gateway.db` and apply the following once before starting this
branch. Fresh databases already have the column.

```sql
ALTER TABLE access ADD COLUMN lan_grant TEXT CHECK (lan_grant IN ('pass'));
```

#### PR 2 — Store groups and resolve access in one place

Add named groups, membership and hostname grants to the gateway store.
Keep the two network groups built in with no editable membership. Reject
invalid grant combinations on write. Use a clean pre-1.0 schema change
with a short manual update note for the two hosts. Include how to preserve
the operator's choices for review before switching. Never expand old
app-wide grants onto every hostname automatically.

Write one stateless resolver. Give it the current owner and route,
reachability, origin, active visitor, memberships, grants and route
capabilities. Return effective permissions, their sources and any reason
access is limited. Use that same result to decide an individual request
given its path kind, credentials and token-check result. Keep database
reads, token checks, session work and redirects outside the function.
Load policy into memory on configuration changes. Measure request costs
on a media page and avoid membership queries per asset.

A personal app identity takes priority for that browser. Losing automatic
sign-in because the account or capability is gone leaves personal pass
through intact. Surface the fallback and clear the old identity. Treat a
temporary app failure separately. A permitted app-token request uses its
own identity. Never inject a browser identity into that request.

Table-test both networks, anonymous and deactivated visitors, overlapping
groups, missing owners, API-only clients, lost app accounts, disabled
routes and the global switch. Include the case where removing a personal
grant leaves access through Family or a network group.

#### PR 3 — Enforce decisions and revoke access immediately

Use the resolver in `gw/visitor.py`, host linking, the sign-in return path
and request forwarding. Preserve login throttling, lockdowns and identity
header stripping. Check permissions again after slow sign-in work. A
revoked grant must never finish creating a new link.

Use the configured visitor home (default `home.<sign-in domain>`) for
sign-in, sign-out and launching apps. Direct visits to a public host
work anonymously unless that host already recognizes the visitor.
Launching from Home establishes the personal identity for that hostname.
A restricted browser visit goes home to sign in and returns to the
requested hostname. An already signed-in visitor without access gets an
explanation instead of a redirect loop. Keep non-browser denials out of
the HTML login flow.

Tie each Kelso-created app session to its browser session and hostname.
On logout, immediately unlink all of that session's hosts and invalidate
pending handoffs. Re-evaluate affected access on grant, membership,
account, owner and network changes. Close affected open streams using
the frontend's existing connection checks. Closing all streams for an
affected hostname is acceptable initially. Do not wait for app cleanup.

Keep the existing [sign-in end protocol](../../docs/sign-in.md) and
`gw/app_sessions.py` cleanup. Jellyfin already implements `end` by device
ID. Repeat the shared-browser investigation against the implementation.

#### PR 4 — Replace the switches and the mock grant editor

Routes keeps Pause and Internet per hostname. Remove Gateway sign-in and
the separate path switches. Expand a hostname to edit its grants and see
who can connect now. Internet Access shows the same decision and explains
what enabling the route would expose. Keep inactive grants visible with
the old owner's full ID and a way to remove them.

Domain Accounts manages Family and other groups. Both network audits
must include implicit pass through on other domains. Test a public blog
with no grant alongside an API-only route and a paused route. Distinguish
saved choices, current access and the source of access.

Use one grant editor from both directions. Before saving, compare resolver
results with and without the change. Show which hostnames someone loses
by leaving Family, what access remains and why. Show what enabling Internet
would expose to anonymous visitors, apps and signed-in accounts. Defer a
standalone simulator and detailed Live tracing.

Status links to broken automatic sign-ins and missing owners. Update the
Manual and replace app-wide examples in this README and the sign-in docs.
Remove the old switches, app-wide grant logic and preview policy code.
Exercise the same screens with sample data and the real store.

#### PR 5 — Finish visitor navigation and verify the full flow

Keep app cards with individual hostname destinations. List only browser
destinations available to this visitor on this network. Exclude API-only
access. Verify a fresh start from the printed URL, a private admin sibling,
Family membership changes, a public blog, a client using the combined API
grant and switching from Wi-Fi to outside access. Check logout with a
second independent browser still signed in. Record the real-host results
with the walkthrough checks above before release.

### What the frontend does, and what the gateway does

The gateway is two programs. The frontend (`fe/`, Go) is everything a
connection passes through, and is kept small so it can be read whole. The
gateway service (`gw/`, Python) decides, remembers and shows.

- **The frontend** ends TLS, routes by host name, asks the gateway service
  whether a visitor is signed in, applies rules, turns visitors away under
  load, carries the relay's tunnel and counts what it served. It also gets
  and renews the certificates, because it holds their keys. It keeps nothing
  between restarts but those certificates, and looks up one thing in DNS:
  where the relay is.
- **The gateway service** holds every setting, serves the admin and sign-in
  pages, and sends the frontend its whole configuration. Anything that asks
  the outside world a question on a timer is its job: it checks each name's
  CAA record and tells the frontend which names the relay may carry, and it
  looks up where each domain's names point for the Domains card.

When adding something, put it in the gateway service unless it must happen
on every connection or needs a certificate's key.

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
