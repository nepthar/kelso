# Mealie - Recipe manager

> Mealie is a self hosted recipe manager, meal planner and shopping list with a RestAPI backend and a reactive frontend built in Vue for a pleasant user experience for the whole family. Easily add recipes into your database by providing the URL and Mealie will automatically import the relevant data, or add a family recipe with the UI editor. Mealie also provides an API for interactions from 3rd party applications. ~ https://github.com/mealie-recipes/mealie/

This kelso app runs mealie v3.32.0 with the sqlite backend.

Mealie builds absolute links (password resets, shared recipes) from `BASE_URL`,
so it has to be told the address it answers on. `${routes.main}` is that
address: the URL kelso publishes the `main` route at, which is only knowable
once the app is loaded and the route is allocated.

Upstream's compose sets `TZ`; this one does not. Kelso mounts the host's
`/etc/localtime` into every container, so mealie keeps the host's time without
being told what it is.

A gateway can sign visitors in as a Mealie account (`[sign_in]`, header level):
it names the account in `X-Forwarded-User`, which Mealie matches against a
user's username or email. Mealie believes that header only when it comes with
`proxy_secret`, so a browser that reaches Mealie's own port gets the normal
login. Mealie never creates an account from the header: make them in Mealie.

## manifest.toml
```toml klso_path="manifest.toml"
[app]
version      = "3.32.0"
display_name = "Mealie Recipe Manager (sqlite)"
description  = "Manage, save, share recipes and make shopping lists"
network_mode = "open"

[adv_config]
proxy_secret = { secret = true, default = "auto", desc = "Sent by a gateway with the header that names the account" }

[volumes]
data = { kind = "data", desc = "sqlite database, mealie state" }

[run.main]
image   = "ghcr.io/mealie-recipes/mealie:v3.32.0"
volumes = { data = "/app/data" }

[run.main.routes]
main = { port = "9000" }

[run.main.compose]
# Upstream's compose asks for this; mealie's importer is memory hungry.
mem_limit = "1000m"

[run.main.env]
ALLOW_SIGNUP = "false"
PUID         = "1000"
PGID         = "1000"
BASE_URL     = "${routes.main}"
REVERSE_PROXY_AUTH_ENABLED        = "true"
REVERSE_PROXY_AUTH_SIGNUP_ENABLED = "false"
REVERSE_PROXY_AUTH_SECRET         = "${proxy_secret}"

[sign_in]
level       = "header"
user_header = "X-Forwarded-User"
headers     = { X-Mealie-Reverse-Proxy-Secret = "${proxy_secret}" }
# Mealie reads the header on its login page only; anywhere else a signed-out
# browser gets the public group page.
entry_path  = "/login?redirect=${return_path}"
```
