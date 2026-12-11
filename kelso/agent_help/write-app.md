# Write an app, run it here, deploy it to a host

Before building an app from scratch, consider whether an open-source project
already publishes a Docker image (or an existing kelso bundle) that covers most
of what the user wants. A kelso bundle is a visible management and modification
layer on top of a Docker image: you can start from that image and layer custom
files (`app` volumes), config, commands, or a small sibling `[run.<unit>]`
sidecar on top without maintaining a custom image.

1. **Write the bundle** in `$(kelso root)/repos/local/`. Its file name is its
   app id: `com.example.notes.klso.md` is the app `com.example.notes`. The
   smallest bundle is one file:

   ````markdown
   # Notes

   ```toml klso_path="manifest.toml"
   [app]
   version      = "0.1.0"
   display_name = "Notes"
   description  = "A place for notes"
   network_mode = "open"

   [volumes]
   data = { kind = "data" }

   [run.main]
   image   = "ghcr.io/example/notes:1.4.2"
   volumes = { data = "/data" }

   [run.main.routes]
   main = { port = "8080" }
   ```
   ````

   `kelso agent-help manifest` is the full reference. Pin image tags to a
   version; `latest` is whatever the host pulled last. Give each run unit a
   `mem_limit` (`mem_limit = "256m"`): the host is often a small machine, and
   kelso sets no limit of its own. A route is HTTP or HTTPS;
   anything else (UDP, discovery, a raw TCP protocol) goes under
   `[run.main.ports]`. To let a gateway sign visitors in as the app's
   accounts, see `kelso agent-help sign-in`.

2. **Check it without running it:** `kelso check <path>` lists everything
   wrong with the bundle at once, each with its fix: manifest errors, files
   the manifest names that are missing, a start script that is not executable.
   It exits 1 on problems; its warnings are guesses to look at, not failures.
   `kelso status <path> --all` prints what the manifest resolves to.

3. **Run it:** `kelso start --dev <path> --wait` loads the bundle folder as a
   dev app and starts it. A dev app's folders are linked to the bundle folder,
   not copied, so an edit there shows in the running app without loading again.
   The kelso root has to allow dev apps: if it does not, the command refuses
   and names the line to add to `config.toml`, which is the operator's to add.
   If the app needs config or a host volume, the start refuses and names the
   `kelso config <app> NAME=VALUE` command for each; set them and start again.
   From there it is a loaded app like any other: `kelso status <app>` prints
   its URLs, `kelso logs <app> --tail 50` its output, `kelso stop <app>` stops
   it, and `kelso rm --purge <app>` removes it with its data. After editing
   `manifest.toml`, run `kelso load --dev <path>`, which restarts it. A new
   config `default` takes effect then, unless the value was set with `kelso
   config`: `kelso config <app>` says where each value comes from, and
   `kelso config <app> --unset NAME` goes back to the manifest's. A
   `.klso.md` bundle has no folder to link: run it with `kelso start <path>`
   and `kelso load <path>` after each edit. Fetch the printed URL to verify the
   app answers.

4. **Deploy it:** `kelso deploy <path> <host>` copies the bundle into
   the host's `repos/local`, then loads and starts it there, or updates it if
   that host already runs it from the same place. It copies everything in the
   `app` volumes, so keep virtualenvs, caches and other tool output out of them.

## When deploy stops partway

- **The app needs config or a host volume.** Deploy copies the bundle, then
  stops and lists what the app needs on that host, with the choices for each.
  Set each with `kelso config <app> NAME=VALUE --host <host>`: a config
  name, or `volume.<name>` for a host volume, whose tag must exist in that
  host's `config.toml` first. Then deploy again. A secret is for a person to
  set: `kelso config <app> --edit --host <host>`.
- **The host runs an older kelso.** Deploy refuses and copies nothing when the
  host's release is older than the one here, since it may not know everything
  the manifest uses. Upgrade kelso on the host; `kelso agent-help upgrade`.
- **The host has the app from somewhere else.** Deploy refuses and copies
  nothing. The message says where it was loaded from.

## What a clean local run does not prove

Docker Desktop on a Mac hides file ownership problems that Linux shows. A
container runs as whatever user its image sets; kelso does not change that.
Kelso makes each volume folder writable by any user, so an image that runs as
a non-root user can still write to its volumes, and files owned by root in a
volume on the host are normal for an image that runs as root. Never mount one
volume inside another's path. Check the app on a Linux host before
calling it done: `kelso ps` there should say `running`, and `healthy` if the
app has a healthcheck.
