# Kelso

Kelso is a small cloud you own: it runs apps on your hardware; an app says what
it needs and kelso provides it. **Pre-1.0, one operator: no users to migrate, no
backwards compatibility.** Delete old code paths instead of deprecating them,
and skip one-off upgrade scripts and compatibility code unless asked. That includes the
manifest format and the bundles in `apps/`: change the layout or bump an image
whenever a design wants it.

For database schema changes, use the existing migration system. In
kelso-gw, add the next numbered SQL file in `gw/migrations/`. Leave all
previous migrations intact, including the initial schema. Skip manual
SQL instructions.

## Philosophy

[The vision for Kelso](docs/vision.md) describes who we're building for.
Use these principles to choose between two designs.

- **Compute like it's 1997.** Hardware you own, data at home, your recovery
  phrase. Erase kelso and you still have a folder tree of Docker Compose
  projects and readable text files. No opaque state, no lock-in.
- **Small cloud, not hyperscale.** One kelso host, for a homelab or small
  business: no failover, multi-node scheduling or hundreds of users. Minutes of
  downtime for a backup or update are fine; corrupt data or an irreversible
  change is not. Trade uptime for simplicity and reversibility every time.
- **The operator might be upstairs.** One person can run the host for
  several people who use it and write apps. Someone can spend all afternoon
  building an app with `kelso start --dev`, then call upstairs to ask
  “Can you put this on the server?” Five minutes of the operator's help
  to review and publish it is a complete workflow. Keep the edit loop
  independent and make the handoff easy to review. The operator can run
  the command without giving the author or their agent access to the host.
- **Control without toil.** Separate *what* an app needs (its manifest) from
  *how* the host provides it (one-time host config).
- **As simple as possible, no simpler.** Folders, text files, append-only
  `logtab`, strict TOML, plain git repos. Refuse loudly with the exact fixing
  command rather than guess, retry or orchestrate: a failed `kelso update`
  names the `kelso restore` command; it doesn't roll back.
- **No surprises.** Trust is inspectable before and after: strict manifests, an
  app's access card shown before it loads, `kproxy` egress modes (`watch` /
  `ask` / `restrict`). Honest escape hatches (`[run.<unit>.compose]`), not
  hidden magic.
- **Copy, modify, share.** A bundle is a thin, visible layer on a Docker image,
  from a wrapped upstream app (AdGuard, Jellyfin) to a full app on a pinned
  runtime. Apps travel as files and git repos, not through an app store.
- **An agent drives; a human approves.** Every command, error and `agent-help`
  doc lets a shell agent act without guessing and a human review. The CLI
  (`--json` on some queries) is the interface; no MCP server. An agent never
  sees, invents or passes a secret: kelso generates `auto` secrets, and the
  operator enters manual ones in `kelso-ui` or `kelso config <app> --edit`.
  Bundle development runs through `kelso start --dev`.
- **Non-goals.** An app store or registry, Docker-in-Docker, a custom OS image,
  Kubernetes. Two workflows: **dev** on a workstation (macOS with Docker
  Desktop, or Ubuntu; no `kelsod`) and **hosting** on a kelso host (Ubuntu or
  Raspberry Pi OS, systemd, `kelsod`).

## Positioning

For the README, docs and UI.

- "Kelso: a small cloud you own." The next sentence may call it a platform:
  hosting tool, bundle format, dev workflow, gateway and metrics. Subtitle:
  "No sign-ups. No terms. No privacy policy. Run software like it's 1997."
- **For** someone who would set up Home Assistant: pastes a few commands, knows
  roughly what Docker is, isn't a sysadmin. **Not for** one-click app store
  shoppers, failover, Kubernetes learners, or people happy tending compose
  files by hand.
- **Lead with, in order:** (1) set up the machine once and every app fits;
  (2) best practices built in: encrypted backups, restore, updates that back up
  first, health and metrics, a gateway with sign-in; (3) it grows with you: a
  Pi, then backups to a NAS, then a gateway, domain and accounts, then `data` on
  a faster disk, and no app changes; (4) copy, modify, share: an app is a few
  files on an existing image, a repo is a folder pushed to git.
- **Agents get a section, not the headline.** Claim only what's true: an error
  says the next step; nothing hangs waiting on input; a dangerous load needs a
  flag a person approved; folders, text files and an activity log; an agent
  never sees a secret, and none is written unencrypted or taken as an argument;
  manifests are small and strict; exit codes are 0 done, 1 failed, 2 refused
  before changing anything.
- **Be plain about what kelso doesn't promise.** `docs/security.md` is the
  model: a fact, then what it means for the reader.

## How to work here

- **Smallest thing that works, first.** A function before a module, a module
  before a package. Happy path first; harden when a real problem shows up.
- **Refuse, don't orchestrate.** An unmet precondition raises an error naming
  the command that fixes it. No stop-and-restart, retry or workaround: this is
  the largest source of accidental complexity here.
- **Count the interruptions.** Before adding a role, approval screen or
  background job, walk through the simpler version. What would someone
  have to remember, how often would they need help, and can it wait?
  A first deployment can wait until dinner. A TV should play without
  calling anyone, and a scheduled backup should run while everyone sleeps.
  If the handoff keeps getting in the way, fix the part that costs time.
- **Extend, don't copy.** Before writing a function, test or helper, find the
  one that already does most of it and change that. Two near-identical blocks
  are one function with a parameter; tests that differ only in inputs are one
  `parametrize`d test; a repeated arrange block is a helper or fixture.
  Copy-and-tweak is how this codebase grows without need.
- **No design docs unless asked.** A doc written ahead of the code becomes a
  scope floor. One that is asked for describes what exists.
- **Question the premise.** If a question presupposes a design ("what should
  the index format be?"), say so and offer the version without it first.
- **After a structural change, say what it obsoleted** instead of building on
  top of it.
- **Delegate by shape:** this file, this signature, this size. Handing a
  subagent a document gets a document's worth of code.
- **Tests cost my token budget.** Don't run the full suite unless asked. Run
  one test or file when you need it to trust a change; none for cosmetic ones.
- **"Test it" means `./check.sh`.** It runs every unit suite in parallel
  without touching Docker, and prints only failures. Use `./check.sh docker`
  for the real-container integration tests (kelso-gw with a Bouncer relay,
  restic, and image resolution). Don't go to a live host unless asked, or
  unless the change touches what `docs/testing.md` says only a live host shows.
  Then name that part and ask.

## Conventions

- **Vocabulary.** A *bundle* is a `.klso` folder or `.klso.md` file: what you
  write, publish and load from. An *app* is what is loaded and running, named
  by its app id; commands act on apps. *Loading* creates `var/run/<app_id>/`
  (the bundle frozen under `app_bundle/`, plus its compose file); *unloading*
  removes it. `kelso` is the tool; `klso` is the bundle format (`KLSO_*`,
  `${klso.*}`). *AppSpec* is a manifest resolved for one app id. Display name:
  *Kelso*.
- **User-facing text says "app".** "Bundle" and "manifest" only for app authors
  and where the file itself matters (`load`, `backup`). Never "stack".
- **Comments are for surprises.** Code is always correct; comments rot.
  Default to none. Write one only when a competent reader could otherwise
  introduce a bug: a non-local constraint, outside behavior that surprises
  (docker recreates a missing bind source as root), or a deliberate deviation
  that reads as a mistake. Never narrate code, restate a name, justify a
  design, or record history or rejected alternatives.
  - Keep: `# No lock: a session can last hours and must not shut out stop or reload.`
  - Don't: `# A UDP connect sends nothing; it only makes the kernel pick a
    source address.` inside `lan_address()`.
- **No one-line docstrings.** Name the function well instead. A docstring only
  for a contract the signature can't show; a module docstring (≤3 lines) only
  to say what the module owns or leaves to others.
- **Errors** are `ValueError` / `RuntimeError` in plain English, for a person or
  agent to act on. When the fix is obvious, name it, as a command where there
  is one; a message clear on its own (`"a b" is not a valid app id`) needs
  nothing added. No error codes. Diagnostics are flat records, as text
  or `--json`: `doctor` and `check` give `{subject, message}`, with any fix named
  in the message; a `ConfigIssue` gives `{problem, fix}`.
- **Output.** A command's result (table, value, receipt) is `print()`ed to
  stdout. Narration goes through `logging` (`getLogger("kelso.…")`): stderr in
  the CLI, the activity log in a job. `kelso/lib` never prints. Prompts are
  `input()`.
- **Tests** never reach the docker daemon (`tests/conftest.py` enforces it) or
  run git (`git_stub` records commands and returns canned output). Doubles live
  in `tests/`, never `kelso/`, and production code has no test-only functions.
  A new case for tested behavior joins the existing test's `parametrize`; it
  doesn't get a new function. The suite runs in-process in ~20s: read
  `docs/testing.md` before adding a subprocess or a timeout. What needs a real
  daemon is `docker`-marked and runs in `./check.sh docker`.
- **Docker Desktop loses recreated folders.** On macOS, a bound folder that is
  deleted and remade, or renamed over, can fail the next start with `bind
  source path does not exist: /host_mnt/...` for up to an hour. After remaking
  one, stat it from a container (`show_to_docker`, on when `docker_in_vm()`).
  A change that deletes a run folder or relinks a loaded app's folders needs a
  live check on Docker Desktop: delete, then start, several times; it fails
  only sometimes.
- **Versions are `X.Y`** (`pyproject.toml`, tags `vX.Y`). Add `.Z` only for a
  point release. Read [Cutting a Kelso release](docs/releases.md) before
  changing `latest`. Only `./release.sh cut` advances this release branch.
- ruff: 88 cols, **2-space indent**, double quotes, py312. Run `uv run ruff
  check kelso tests` and `uv run ruff format --check kelso tests` before
  reporting done. Say which tests you ran, or that you ran none.

## Reviewing a branch

Review against the branch it was cut from (`devel` if it exists, else `main`).
Read the changed code, not just the diff. Run the unit suites (`./check.sh`)
and report it: the exception to the token-budget rule. Also run `./check.sh
docker` when the branch touches containers, restic, or image resolution. Look
for, in order:

1. **Bugs.**
2. **Trust.** What can each part reach, and is that the least it needs? Say
   what each guard stops. Kelso never reaches into an app's volumes or files.
3. **No stated purpose or a near-copy.** A file, flag, check or helper you
   can't justify in a sentence; code or tests that repeat another part with a
   small change.
4. **Bad modelling.** Flag combinations no caller uses; a feature with no
   single function to call; a value threaded through calls that belongs on an
   object already passed; a `str` or dict where an enum or named type fits.
5. **Not as simple as possible.** Code to delete, the long way round, hardening
   against what hasn't happened, a shape that blocks the roadmap's next step.
6. **Fit** with Philosophy and Conventions, names and comments included.
7. **Who waits, and how often?** A Docker call during a manual start may
   be cheap enough. The same delay on every page load matters. In a busy
   service, measure whether the work blocks unrelated requests too.

Say what was run where (tests, a live host, a browser) and what was only read.
A small wart is fine on `devel` when its fix is the next change, not on `main`.
Report most serious first: file and line, what goes wrong, the smallest fix.
Skip what ruff settles. Don't change code unless asked.
