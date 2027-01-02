# Write an app, run it here, deploy it to a host

Start with `kelso agent-help workstation`. For an existing app, look for a
bundle or an upstream image first. For an original web app, copy a folder you
can edit. This example makes a shared notebook for anyone at home. Substitute
your own unique app id and host name throughout.

## Start with a working form

Run `kelso repo list`. If the demos aren't installed, add them once.

```bash
kelso repo add github://nepthar/kelso/demo-apps --name demos
```

These paths assume the repo is named `demos`. Adapt the source path if
it was added under a different name. Copy the Comments demo to a **new**
folder. If the destination already exists, pick another name. The folder
name gives the app its id. Keep that id through future edits so Kelso can
find the same data. To change what people see, set `display_name` in
`[app]` and the address with `kelso config <app> subdomain=NAME`, and
leave the folder alone. A renamed folder is a new app with empty data,
and the old one's data and settings stay behind.

```bash
cd "$(kelso root)/repos/local"
cp -R ../demos/demo-apps/net.klso.demo-comments.klso com.example.notes.klso
cd com.example.notes.klso
```

Read `manifest.toml` and `app/server.py`. The server already saves entries
in SQLite under `/data`, listens on `0.0.0.0:8080` and has a healthcheck.
Change the display name and description. Set `network_mode = "restrict"`
in `[app]`. This example needs no outbound destinations. Give `[run.main]`
a memory limit suitable for the host, such as `mem_limit = "256m"`.

Keep code in the read-only `app` volume. Keep the database and anything
the person would miss in `data`. Use `temp` for things you can recreate.
Kelso provides no database service. Use a file under `data`, or add a
database as a second `[run.<unit>]` container with its own `data` volume.
Keep tool output, virtual environments and secrets out of the source folder.
Pin image versions. If the app needs packages, lock their versions and make
sure it can start with an empty cache. See `kelso agent-help restricted`
for connections. The copied manifest is all a simple web app needs.
`kelso agent-help manifest` is the reference for every key. Look up the
section you need there and skip the rest.

A shared app with a single web page needs only its `main` route. The gateway
can ask people to sign in without any support from the app. Read
`kelso agent-help sign-in` when the app needs to know who signed in.

## Preview and edit on the workstation

Run these from inside the new bundle folder. Keep the path explicit.

```bash
kelso check ./
kelso status ./ --all
kelso start --dev ./ --wait
kelso status com.example.notes
```

This local run is the preview. A host has no staging copy of an app, so
finish here before you deploy. Kelso skips development apps in every
backup. Keep your edits in version control and use disposable test data.

Fix problems reported by `check`. Warnings are guesses worth reviewing.
Open the printed local URL and save a sample entry. Edit the app and show
the person the result. Repeat as often as needed.

| Change | How to see it |
| --- | --- |
| A file the server reads on each request | Refresh the browser. |
| Python code read at startup | `kelso restart com.example.notes` |
| A setting changed with `kelso config` | `kelso restart com.example.notes` |
| The manifest at the same version | `kelso reload com.example.notes` keeps the dev links. |

A saved config value takes precedence over a new default. `kelso config
com.example.notes` shows where each value came from. Use `kelso config
com.example.notes --unset NAME` to follow the default again.

To pick up tomorrow, return to the same folder, check `kelso status
com.example.notes` and run `kelso start --dev ./ --wait` if needed.
Open the local URL after a restart. Check that the sample entry is still
there. Run `kelso check ./` once more. A single-file `.klso.md` bundle has
no folder to link. Use `kelso start <path>` and `kelso load <path>` after
edits to one of those.

## Hand the app to the operator

This is a good place to stop if the person writing the app has no host
access. Give the operator the bundle folder, its full path and app id, what
changed, the requested address and audience, any new access or settings,
and how to check the result. A local preview's sample data stays local.
The operator can run the next steps on a workstation with access to the host.

For example, send the folder with this note, filling in the real details.

> Please publish `com.example.notes.klso` at `https://notes.example.com`
> for anyone at home. It stores notes in `data`. No host folders, secrets
> or outgoing connections needed. I saved a note and restarted locally.
> From inside the folder on your workstation, review `kelso status ./ --all`
> and run `kelso deploy ./ closet`. Save a note on the site to check it.

## Operator handoff

1. Review the bundle and access card. Use the destination checks in
   `kelso agent-help workstation` if this is your first deploy.
2. Deploy from inside the reviewed bundle on your workstation.
3. On the host, check the route and backup. Return the working link.

### Deploy from the workstation

For this example the operator has already set up the `home` gateway provider
for `example.com` on `closet`. Check the intended host, provider and app id
with the operator. For the first deployment, confirm where new routes go
by default (`default_gateway_provider` in the host's `config.toml`).
If that would publish somewhere unexpected, stop here. Agree on any new
host volume bindings before deploying. Deploy checks the copied bundle
against the host's settings. If anything required is missing, deploy
lists what to set and exits. A running app stays up.

```bash
kelso deploy ./ closet
```

Deploy copies the manifest and the contents of `app` volumes to the host's
local repo. It starts a new app or backs up and updates the existing one
from the same source. Deploy starts even a previously stopped app.

On redeploy the host compares the uploaded manifest with its loaded copy.
Declining the update leaves the upload in the local repo and the loaded
app untouched. Run `kelso diff com.example.notes` on the host to review
it again. The diff covers manifest properties only. Files in app volumes
and newer builds of the same image can change without a manifest edit.

### Check the link and backup on the host

Run the following **on the host**, using the full id. See `kelso agent-help`
for running commands over SSH.

```bash
kelso status com.example.notes --all
kelso config com.example.notes route.main
```

If status reports that route publication failed, the app can still be
running. Resolve the reported problem, retry `kelso start com.example.notes`
and check status again. A host port alone is not the household HTTPS link.

If `main` needs the provider `home` and has no other assignment to keep,
run `kelso config com.example.notes route.main=home` and
`kelso restart com.example.notes`. A route assignment replaces the list of
providers. Do not add an Internet grant on kelso-gw's Apps page.
A route not marked `admin` starts open to Anyone on the local network, which
suits this shared notebook. Check for any other
publication paths before describing the app as LAN only.

Use the actual subdomain shown by `kelso status`. Open
`https://notes.example.com` from another device at home. Expect the
app without a certificate warning or a gateway prompt. Save an entry on
the host and refresh. If the link fails, use `kelso agent-help troubleshoot`.
A running container alone doesn't establish that the address works.

In the `kelso status com.example.notes --all` output, check that the volume
holding the entry is included in the next backup. A host folder needs its
own backup. For a bulk volume, agree on the choice with the operator before
turning it on with `kelso config com.example.notes backup.<volume>=on`.

```bash
kelso backup
kelso backup run com.example.notes
kelso backup list com.example.notes
```

The backup briefly stops the app. Check that it comes back, the entry is
still there and the schedule and destination are as intended. Report the
working link, who can open it, and the actual backup id. Say which checks
are still outstanding if someone else has to do them.

## The next change

Preview it locally, hand over the same folder and run the same deploy
command. Keep the id and volume names. Record the backup id printed by the
update. Check the same HTTPS link and the entry saved on the host.

To go back, have the operator choose a backup and confirm its time.
On the host, stop the app, run `kelso restore com.example.notes <backup-id>`,
then `kelso start com.example.notes --wait`. This brings the app and its
backed-up data back together. Entries made after that time disappear from
the restored app. Check the link again. The workstation still holds your
edits, so fix them before deploying again.

To take the app down, the operator runs `kelso stop com.example.notes` on
the host. `kelso rm com.example.notes` then unloads it and keeps its data
and settings. Ask before adding `--reset` or `--purge`, which delete them.

## When deploy stops partway

- **The app needs config or a host volume.** If deploy lists missing
  settings after copying the bundle, use the choices it gives for that host.
  Use `kelso config <app>@local NAME=VALUE --host <host>` for both first
  installs and updates. The `@local` selects the bundle just copied to
  the host's local repo. Plain `kelso config <app>` prefers the loaded
  manifest. Both write to the same settings, so changes to existing
  fields can affect the next start even if the update never runs.
  For `volume.<name>` the tag must exist in the host's `config.toml` first.
  For secrets have a person run `kelso config <app>@local --edit --host <host>`.
  Once the settings are in place, run the same deploy command again.
- **The host runs an older kelso.** Deploy refuses and copies nothing when the
  host's release is older than the one here, since it may not know everything
  the manifest uses. See `kelso agent-help upgrade` on the host.
- **The host has the app from somewhere else.** Deploy refuses and copies
  nothing. Check the source with the operator. Give a different app a new
  id and keep the existing app's data.

## What a clean local run does not prove

Docker Desktop on a Mac can hide file ownership problems that Linux shows.
Check that the app can write to its data volume on the host. If it can't,
check the container user, mount paths and `kelso logs com.example.notes`.
