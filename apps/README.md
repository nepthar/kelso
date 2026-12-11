# Apps

These are common app stacks maintained by kelso. `kelso system init` adds this folder
as the `staples` repo, so each one is a `kelso start <app>` away.

On a host this folder is `repos/staples`, copied out of kelso itself. Kelso
replaces it when it updates, so to change an app, copy it to `repos/local` and
change the copy.

Start with [kelso-ui](net.klso.kelso-ui.klso): it is kelso's web UI, and a big part of
how you interact with kelso once it is installed: the host's health, each
app's state and logs, routes, volumes, backups, cron and activity.

Most of these versions are the version of the docker image the app runs, so
an update here is an update of the app itself. kelso-ui, kelso-gw, mirror and adguard-pause are
kelso's own and carry their own versions.
