# Kelso Gateway (kelso-gw)

One proxy for every app's routes, on ports 80 and 443, that can ask visitors
for a passcode before they reach an app. It is a kelso gateway provider: assign
an app's route to it and the app answers at `http://<name>.local`, and at
`https://<name>.<domain>` if you give it a domain.

Two containers. `proxy` is stock Traefik. `main` is the gateway service in
`gw/`: it reads the files kelso writes for each routed app, writes Traefik's
config, serves the sign-in host and the admin page, and answers Traefik's
question "may this request through?" for apps you put behind sign-in. Its
state is one SQLite database, `gateway.db`, in the `data` volume.

## Set it up

```bash
kelso start kelso-gw
kelso route add-provider lan --kind gateway     # domain: local
kelso config <app> route.main=lan
kelso restart <app>
```

The app is now at `http://<its subdomain>.local`. Nothing is asked of visitors
yet: every app starts with **open** access, so this alone is a LAN proxy.

Loading kelso-gw shows one DANGER item on its access card: it may read the
values other apps' `[sign_in]` sections reference, such as a proxy secret. It
reads them from kelsod over its own socket and never holds the admin socket.

On Docker Desktop a socket cannot be mounted into a container. Set
`gateway_port = 9801` under `[kelsod]` in `config.toml`, restart kelsod, and
`kelso config kelso-gw gateway_api_address=host.docker.internal:9801`.

## The admin page

```bash
kelso cmd kelso-gw admin-link
```

prints a link that works once, within 10 minutes, and signs that browser in
for 12 hours of use. There is no admin password: whoever can run kelso
commands is the admin. The page is HTTPS with a self-signed certificate, so
the browser warns the first time.

On it, each app has an access setting:

- **open**: the gateway asks nothing.
- **own**: the app signs visitors in itself. Treated as open; it marks the
  app as one you have thought about.
- **gateway**: a visitor must type one of the app's passcodes.

A passcode has a name and one meaning: **sign in as** an account in the app
(for apps whose bundle has a `[sign_in]` section at the `header` level), or
**pass through** to the app's own login. Deleting a passcode or changing its
value signs out everyone who used it.

## What a visitor sees

A visitor to an app with gateway access is sent to the sign-in host,
`auth.local` or `auth.<domain>`, types a passcode, and lands in the app. They
sign out at the sign-in host's front page, which signs that browser out of
every app on that domain. A sign-in ends after 14 days without a visit
(`session_days`).

Wrong passcodes are limited: 5 a minute from one address on one app, and 20 a
minute on one app from everywhere (`sign_in_attempts_per_minute`,
`sign_in_attempts_per_minute_global`). While a limit is reached even the right
passcode is refused. Every attempt is one line in `kelso logs kelso-gw`.

Over `.local` nothing is encrypted, and the sign-in page says so. Use the
domain for anything that matters.

## A real domain, with HTTPS

kelso-gw gets one certificate for `<domain>` and `*.<domain>` from Let's
Encrypt by DNS-01: it proves you control the domain by writing a DNS record,
so no port has to be open to the internet and the domain can be one you use
only at home. The domain's DNS must be hosted at Cloudflare, the one provider
kelso-gw knows.

```bash
kelso config kelso-gw --edit     # domain, acme_email, dns_provider, dns_api_token
kelso route add-provider home --kind gateway    # domain: yours
kelso restart kelso-gw
kelso config <app> route.main=home,lan
kelso restart <app>
```

The token needs permission to edit the zone's DNS records. With `domain` set
and any of the other three missing, `proxy` refuses to start and its log says
which; `.local` routes are down too until it is fixed or `domain` is cleared.

To use the domain on your own network, point `<domain>` and `*.<domain>` at
the kelso host's LAN address, in public DNS or in your network's own DNS. Some
routers refuse public names that resolve to private addresses ("DNS rebinding
protection"); the router's DNS settings have an exception list for that.

Making the domain reachable from the internet is not kelso-gw's job, and an
app left **open** on it has nothing in front of it. The admin page lists
those.

## Working on it

```bash
cd apps/net.klso.kelso-gw.klso/gw
uv run pytest
```
