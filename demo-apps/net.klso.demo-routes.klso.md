# Routes Demo

Three routes: `main` (the bare subdomain), `sub1` (`sub1-<subdomain>.<domain>`
when assigned), and `host_only`, an admin route (host port until the operator
assigns a provider).

```toml klso_path="manifest.toml"
[app]
version      = "0.1.0"
display_name = "Routes Demo"
description  = "Publishes primary, secondary, and admin routes"
network_mode = "open"

[volumes]
# Ship the nginx config alongside the manifest and mount it read-only.
# kind = "app" resolves `src` relative to this bundle.
app = { kind = "app", src = "app", readonly = true }

[run.main]
image  = "nginx:1.31.9-alpine"
volumes = { app = "/etc/nginx/templates" }
healthcheck = "wget -q -O /dev/null http://127.0.0.1:8081/ || exit 1"
# The address the main route answers at, e.g. demo-routes.example.com.
env    = { KLSO_DOMAIN = "${klso.domain}" }

[run.main.routes]
# "main" is the bare subdomain; non-admin routes auto-assign to default_gateway_provider
main     = { port = "8081" }
# "sub1" will be "sub1-<subdomain>.<provider_domain>" when assigned
sub1     = { port = "8082" }
# admin: available to publish, but not auto-assigned
host_only = { port = "8083", admin = true }
```

One nginx server per route. The nginx image runs envsubst over `*.template`
files before nginx starts, filling in `${KLSO_DOMAIN}`, which the manifest maps
from `${klso.domain}`. Until a gateway provider is assigned, that domain is the
`kelso.localhost` placeholder.

```nginx klso_path="app/site.conf.template"
server {
    listen 8081;
    location / {
        default_type text/plain;
        return 200 'Hello from the server listening on the "main" route! This should be accessible by https://${KLSO_DOMAIN}\n';
    }
}

server {
    listen 8082;
    location / {
        default_type text/plain;
        return 200 'Hello from the secondary domain! This should be accessible at https://sub1-${KLSO_DOMAIN}\n';
    }
}

server {
    listen 8083;
    location / {
        default_type text/plain;
        return 200 'Hello from the route only accessible via host port\n';
    }
}
```
