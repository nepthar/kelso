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
kelso config kelso-gw --edit     # domain, acme_email, dns_provider, dns_api_token
kelso start kelso-gw
kelso route add-provider home --kind kelso_gw   # domain: yours
kelso config <app> route.main=home
kelso restart <app>
```

The app is now at `https://<its subdomain>.<domain>`. Nothing is asked of
visitors yet: every app starts with **open** access.

Loading kelso-gw shows one DANGER item on its access card: it holds `kelso.sign_in`,
which lets it ask kelsod to start app sign-ins for apps whose bundle declares
`[sign_in]`. It never holds the admin socket.

On Docker Desktop a socket cannot be mounted into a container. Set
`sign_in_port = 9801` under `[kelsod]` in `config.toml`, restart kelsod, and
`kelso config kelso-gw sign_in_api_address=host.docker.internal:9801`.

A route can also send to another machine, or to something on this host that
is not a kelso app:

```bash
kelso route add nas 10.0.0.20:5001 --scheme https
kelso route remove nas
```

With `--scheme https` the destination's certificate is not checked. Every
manual route belongs to one app on the admin page, `manual`.

The certificate covers one level of names. For `tv.media.<domain>`, set
`kelso config kelso-gw extra_wildcards=media` (several, separated by spaces),
restart kelso-gw, and add the route as `tv.media`.

To use the domain on your own network, point `<domain>` and `*.<domain>` at
the kelso host's LAN address, in public DNS or in your network's own DNS. Some
routers refuse public names that resolve to private addresses ("DNS rebinding
protection"); the router's DNS settings have an exception list for that.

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

A visitor to an app with gateway access is sent to `https://auth.<domain>`,
types a passcode, and lands in the app. They sign out at the sign-in host's
front page, which signs that browser out of every app on the domain. A sign-in
ends after 14 days without a visit (`session_days`).

Wrong passcodes are limited: 5 a minute from one address on one app, and 20 a
minute on one app from everywhere (`sign_in_attempts_per_minute`,
`sign_in_attempts_per_minute_global`). While a limit is reached even the right
passcode is refused. Every attempt is one line in `kelso logs kelso-gw`.

## Working on it

```bash
cd apps/net.klso.kelso-gw.klso/gw
uv run pytest
```
