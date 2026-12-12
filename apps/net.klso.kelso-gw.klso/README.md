# Kelso Gateway (kelso-gw)

One HTTPS proxy for every app's routes, on ports 80 and 443, that can ask
visitors for a passcode before they reach an app. It is a kelso gateway
provider (`kind = "kelso_gw"`): assign an app's route to it and the app answers
at `https://<name>.<domain>` using one wildcard certificate from Let's Encrypt
by DNS-01.

Two containers. `proxy` is stock Traefik. `main` is the gateway service in
`gw/`: it receives routes from kelso over its admin API, writes Traefik's
config, serves the sign-in host and the admin page, and answers Traefik's
question "may this request through?" for apps you put behind sign-in. Its
state is one SQLite database, `gateway.db`, in the `data` volume.

## Set it up

kelso-gw gets a wildcard certificate for `<domain>` and `*.<domain>` by DNS-01:
it proves you control the domain by writing a DNS record, so no port has to be
open to the internet and the domain can be one you use only on your own
network. The domain's DNS must be hosted at Cloudflare, the one provider
kelso-gw knows.

```bash
kelso load kelso-gw
kelso config kelso-gw --edit     # domain, acme_email, dns_provider, dns_api_token, admin_password
kelso start kelso-gw
kelso route add-provider home --kind kelso_gw   # domain: yours
kelso config <app> route.main=home
kelso restart <app>
```

The app is now at `https://<its subdomain>.<domain>`. Nothing is asked of
visitors yet: every app starts with its auth gateway off.

Loading kelso-gw shows one DANGER item on its access card: it holds `kelso.sign_in`,
which lets it ask kelsod to start app sign-ins for apps whose bundle declares
`[sign_in]`. It never holds the admin socket.

On Docker Desktop a socket cannot be mounted into a container. Set
`sign_in_port = 9801` under `[kelsod]` in `config.toml`, restart kelsod, and
`kelso config kelso-gw sign_in_api_address=host.docker.internal:9801`.

The admin page (below) can also add a route to something kelso does not run,
such as another machine: a name, an address, a port and http or https. Over
https the destination's certificate is not checked. A name may be nested, such
as `tv.media`; kelso-gw gets a `*.media.<domain>` certificate for it.

To use the domain on your own network, point `<domain>` and `*.<domain>` at
the kelso host's LAN address, in public DNS or in your network's own DNS. Some
routers refuse public names that resolve to private addresses ("DNS rebinding
protection"); the router's DNS settings have an exception list for that.

## The admin page

The admin page is the gateway's `main` route, on HTTPS with a self-signed
certificate, so the browser warns the first time. The certificate is made
at first start and kept in the `traefik` temp volume, so the exception you
give it lasts until that volume is cleared. It asks for
`admin_password`, set with `kelso config kelso-gw --edit`. A sign-in lasts 12
hours of use; restarting kelso-gw signs everyone out, so a changed password
takes effect.

The sidebar's Light or Dark button changes the theme for every page the
gateway draws, the sign-in host's too.

It has five pages:

- **Status**: requests, errors, failed sign-ins and lockouts in the last hour
  and day; the addresses that made the most requests and the latest failed
  sign-ins; 24 hours of history from kelso; every route, the certificates and
  who issues them, every visitor session, with a button to end it, and the
  requests Traefik is serving, as they arrive.

kelso collects the gateway's counts from `http://<main>:8002/metrics`. Each
address's requests by hour, and every sign-in attempt, stay in `gateway.db`
for 30 days.
- **Routes**: every app routed here, with its icon from kelso for an app on
  this host, its auth gateway switch, and who made its route:
  `kelso`, `you` for one added on this page, or a token's name. Any route can
  be removed here; kelso puts its own back the next time the app is loaded or
  restarted. Turning an app's auth gateway off signs out its visitors. An
  app's open paths, from its bundle's `[sign_in] open_paths`, are listed under
  its switch: requests there reach the app without a sign-in. Pause
  stops anyone reaching an app until you resume it; they see that it is paused.
- **Accounts**: every domain account in one table, with buttons to
  deactivate or delete each. A deactivated one is signed out everywhere and
  cannot sign in; its grants are kept. Clicking one opens its own page: whose
  it is, a button that makes a new password and shows it once, and its
  grants. Adding a domain account makes its first password the same way.
- **Passcodes**: every passcode, its app and the account it signs in as.
- **Settings**: the welcome message, how long a visitor stays signed in, the
  wrong-passcode limits, and tokens.

A token lets a program add or remove routes through the gateway's route API:
it sends `Authorization: Bearer <key>`. A key is shown once, when the token is
made. A token changes only routes it made. Deleting a token stops it working;
the routes it made stay.

Every token has an address, which says where its apps are:

- **this host**: the token named `kelso`, which is kelso-gw's `api_token`
  config and what this host's kelso uses. Its apps go by their app ids.
- **another kelso host**, as `host` or `user@host`. The gateway asks kelsod to
  reach it over ssh before the token is made, and says why when it cannot.
- **none**: a program that is not kelso.

An app routed by any token but `kelso` is named `<app id>@<token name>`, so two
hosts can route the same app id. Only a token with an address may set
`sign_in`, and its apps' sign-ins are asked for at that address.

On the other host, this gateway is a provider of kind `kelso_gw_remote`, with
this gateway's admin URL and the token:

```bash
kelso route add-provider den --kind kelso_gw_remote
```

kelsod here reaches the other host as the user it runs as, with that user's
ssh key, which the other host must accept.

Each app has an **auth gateway** switch:

- **off**: the gateway asks nothing and passes visitors on to the app, and to
  its own sign-in if it has one.
- **on**: a visitor must type one of the app's passcodes, or sign in with a
  domain account granted the app.

A domain account is a username and password for the whole domain, with a
**grant** for each app it may open: "grant johnny access to jellyfin as
family". The same domain account can be `steve` in one app and `family` in
another. A grant with no account lets the visitor through to the app's own
sign-in. Grants only matter for apps whose auth gateway is on; a visitor
whose domain account has no grant for such an app is told they are
unauthorized.

A passcode has a name and one meaning: **sign in as** an account in the app
(for apps whose bundle has a `[sign_in]` section), or **pass through** to the
app's own login. Deleting a passcode or changing its value signs out everyone
who used it.

At the `header` level the gateway sends the app's headers on every request.
At the `session` level it asks the app's host to start an app session for
each browser it links to the app, gives the browser the result's cookies,
and writes its browser storage from `/.kelso/handoff` on the app's own host.
When that browser's sign-in ends (signing out, an ended session, a changed
grant or passcode, the auth gateway turned off, a removed route), the gateway asks for the app
session to be ended, within a minute, and keeps asking until it is.
A visitor who signs out inside such an app sees the app's own login; opening
the app from the sign-in host signs them in again.

## What a visitor sees

A visitor to an app whose auth gateway is on is sent to `https://auth.<domain>`,
types a passcode or signs in with a domain account, and lands in the app. A
sign-in ends after 14 days without a visit.

The sign-in host's front page shows one of three things:

- **Signed out**: "Welcome to `<domain>`" and the username and password form.
  The welcome message is changed on the admin page, under Settings.
- **Signed in with a passcode**: which app that opens and its address, and a
  button to sign out.
- **Signed in with a domain account**: a card for each app it is granted.
  Settings, beside Sign out, has its name, email and password, and every
  browser it is signed in from.

The sign-in host says "username" and "user" to visitors, who expect those
words; everywhere else it is a domain account.

Signing out there signs that browser out of every app on the domain. A
visitor signed in with a domain account that has no grant for an app cannot
use a passcode for it without signing out.

Wrong guesses are limited: 20 wrong passcodes a minute on one app, and 5
wrong passwords a minute on one domain account or on the admin page, wherever
they come from. While a limit is reached even the right one is refused, for
that app's passcodes, that domain account or the admin page alone. Every attempt is one line in
`kelso logs kelso-gw`.

The 14 days and both limits are changed on the admin page, under Settings.

## Before you put it on the internet

kelso-gw has not had a security review. Until the two lists below are done,
forward ports 80 and 443 to it from the internet at your own risk. The claim
they work toward: a stranger can reach only the gateway's sign-in pages, and
the apps whose auth gateway you turned off.

That claim is about who gets in, not about staying up. The gateway is meant to
shrug off the scans every public address gets, and to come back unharmed after
a flood. It will not stay up through a flood aimed at it, least of all on a
small machine. If you need that, put a service such as Cloudflare in front of
it, or keep the ports closed and reach it over a VPN.

### Design changes still to make

- **Auth gateway on by default.** A new route starts with it off, so routing
  an app publishes it.
- **A second factor for domain accounts.** A password alone is the weakest
  part of signing in from the internet.
- **Limits on guessing that cannot be turned against you.** Wrong guesses
  are counted per domain account and per app's passcodes, so anyone who knows
  a username, or an app's address, can keep its limit reached and lock real
  visitors out. Remember a browser that has signed in to a domain account,
  and count its wrong guesses separately: strangers guessing at that account
  then stop only sign-ins from new browsers.
- **Passcodes that expire.** Six characters is the minimum, which is the one
  secret here short enough to guess. Make a passcode expire after a time set
  by its length: the shorter it is, the sooner.
- **A smaller blast radius.** The gateway service can start a sign-in to any
  app as any of its accounts, and Traefik holds a DNS token. Run both
  containers read-only, without root and without capabilities, and document a
  token limited to the one zone.
- **A way to get security updates.** Traefik's image is pinned by digest;
  nothing says when it needs a newer one.

### Still to verify

- **The admin page** cannot be reached through port 443, under any host name
  or path.
- **Header stripping** holds against other spellings of a header's name, such
  as another case or underscores for dashes.
- **The sign-in flow:** cookie flags, the check on the return address,
  one-time codes, and the origin check on every form.
- **A visitor's address** cannot be forged with a forwarded header.
- **Browser hardening:** HSTS and the usual response headers.

## Working on it

The gateway looks like kelso-ui because it uses kelso-ui's files. Those in
`shared-ui/files/` at the top of the repo are copied to the same path under
`gw/` and under kelso-ui's `ui/`: the stylesheets and themes,
`static/js/confirm.js` and `graphs.js`, the fonts, `templates/shared.html`,
and `icons.py`, `stripes.py`, `themes.py` and `paths.py`. Edit them there,
run `shared-ui/sync.py`, and look at both apps. `gw.css` holds only what the
gateway adds.

Use `dev.sh`, which keeps the virtualenv out of `gw/`:

```bash
apps/net.klso.kelso-gw.klso/dev.sh test
```

To look at the pages with made-up data, over plain http:

```bash
apps/net.klso.kelso-gw.klso/dev.sh preview visitor
```

```bash
apps/net.klso.kelso-gw.klso/dev.sh preview admin
```
