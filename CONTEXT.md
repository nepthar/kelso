# Kelso

Kelso runs apps on hardware you own: an app says what it needs, and kelso
provides it.

## Language

### Places

**Kelso host**:
A machine that runs kelso apps for real, with kelsod keeping them up across
reboots. Where an operator manages apps.
_Avoid_: box, server, node

**Workstation**:
The machine where you write kelso app bundles and deploy them from. It has its
own kelso root, so an app runs there the way it would on a kelso host.
_Avoid_: laptop, dev machine, client

### Apps

**Kelso app bundle** ("bundle"):
A `.klso` folder or `.klso.md` file: what an author writes, publishes, and
loads from.
_Avoid_: package, stack, project

**Kelso app** ("app"):
What is loaded and running from a bundle, named by its app id. Commands act on
apps.
_Avoid_: stack, service, container

**App id**:
The reverse-domain name of an app, such as `net.klso.immich`; a unique suffix
such as `immich` stands for it.

**Loaded app**:
An app on a kelso host's working set: running, or meant to be ready to run.
What `kelso ps` and the web UI list, as opposed to every app the host's repos
offer.
_Avoid_: installed app

**Dev app**:
A loaded app whose app folders are linked to its bundle folder instead of
copied from it, so an edit to the bundle shows in the running app. Only on a
kelso root that allows dev apps, which a workstation's does.
_Avoid_: dev mode, live app, dev instance

**Load**:
Freeze a bundle into the kelso host's run directory so the app can start;
loading again picks up changes to the bundle.
_Avoid_: install, deploy

**Unload**:
Take an app off the working set, keeping its data and config.
_Avoid_: uninstall

**Remove**:
Unload an app and delete its temp and logs. An app that is removed always
leaves the working set; emptying the temp of an app that stays loaded is
cleanup.
_Avoid_: delete, uninstall

**Reset**:
Remove an app and empty every volume kelso holds for it, keeping its config, so
it next starts as it did when first loaded. Host volumes are the operator's and
are never touched.
_Avoid_: wipe, clear data

**Purge**:
Reset an app and delete its config, secrets and routes as well: nothing kelso
holds for it remains. Config only ever goes with the data, never alone.

**App resolution**:
Which app a name typed on the command line stands for: a loaded app, an app in
a repo, or none because several match.

**Run group**:
Which of six named groups an app starts in, in this order: `always`,
`service`, `network`, `early_app`, `app`, `late_app`. They stop in reverse. `always`
(kelso-ui) comes up with kelsod and stays up when every other app is stopped.
_Avoid_: start group, run level, tier

**Service**:
A loaded app in run group `always`, `service` or `network`: what other apps or
the network lean on. Every other loaded app is, in this sense, an *app*.
`kelso ps` leaves services out unless asked.

**Reload**:
Load a loaded app again from where it was loaded, restarting it if it runs.

**Up / down**:
Start or stop many apps in run group order, one direction only: `up` starts
and never stops anything, `down` stops and never starts anything. `up
services` starts only the services and `down apps` stops only the apps.
Neither touches run group `always`. kelsod runs `up` at boot.

**Stopped**:
An app the operator stopped with `kelso stop`. It stays stopped, through `up`
and through a reboot, until it is started by name. An app that is not running
for any other reason is *down*, and `up` starts it. An update that fails
part-way leaves its app stopped in the same way, and failed.

**Failed**:
An app kelso tried to start and could not, until a start or a stop of it
works; or one that is unhealthy, partly down, or went down by itself after
running. An app nobody tried to start is *down*, not failed. `up` tries a
failed app again.
_Avoid_: crashed, broken

### Configuring apps

**App config**:
Everything an operator sets on one app, each under one name: its own config
values (no dots), and `route.<name>`, `volume.<name>`, `backup.<name>` and
`network.mode`.
_Avoid_: settings, options, env

**Secret**:
A config value kelso keeps encrypted and never accepts on a command line; it
is typed at a prompt or read from stdin, and shown only by revealing it. A
*host secret* is one `config.toml`
refers to, such as a gateway provider's password.
_Avoid_: password, credential

### Gateway

**Visitor**:
A person arriving at an app's route through the gateway.
_Avoid_: user, guest

**Access**:
An app's four switches inside `kelso-gw`, set on the admin page's Routes:
**auth gateway** (off, the gateway asks nothing and visitors reach the app's
own sign-in, if it has one; on, a visitor signs in to the gateway first, by a
passcode or a grant), **paused** (no one reaches the app), **Internet** (off,
a visitor from outside the LAN is refused before any sign-in) and **open and
login paths too** (with Internet and the auth gateway on, whether the internet
also gets the app's open paths, login paths and check). All start off. Owned
by the gateway, not the manifest or `kelso config`.
_Avoid_: auth mode, protection

**Sign-in method**:
A way a visitor proves something to the gateway: a passcode or a domain
account.

**Passcode**:
A named secret that belongs to one app and has exactly one account mapping.
_Avoid_: PIN, share code

**Domain account**:
A username and password valid on the gateway's domain, with at
most one account mapping per app. The sign-in host's pages say "user" to the
visitor, who expects the word; code, logs, the admin page and docs do not.
_Avoid_: user, gateway user, login

**Grant**:
A domain account's account mapping for one app, as the admin page words it:
"grant johnny access to jellyfin as family".
_Avoid_: permission, role

**App account**:
An account inside an app, such as Jellyfin's `family`.
_Avoid_: user, connection

**Account mapping**:
What a sign-in means for one app: **sign in as** a named app account, or
**pass through** to the app's own login.
_Avoid_: rule, binding

**Unauthorized**:
A sign-in with no account mapping for the app. Not an outcome anyone sets.
_Avoid_: refused, denied

**Sign-in level**:
How the gateway makes an app treat a visitor as their mapped app account. One
per route of an app: **header** (the app trusts a header naming the app account) or
**session** (a bundle command starts an app session, and the gateway gives it
to the browser as cookies or browser storage). Apps without a `[sign_in.<route>]` section can still use gateway passcodes with **pass
through** (or act as a plain passcode door for apps with no login).
_Avoid_: auth mode, sign-in method

**App session**:
An app's own record that one visitor is signed in as an app account, started
by the gateway for that visitor alone. Some header-level apps start one
themselves from the header (Mealie). At the session level the gateway names
each one and asks the bundle's command to end it when the visitor signs out
(Jellyfin). A phone or TV app that signs in to the app itself has one the
gateway did not start; the gateway lets it through by the route's **check**
and cannot end it.

**Open path**:
A path of a route that skips gateway sign-in and reaches the app, which must
authenticate the request itself. `open_paths` in `[sign_in.<route>]`.
_Avoid_: skip path, unauthenticated path, bypass

**Login path**:
An open path where a client signs in to the app itself. The gateway counts
each request to one as a sign-in attempt. `login_paths`.

**Check**:
A path of a route the gateway asks whether a client's own app token is real,
so the app vouches for the client where the gateway cannot sign it in.

**Sign-in host**:
The gateway's own visitor-facing host on a domain, `auth.<domain>`, owned directly by `kelso-gw`. Where a visitor enters a
passcode or signs in to the domain, signs out, and is told when they are
unauthorized. The only place a visitor types a secret.
_Avoid_: login page, portal

**Visitor session**:
The gateway's record of one browser on one domain: either one domain sign-in
or a set of passcode sign-ins, one per app. Ending it signs the browser out of
every app on that domain.
_Avoid_: gateway session, login session
