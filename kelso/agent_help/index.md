# Driving kelso as an agent

Kelso runs apps on this machine. An app is loaded from a bundle (a `.klso`
folder or `.klso.md` file) and named by its app id. These pages describe the
kelso installed here; prefer them to the web.

For a new app on an existing host, start with `kelso agent-help workstation`,
then `kelso agent-help write-app`. The first works before `kelso system init`.
Keep the workstation's local preview and the host's live data separate.

## Rules that hold for every command

- **Results (a table, path or value) go to stdout;** progress, warnings and
  errors to stderr.
- **Exit codes.** 0: done. 1: failed, and something may have changed. 2: kelso
  refused before changing anything (a question it could not ask, or a usage
  error); the message names what to pass.
- **No terminal, no question.** A command that would ask `[y/N]` refuses with
  exit 2. Pass `--yes` once you have read what it is about to do.
- **Never pass `--human-yes` on your own.** It loads an app whose access
  card marks something DANGER, such as the docker socket or `privileged`. Show
  the operator those items and pass it only once they say to. In a terminal, a nonempty
  manifest diff also asks for confirmation. Without a terminal, updates
  print the diff and proceed unless access needs approval. Use `kelso diff
  <app> --json` to review changes before running an update.
- **Read the whole error.** A suggested command can discard data. If a name
  belongs to another app, choose a new id. Ask the operator before replacing
  an existing source, skipping a backup, resetting, purging or restoring.
- **Never handle secrets.** Do not read, print or pass secret values. A person
  sets them with `kelso secret set <name>` or `kelso config <app> --edit`.
- **Do not edit files under `var/` or `conf/`** in the kelso root; use
  commands. `config.toml` is the one file meant to be edited.

## Finding your way

```bash
kelso --version           # version and the git commit this install is from
kelso root                # the kelso root; everything lives under it
kelso status              # host, apps, routes, storage, last backup
kelso ps                  # loaded apps and services, with their state
kelso ps -a               # also unloaded apps with saved config or data
kelso list attention      # just the app ids that match, for another command:
                          # failed, exited, updateable, needs_config,
                          # needs_restart or needs_reload. Each is a filter
                          # too, as are running, stopped and down: `kelso
                          # list --help`
kelso status <app>        # one app: state, bundle, containers, routes;
                          # --json gives its status and lists
kelso diff <app>          # loaded → source manifest changes, also --json
kelso status <app> --all  # ...plus its access card, volumes and config
kelso logs <app> --tail 50
kelso doctor       # what is wrong on this host, with the fix for each;
                   # --json for {subject, message} records
kelso activity     # what kelso did recently; --show N prints a run's log
kelso repo list           # every app that can be started here
```

These do not show containers kelso did not start; `docker ps -a` does.

## Over ssh

Run kelso on another host with `ssh <host> '<command>'`. If that says `kelso:
command not found`, kelso is in `~/.local/bin`, which a non-interactive shell
does not add: prefix the command with `export PATH=$HOME/.local/bin:$PATH;`.
`kelso deploy` adds that itself.
