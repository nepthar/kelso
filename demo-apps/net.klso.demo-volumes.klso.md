# Volume Showcase

One volume of each kind: `app` (files shipped with the bundle, read-only),
`data` (persisted), `temp` (scratch), and `host` (a tagged host directory you
must bind before starting). The script just lists what got mounted.

Before starting it, declare a host volume and bind `files` to it:

```
kelso system host-volume --add files=/some/dir --readonly
kelso config demo-volumes volume.files=files
kelso start demo-volumes
kelso logs demo-volumes
```

```toml klso_path="manifest.toml"
[app]
version      = "0.1.0"
display_name = "Volume Showcase"
description  = "Demonstrates volumes and binding of a host directory"
network_mode = "open"

[volumes]
app   = { kind = "app", desc = "The contents of the ./app folder" }
state = { kind = "data", desc = "A data-type volume called state to store the state of this app" }
temp  = { kind = "temp", desc = "scratch space - no guarantee it will be persisted run to run"}
files = { kind = "host", desc = "Host directory to inspect, must be set before running", readonly = true }

[run.main]
image   = "alpine:latest"
cmd     = ["/bin/sh", "-c", "/demo/app/list_volumes.sh"]
volumes = { app = "/demo/app", state = "/demo/state", files = "/demo/host_files", temp = "/demo/tmp" }
restart = "no"
# ${klso.volumes} is this unit's volumes as "name:/path,name:/path". Kelso
# substitutes it here; the script reads it as an ordinary variable.
env     = { KLSO_VOLUMES = "${klso.volumes}" }
```

The script, extracted to `app/list_volumes.sh` and marked executable:

```bash klso_path="app/list_volumes.sh:+x"
#!/bin/sh
# KLSO_VOLUMES is "name:/guest/path,name:/guest/path", mapped in by the manifest.

date

echo "Hello, here are the volumes I was passed (from \$KLSO_VOLUMES)"

echo "$KLSO_VOLUMES" | tr ',' '\n' | while IFS=':' read -r name path; do
  echo
  echo "Volume '$name' mounted at $path:"
  ls -al "$path"
done
```
