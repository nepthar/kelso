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
network. The certificate covers `*.<domain>`. The domain's DNS
must be hosted at Cloudflare, the only provider kelso-gw knows.

```bash
kelso load kelso-gw
kelso config kelso-gw --edit     # acme_email, dns_provider, admin_password
kelso start kelso-gw
```

The gateway starts with no domain and serves only its admin page. Open [it](#the-admin-page),
the app's `main` route, and on Settings choose **Add domain**. It takes three
steps:

1. Paste [a Cloudflare token for the domain's zone](#a-dns-token-for-one-zone).
2. Choose the zone, with a prefix such as `apps` to use `apps.example.com` and
   leave the rest of the zone alone. If you saved a relay address, choose
   **Use Relay?** to point the domain's wildcard address records at it.
   Press **Next**.
3. The page names the domain and shows where public DNS points now and
   which records it would add, change and remove. **Back** changes the
   name. Nothing is written until you press **OK**.

On OK the gateway sets the domain's CAA record, so that only its own account
with Let's Encrypt can get certificates for the domain, then asks for the
certificate for `*.<domain>`. The Domains card shows the domain as **Waiting**
for a few minutes. If the certificate is refused, the domain is not added and
Settings says why. The DNS records stay for the next try. A route cannot use
the domain's own name, only a name under it.

The gateway gets its Let's Encrypt account when it first starts, before any
domain, because the CAA record names it. Until it has one, Add domain says so.

Then tell kelso to send routes there:

```bash
kelso route add-provider home --kind kelso_gw   # domain: the one you added
kelso config <app> route.main=home
kelso restart <app>
```

The app now answers at `https://<its subdomain>.<domain>`. Kelso advertises
non-admin routes to everyone on the LAN by default: the hostname starts with
one grant, Anyone, Local, Normal. Normal leaves sign-in to the app, so
**anyone on the LAN can use an app that has no sign-in of its own**. Review
the hostname's grants before enabling Internet access. A port the app
publishes separately still has only the app's own security.

kelso-gw's access card shows two DANGER items. `kelso.sign_in` lets it ask
kelsod to start app sign-ins for apps whose bundle declares
`[sign_in.<route>]`. `kelso.app` lets it read recorded metrics and app icons.
It never holds the admin socket.

On Docker Desktop a socket cannot be mounted into a container. Set
`sign_in_port = 9801` under `[kelsod]` in `config.toml`, restart kelsod, and
`kelso config kelso-gw sign_in_api_address=host.docker.internal:9801`.
Every visitor there arrives from Docker's own address, so every visitor,
yours included, is from the internet: turn **Internet** on in **Status** and
select **Internet** when sharing each app you want to reach.

The admin page can also route to something kelso does not run, such as
another machine: a name, an address, a port and http or https. Over https the
destination's certificate is not checked. A name is one label, such as
`tv-media`, not a nested one such as `tv.media`.

### Several domains

Register routes on the sign-in domain: the first one you added, or the one
`sign_in_domain` names in `kelso config kelso-gw --edit`. Visitors sign in at
`home.<that domain>`. Changing it takes a restart of kelso-gw, signs visitors
out, stops serving routes under the old domain and changes each source's
Origin Server Name.

Other domains cannot serve routes yet.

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
whenever it gets or renews the certificate, about every 60 days. Add domain and
**Rewrite DNS records** use it to set CAA and any relay records when you confirm. Make one that
reaches only the zone holding the domain: for `apps.example.com` that is
`example.com`, so the token can change every record in `example.com`.

The token is kept in `gateway.db`, in the gateway's `data` volume, as the relay
key is: not in kelso's encrypted config, so a backup of that volume holds it,
and whoever has the admin password can replace it but never read it back.
Choosing a domain that is already there in Add domain replaces its token.

In Cloudflare's dashboard, under My Profile, API Tokens, Create Token, start
from the "Edit zone DNS" template or from scratch, and give it:

- **Permissions:** Zone, Zone, Read and Zone, DNS, Edit. We also recommend
  Zone, SSL and Certificates, Edit so the gateway can check Universal SSL
  and turn it off with the relay. Without that permission DNS and certificate
  renewal still work. If the setting is unknown, check it in Cloudflare.
- **Zone Resources:** Include, Specific zone, the one zone.
- **Client IP Address Filtering:** optional. Your home address, if it does
  not change.
- **TTL:** none, or remember to make a new token before it ends: renewals
  fail without one.

Cloudflare shows the token once. Paste it into Add domain. If a certificate
fails later, such as one for a nested name, the Domains card on Settings and
`kelso logs kelso-gw` say why. The gateway tries once when it first has the
domain, a new token for it or a new name to cover, and once each time it
restarts still without one. It does not go on trying, because Let's Encrypt
allows few failures an hour. Fix the cause, then press the retry button beside
**Failed** on the Domains card. It asks for the certificate only when the
domain's CAA record is in place in public DNS, and says what is wrong
otherwise. Renewals are tried again by themselves.

### Your own network

To use a domain on your own network, point `*.<domain>` at
the kelso host's LAN address, in public DNS or your network's own DNS (see
[split DNS](#at-home-dns-picks-the-way-in)). Some routers refuse public names
that resolve to private addresses ("DNS rebinding protection"); their DNS
settings have an exception list for that.

## A link everyone at home can open

Use the DNS and certificate setup above even if you only serve the LAN.
In **People**, open **Anyone** and select only **Local network**.
Check that the hostname appears under **Group Access** with **Local network**.
If it is missing, add that grant. An app can still ask for its own login.

Try the HTTPS name from a second device on your network. Check that the
certificate is accepted and that you reach the page you intended. These
settings apply to this gateway. The app's own host port and any other
gateway provider are separate ways to reach it.

## The LAN and the internet

The frontend sorts every request by how it arrived, never by what it claims.
A request is from the LAN when it came straight from a private, loopback or
link-local address—or a CIDR listed in `extra_lan_subnets` (`kelso config kelso-gw --edit`, e.g. a Tailnet)—that is not the Docker network's own gateway, and carries
no header a proxy adds (`X-Forwarded-For`, `X-Real-IP`, `Forwarded`, `Via`,
`CF-Connecting-IP`, `CF-Ray`, `CDN-Loop` or `True-Client-IP`, in any
spelling). Anything else is the internet. [The sign-in
protocol](../../docs/sign-in.md#the-lan-and-the-internet) has the details.

**Internet access** starts off on a new gateway. Turn it on under **Status**
when you want to serve visitors outside your network (through direct
connections, a Bouncer relay, or an HTTPS source). Even with Internet on,
direct connections to ports 80 and 443 are refused until at least one route has
an Internet grant, so the sign-in host is not left open on an idle gateway. On
Docker Desktop every visitor arrives from Docker's gateway address and counts as
Internet.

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
   the commit of the kelso that loaded this gateway and installs a non-root
   service. Settings also has a Docker alternative. Use only one.
   When kelso was not installed from a git repository, Settings shows no
   command: build the matching checkout as described in
   [Bouncer's README](fe/bouncer/README.md#running-the-relay).
2. Save the VPS's IPv4 address, optionally with the UDP port (for example
   `203.0.113.7:43010`). Enter its IPv6 address separately if it has one.
   The gateway tries IPv4 first and falls back to IPv6 on the same port.
   IPv4 is required. Turning off publication for every domain leaves the
   gateway connected to the relay.
3. Add domain has set each domain's CAA record. If the Domains card shows it
   is no longer in place, use **Rewrite DNS records** in the domain's row. It reads the domain's CAA records from Cloudflare, shows
   what it would add, change and remove, and writes only once you confirm. If
   they changed in between, it writes nothing and shows them again. It
   changes a record left by an earlier install, removes those that let another
   CA issue, and leaves the rest. Whoever controls the machine public DNS points at could otherwise
   get a certificate for your names; with the record, only this gateway's ACME
   account can. To add it by hand, **View** under Certificates on Settings shows it
   field by field as Cloudflare's DNS form asks for it, and as one record for
   other tools. Edit an earlier install's record instead of adding a second. The
   gateway offers the relay no name until the record is in public DNS. Until
   then it checks every minute, and afterwards every hour.
4. Under **Domains**, turn on the **Relay enabled?** switch for each domain
   to publish. Check the proposed replacements before confirming. The
   gateway points `*.<domain>` at the relay with DNS-only A and optional AAAA
   records. It leaves the domain's own address alone. Keep [your network's
   DNS](#at-home-dns-picks-the-way-in) answering with this host's address.
5. Check **CF Universal SSL** in the same preview. While it is on, Cloudflare
   adds CAA records that allow other CAs to issue, so the gateway withholds
   every name from the relay. Confirming turns it off for the **whole zone**,
   even for a domain with a prefix. Names Cloudflare proxies there then need
   another certificate at Cloudflare. A domain cannot use both the relay and
   a Cloudflare Tunnel. The gateway never turns Universal SSL back on.
   If the setting is unknown, turn it off under SSL/TLS, Edge Certificates in
   Cloudflare and use **Refresh**. **Rewrite DNS records** can also turn
   it off for a relay domain and reports extra CAA records in public DNS.
6. In Apps, open each hostname to publish and give access over the Internet. Nothing is offered
   to the relay before that.

Turn the switch off to stop offering a domain's names to the relay, even with
Internet grants. Turning it off or removing the domain removes only DNS-only
wildcard addresses marked by Kelso that still point at the saved IPs.
Matching records you already had stay, as does the CAA record.

When the VPS changes address, save its new IPs under **Relay**. Review all
enabled domains together before confirming. Cloudflare writes one domain at
a time. If a later write fails, save again to finish. **Web DNS** flags
missing or unexpected addresses. Use **Rewrite DNS records** to preview
repairs to both CAA and wildcard addresses. An explicit record for the
name shown can override the wildcard and needs checking separately.

**New key** replaces the key if someone else saw it or the Docker command.
Repeat setup with the new key. Until then the two ends refuse each other and
no relay visitor gets through. Anyone with the key can take
over the relay and publish any name. The gateway checks certificates and CAA
before it sends names to the relay.

The Domains card on Settings has a row for each domain: whether its
certificate is ready, whether its CAA record is in public DNS, where public
DNS and this gateway's own resolver point one of its names, and whether the
relay is enabled for it. The resolver the gateway asks may not be the one
your devices use, so check LAN DNS from a device when it matters. The card is
not live: the gateway looks again each minute while a lookup fails or a
record needs changing, and each hour after. **Refresh** looks at once and
changes nothing. Under Relay, hover over the status:
only names that need attention appear, each with a reason. Removing a route's
Internet grants (or turning Internet off on Status)
withdraws its name and ends the connections it has open from the internet.
A name the relay carries has been sent to the connected relay, which does
not show that a visitor can reach it: open the app from outside your network
before sharing its link.

A visitor through a relay is always from the internet, whatever address the
relay reports. An address of a private network is passed to apps as
`192.0.0.8`, which belongs to no one, so an app that trusts its own network
does not trust a relay's word for it.

### Sources

A source is an HTTPS proxy you trust to identify visitors. It can see their
traffic and claim any visitor IP. Every request through it counts as Internet,
even from a private address. A source applies to all domains. The usual
[domain restrictions](#several-domains), Internet switch, grants and rules
still apply. Adding a source publishes nothing.

1. From the proxy's network namespace, send a request with
   `X-Forwarded-For: 192.0.2.1` to the gateway over HTTPS. Find the
   **Untrusted proxy** refusal in **Live**. Use the peer IP shown there.
   A proxy on the same machine reaching published port 443 can appear
   under the Docker bridge address. Check it again after a restart or
   network recreation. Use a dedicated, stable address. All direct visits from that
   address will be refused, which can include every visitor on Docker Desktop.
2. In **Settings → Sources**, add an HTTPS proxy. Enter a name, that one
   peer IP and a dedicated visitor IP header. **Add Cloudflare Tunnel**
   selects `CF-Connecting-IP`. Keep the generated Origin Server Name
   private. TLS can expose SNI on the wire, and a shared IP cannot tell
   processes apart. Use a trusted network between the proxy and gateway.
3. In the proxy, configure the sign-in host and each app hostname separately.
   Point them at the HTTPS service shown in Settings, using a private address
   reachable from the proxy. Send the **Origin Server Name** as TLS SNI and
   verify the certificate against it. Preserve the visitor's HTTP Host.
   In Cloudflare Tunnel leave HTTP Host Header blank and No TLS Verify off.
4. Have the proxy overwrite the header with one verified IPv4 or IPv6
   address. For `X-Forwarded-For`, the last comma-separated item of the
   last field must be the verified visitor. If another proxy would come
   last, vet the chain upstream and write a single dedicated header instead.
   A missing or malformed visitor address drops the request without a
   response. Check **Live** for the source name, visitor IP or refusal.
5. To change or remove a source, stop the proxy first. Removal releases
   its peer and custom header for direct traffic. Its old TLS name stays
   refused. A proxy using an ordinary TLS name without any recognized
   proxy headers can look like a direct LAN visitor. Add a new source
   to get a new Origin Server Name. If the frontend is unreachable,
   keep the proxy stopped until it has accepted the change.

**Updating from Web Gateways** — stop the tunnel and remove its Web
Gateway entry before updating to clear the old server name. Add it again
as a Cloudflare Tunnel source and replace its Origin Server Name before
restarting the tunnel.

Cloudflare ends HTTPS on this path, so it can read what passes through. Its
proxied names need certificates from Cloudflare's own CAs, which the relay's
CAA record forbids, so one domain can use a relay or a Cloudflare Tunnel, not
both.

To move a domain from the relay to a tunnel, turn off **Relay enabled?**,
delete any wildcard address records Kelso did not mark, and turn Universal
SSL back on under SSL/TLS, Edge Certificates. A wildcard public hostname
such as `*.example.com` also needs a proxied `*` CNAME to
`<tunnel id>.cfargotunnel.com`, added by hand. Turn on Always Use HTTPS in
the zone, or Cloudflare passes plain `http://` requests through.

### What each way in showed on a live host

Checked on 2027-01-02 with a relay on a public VPS and a wildcard Cloudflare
Tunnel whose connector ran on the kelso host. Direct connections through a
forwarded port were not checked.

| | Bouncer relay | Cloudflare Tunnel |
| --- | --- | --- |
| HTTPS ends | on the kelso host, with the gateway's certificate | at Cloudflare, with a certificate Cloudflare obtains |
| The gateway sees | the visitor's own address | the visitor's own address, from `CF-Connecting-IP` |
| A hostname with no Internet grant, or an unknown one | fails the TLS handshake | reaches the gateway and gets `404` |
| Internet off | every name fails the TLS handshake | every name gets `404` |
| Plain `http://` | redirected to HTTPS by the relay | passed through unless Always Use HTTPS is on |
| CAA in public DNS | the gateway's record, naming its ACME account | Cloudflare's own set, which replaces it while Universal SSL is on |

- **An enrolled account needs a code over the internet.** We signed in
  with its password and a TOTP code on both paths. A session that already
  exists carries over from one way in to the other without asking again.
- **Turning access off takes seconds.** With Internet off, outside visitors
  were cut off within two seconds through the relay and within fifteen
  through the tunnel, and the LAN kept working. Connections already open
  were ended as well. A web app that is open shows its own errors. It
  recovers without a new sign-in once Internet is back on.
- **Changing one person's grant ends their app session.** A visitor whose
  Internet grant became Local only landed on the no-access page while the
  hostname stayed published for someone else.
- **A wildcard tunnel sends every name to the gateway.** A stranger's
  request for `www` arrived within minutes of the DNS record. The gateway
  answers `404`, but the names are no longer hidden as they are behind the
  relay. Per-host public hostnames, which were not tried, keep other names
  away from the tunnel.
- **A connector on the kelso host shares its peer address.** It arrived
  from the gateway's own Docker network address, as does every other
  program on the host that reaches port 443. Anything there that learns
  the Origin Server Name can claim any visitor address.
- **Neither path covers app ports.** An app's own port answered on the LAN
  with no sign-in, whatever its grants, and did not answer from outside.
  See [your network can reach your apps directly](../../docs/security.md#your-network-can-reach-your-apps-directly).

## At home, DNS picks the way in

A device at home goes wherever DNS sends it. If public DNS points the
domain's names somewhere other than the kelso host, such as a relay or an HTTPS
source, a phone at home follows it out and back, counts as a visitor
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

The sidebar groups Status, Apps and People under **Gateway** and All Grants, Live, Rules,
Settings and Manual under **Advanced**.

- **Apps** opens first. Each hostname has its own row with local and internet
  access. Open a row and choose **Give access**, then pick a person. Local
  network is checked to start. Check Internet to include it. Link an existing
  app account for automatic sign-in in a browser. **Account Access** lists
  individual permissions, including overlapping ones. **Group Access** lists
  permissions for Anyone. Open **Route details** for the destination, who
  added the route and the option to remove it when Kelso doesn't manage it.
- **Status** has the **Local** and **Internet** switches. Turning one off
  closes access from that network and keeps permissions. Status counts active
  local routes and shows the connected relay, the address it sees and open
  connections against the limit. Direct connections and sources do not
  count toward this limit. Traffic, visitor sessions and recent sign-in
  results refresh every five seconds. The Local access card lists the
  local address ranges, including any `extra_lan_subnets`.
- **All Grants** lists each saved grant separately, including overlapping grants,
  deactivated accounts and hostnames the original app no longer has. Search by
  person, hostname or linked account and filter by network or status. Open a
  status to see why a grant may be inactive. A grant without a current route
  on the sign-in domain can only be removed.
- **Live** sorts routes by outgoing response bytes per second, including
  streams and WebSockets. Click a column heading to change the sort order,
  or a row to list only that host's requests.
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
  edit it. Saving keeps its expiration, shown with the time left, unless you
  choose another duration.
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
- The **Enabled** switch in Apps pauses both networks and keeps the grants.
  A route you create with **Add route** starts closed unless
  you tick **Let anyone on your network open it**.
- **Every change shows its effect first**: who gains or loses access on each
  network, what they keep and through which grant. A grant for a closed
  network says what it is waiting for. The preview comes from the same code
  that decides requests.
- **No route now**, in Apps, lists what is saved for an app that no
  longer has the hostname. It lets no one in. It counts again only if the same
  app ID takes the same hostname back. Status links here when a domain account
  has such a grant. For a grant whose app account the app no longer lists, it
  links to the domain account. See [how requests are checked](../../docs/sign-in.md#how-a-request-gets-in).
- **People**: every domain account, with an Enabled switch and delete. A
  deactivated one is signed out everywhere and cannot sign in; its grants are
  kept. An account's own page has its owner, a Reset password and 2FA button,
  and two tables. **Account Access** shows the apps,
  networks and linked accounts for that person. **Group Access** shows what
  everyone can use. Select a status to see details for that grant.
  Its status is `ok`, `warning` when a stronger grant overrules it or it waits
  for a switch, or `alert` when it cannot do what it says. **Manage access for everyone**
  below the list opens the grants that cover everyone. Adding or resetting
  an account shows a **Set password** link once. Send it privately so the
  person can choose their own password. A link works once, for 24 hours,
  and a newer one ends it. **Reset password and 2FA** signs the account out
  everywhere and removes both the password and the authenticator. The owner
  can sign in with the new password and set up an authenticator again.
  A link does not work while its account is deactivated, and never activates it.
- **Settings**: the welcome message, how long a visitor stays signed in, how
  long a lockdown lasts, tokens, the relay and its CAA record, sources, and the ACME account the
  certificates are issued to.

kelso collects the gateway's counts from `http://<main>:8002/metrics`. The
Live page graphs the last day, week or month of them: requests, sign-in
attempts, and throttled requests by app, meaning every `429` from a per-address limit or a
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
credentials.

When an app does not take the account the gateway signs someone in as, the Auth
Log names the app, the person and the app account, as in "Jellyfin rejected
signing in Carol as user `carol2`". The app's own words are in the gateway's
log. A sign-in that failed, such as a timeout, is shown with its reason. The
person sees only "Could not sign you in." Each
person, hostname and app account has one such entry, moved up when it happens
again. An app that takes its account in a header is not asked, so the gateway
cannot tell when it does not know the name.

Gateway-blocked and throttled sign-ins appear in the Auth Log only until they roll off or the gateway restarts.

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

A domain account can have a different grant for each hostname. A grant
can let Johnny through to Jellyfin's own sign-in or automatically sign him
in as the app account `family`. If that app account becomes unavailable,
Johnny still has Normal access. Choose Local network, Internet or both.
For an app that trusts a username header, choose **All domain accounts**
and **Sign in as themselves** to send each local username automatically.
This includes new accounts and gives them access to any matching app accounts.
To admit guests at home as well, keep **Anyone** on Local with Normal access.
Guests can sign in at Home and revisit the app directly.

User beats Normal. For the same access a person beats a group, then a
specific network beats both networks.
Apps shows the [effective access](../../docs/sign-in.md#how-a-request-gets-in)
for each network.

With kind `header` the gateway sends the app's headers on every request.
With kind `session` it asks the app's host to start an app session for
each browser it links to the app, gives the browser the result's cookies, and
writes its browser storage from `/.kelso/handoff` on the app's own host. When
that browser's sign-in ends (sign-out, ended session, changed grant,
removed route), the gateway asks for the
app session to be ended, within a minute, and keeps asking until it is. A
visitor who signs out inside such an app sees the app's own login; opening
the app from the sign-in host signs them in again.

## What a visitor sees

A visitor who needs a domain account goes to `https://home.<sign-in domain>`
to sign in and return to the requested hostname. A sign-in ends after
14 days without a visit. Moving between Local and Internet keeps the
session. Each app's grants still apply on the network you are using.

Enter your username and password. If you have an authenticator and are
signing in over the internet, the next screen asks for a six-digit code.
Each code works once. Local sign-in always takes just your password.

To add an authenticator from either network, open **Settings → Internet
sign-in → Set up authenticator**. Scan the QR code with a TOTP app or enter
the setup key. Confirm with your current password and a code from the app.

To replace an authenticator, sign in locally and choose **Replace
authenticator**. If you lose your phone and cannot connect locally, ask
the operator to reset your password and 2FA.

The sign-in host's front page shows:

- **Signed out**: "Welcome to `<sign-in domain>`" (changed under Settings) and the
  sign-in form.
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
domain account passwords, authenticator codes or dead password links,
5 wrong admin passwords, and 20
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
the sign-in host for a minute, and a browser a line asking it to try again later. This starts at once, costs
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
account sign-ins from the internet. Status lists each lockdown with a
Lift button. Anyone who keeps guessing from enough networks keeps the app closed
to the internet.

What a rule blocks, or a lockdown refuses, counts nowhere. The LAN is never
turned away or locked down, and nothing it sends counts. Restarting the gateway
lifts every lockdown. Every attempt and lockdown is one line in
`kelso logs kelso-gw`. The 14 days and a lockdown's 5 minutes are set under
Settings.

Signing out or changing a grant takes effect at once. It also closes the open
websockets and streams on that hostname. Other people's reconnect without
signing in again.

## Before you put it on the internet

kelso-gw has not had a security review. Until the two lists below are done,
open it to the internet at your own risk. A stranger should reach only the
gateway's sign-in pages and the hostnames you granted to Anyone on the internet.

That is about who gets in, not staying up. The gateway should shrug off the
scans every public address gets and come back unharmed after a flood, but it
will not stay up through a flood aimed at it, least of all on a small
machine: apps close to the internet, and the LAN keeps working. Anyone with
enough addresses can cause that. If you need more, put a service such as
Cloudflare in front of it, or reach it only over a VPN.

### Design changes still to make

- **A way to get security updates.** The frontend is compiled with a Go image
  pinned by version, from modules pinned in `fe/go.sum`, and runs on an Alpine
  image pinned by version; nothing says when they need newer ones.

### Still to verify

- **The LAN and the internet:** that a connection through Docker's
  userland proxy arrives from the network gateway the frontend reads from
  its default route. Direct connections through a forwarded port.
- **Browser hardening:** HSTS and the usual response headers.

## Working on it

### What the frontend does, and what the gateway does

The gateway is two programs. The frontend (`fe/`, Go) is everything a
connection passes through, and is kept small so it can be read whole. The
gateway service (`gw/`, Python) decides, remembers and shows.

- **The frontend** ends TLS, routes by host name, asks the gateway service
  whether a visitor is signed in, applies rules, turns visitors away under
  load, carries the relay's tunnel and counts what it served. It also gets
  and renews the certificates, because it holds their keys. It keeps nothing
  between restarts but those certificates and the ACME account.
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
