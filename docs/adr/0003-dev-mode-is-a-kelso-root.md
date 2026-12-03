# Dev mode is a kelso root, and its differences live in one subclass

`kelso dev` runs a bundle in the dev root, a second kelso root under `var/dev`,
through the same load, start, stop and purge code as a loaded app. Whatever dev
does differently is either a value in the dev root's `Config` (where it lives,
its port and subnet pools, loopback addresses, no route providers) or a member
that `DevKelsoCtx` overrides on `KelsoCtx` (container label, compose file, port
binds, plain-text secrets, live folder bundles, host volumes bound by path).
Library code is handed a context and never asks which kind it is, so a new dev
difference is a new override, not a branch.

## Considered Options

- A parallel implementation (`prepare_dev`, its own port and subnet allocators,
  its own store and lock): what dev mode first was. Rejected because every
  change to loading or starting had to be made twice, and the two drifted.
- A dev root plus a `Workflow` record of flags on `Config`: tried next. It
  removed the duplication, but nine flags were read at 25 places in the
  library, so the library knew about modes after all and the differences were
  scattered through it.
- Keeping `var/dev/<app_id>/` as one folder per dev app: rejected because the
  path layout belongs to `Config`, and about 40 call sites would have had to
  ask the context for paths instead. The cost is that a dev app's state sits
  in several places under `var/dev`, as a loaded app's does under the root.
