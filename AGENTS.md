# Kelso

Kelso is a small cloud you own: it runs apps on your hardware, where an app
says what it needs and kelso provides it. **Released as 1.0, but with one
operator: no users to migrate, no backwards compatibility.** Delete old code paths rather than
deprecating them. Don't write migration or compatibility code unless asked.
This covers the manifest format and the bundles in `apps/` too: change the
manifest's layout, or bump a bundle's image, whenever a design wants it.

## Philosophy

When two competing designs are on the table, use these principles to choose:

- **Compute like it's 1997 (sovereignty, zero lock-in).** Hardware you own,
  data at home, your recovery phrase. Erase kelso and you still have an
  organized, functional folder tree of Docker Compose projects and readable
  text files. Never introduce opaque state or vendor lock-in.
- **Small cloud, not hyperscale.** Designed for a single kelso host (homelab
  or small business), not failover, multi-node scheduling, or hundreds of
  concurrent users. A small operator can tolerate seconds — even fifteen
  minutes — of downtime for a backup or update; what they cannot tolerate is
  corrupt data or an irreversible change. Trade uptime for simplicity,
  coherence, and reversibility every time.
- **Total control without giving up ease of use.** Full ownership should not
  require sysadmin toil, and ease of use should not require a walled garden.
  Separate *what* an app needs (its manifest) from *how* the host provides it
  (one-time host config) so you keep both.
- **As simple as possible, and no simpler.** Folders, text files, append-only
  `logtab`, strict TOML, plain git repos. Refuse loudly with the exact fixing
  command instead of guessing, retrying, or auto-orchestrating (for example, a
  failed `kelso update` reports the failure and names the `kelso restore`
  command rather than auto-rolling back).
- **No surprises.** Trust is inspectable before and after running: strict
  manifests, an app's access card shown before it loads, and `kproxy` egress
  visibility (`watch` / `ask` / `restrict`). Safe defaults with honest escape
  hatches (`[run.<unit>.compose]`) rather than hidden magic.
- **Copy, modify, share.** A bundle is a visible management and modification
  layer on top of a Docker image — as thin as wrapping an upstream app
  (AdGuard, Jellyfin) or as involved as a full app on a pinned runtime image
  (Python, Rails). Apps are copied, modified, and shared as files and plain git
  repos, not shopped for in an app store.
- **An agent drives; a human approves.** Every command, error, and `agent-help`
  doc is written so a shell agent can act without guessing and a human can
  review and approve. The CLI (with selective `--json` on query commands) is
  the interface — no MCP server. Normal operation never requires an agent to
  see, invent, or pass a secret: kelso generates `auto` secrets, and the
  operator enters manual secrets in `kelso-ui` or `kelso config <app> --edit`.
  Bundle development runs through `kelso start --dev`, not loose workstation
  runtimes.
- **Non-goals & targets.** No app store or registry, no Docker-in-Docker
  packaging, no custom OS/ISO, no Kubernetes/failover orchestration. Two
  supported workflows: **dev** on a workstation (macOS with Docker Desktop or
  Ubuntu, no `kelsod`) and **hosting** on a kelso host (Ubuntu / Raspberry Pi
  OS with systemd and `kelsod`).

## Positioning

How kelso describes itself in the README, docs and UI.

- **Name and line.** "Kelso: a small cloud you own." The first sentence under
  it may call kelso a platform: it is the hosting tool, the bundle format, the
  development workflow, the gateway and the metrics. Subtitle: "No sign-ups.
  No terms. No privacy policy. Run software like it's 1997."
- **Who it's for.** Someone who would set up Home Assistant: fine pasting a
  few commands as long as they work, and knows roughly what Docker is. Not a
  sysadmin. Setup should be as easy as Home Assistant's, as near as we can get
  without shipping an OS image.
- **Who it's not for.** People who want a one-click app store, need failover
  or many concurrent users, are self-hosting to learn Kubernetes, or are happy
  tending compose files by hand.
- **What we lead with, in this order.**
  1. *Set up your machine once; every app after that just fits.* An app says
     what it needs, and kelso says how.
  2. *Best practices built in.* Coherent encrypted backups, restore, updates
     that back up first, health and metrics in the UI, a gateway with sign-in.
  3. *It grows with you.* Start on a Raspberry Pi. Point backups at a NAS when
     you get one. Add the gateway, a domain and accounts when family wants in.
     Move `data` onto a faster disk by stopping kelso, copying the folder and
     repointing a link. None of it changes an app.
  4. *Copy, modify, share.* An app is a bundle of a few files layered onto an
     existing container image. A repo is a folder pushed to git. Remixing
     someone's app is editing a text file.
- **Agents are not the headline.** Being easy for an agent to drive is expected,
  not a selling point, so it gets a section, not the top. What to claim there,
  and only while true:
  - Kelso doesn't leave you stranded: an error states the problem and the next
    step to fix or undo it.
  - No surprise hangs waiting on input; failures are fast and say why; a
    dangerous load needs a flag a person approved.
  - Everything is inspectable and unix-like: folders, text files, an activity
    log.
  - Secrets are cared for: an agent never sees one, kelso never writes one to
    disk unencrypted, and none is accepted as a command-line argument.
  - A manifest is small and strict.
  - Exit codes mean something: 0 done, 1 failed, 2 refused before changing
    anything.
- **Be plain about what kelso does not promise.** `docs/security.md` is the
  model: a technical fact, then what it means for the reader.

## How to work here

**Smallest thing that works, first.** A function before a module, a module
before a package. Build the happy path, then wait for a real problem before
hardening. Don't insure against events that haven't happened yet.

**Refuse, don't orchestrate.** When a precondition isn't met, raise an error
naming the command that fixes it — don't stop-and-restart, retry, or otherwise
work around it. This is the largest single source of accidental complexity in
this codebase.

**No design docs unless asked.** A doc written before the code becomes a scope
floor: every table wants filling, every decision log wants decisions, and a
subagent will implement all of it. When asked for one, it describes what exists.

**Question the premise.** If I ask something that presupposes a design ("what
should the index format be?"), say so and offer the version without it before
answering. My questions can ratify complexity I don't actually want.

**After a structural change, say what it obsoleted.** A layout change can make
an earlier decision pointless. Name it instead of building on top of it.

**Delegating to subagents:** constrain by shape — this file, this signature,
this size. Handing over a document produces a document's worth of code.


**Tests cost my token budget.** Don't run the full suite unless I ask for it.
Run a specific test or file only when you judge that one is needed to trust a
change; skip tests entirely for cosmetic ones.


## Reviewing a branch

Review the branch against the one it was cut from (`devel` unless told
otherwise). Read the changed code, not just the diff. Run the full suite
(`uv run pytest -q`) and report its result; this is the exception to "Tests
cost my token budget".

Look for these, in this order:

1. **Bugs.**
2. **Trust.** What can each part reach, and is that the least it needs? For
   every guard, say what it stops. Kelso never reaches into an app's volumes
   or files.
3. **Things with no stated purpose.** A file, flag, check or helper you can't
   justify in a sentence, or that repeats what another part already does.
4. **Bad modelling.** Flags whose combinations no caller uses; a feature with
   no single function to call; a value threaded through calls that belongs on
   the object already passed; a `str` or dict where an enum or a named result
   type fits.
5. **Not as simple as possible.** Code to delete, the long way round,
   hardening against what hasn't happened, or a shape that makes the
   roadmap's next step harder.
6. **Fit with the Philosophy and Conventions above**, names included.
7. **In a service that must be fast**: what blocks the event loop, measured.

Say what was run and where (tests, a live host, a browser), and what was only
read. A small wart is fine on `devel` when its fix is the next change; not on
`main`.

Report findings most serious first: file and line, what goes wrong, the
smallest fix. Skip what ruff settles. Don't change code unless asked.

## Conventions

- **Vocabulary.** A *kelso app bundle* ("bundle") is a `.klso` folder or
  `.klso.md` file: what you write, publish, and load from. A *kelso app*
  ("app") is what is loaded and running, named by its app id; commands act
  on apps. We refer to creating the stack in `var/run/<app_id>/` (the bundle
  frozen under `app_bundle/`, and its compose file) as *loading* the app; an app
  must be loaded before it runs. *Unloading* removes `var/run/<app_id>/`.
  `kelso` is the tool; `klso` is the bundle format (`KLSO_*`, `${klso.*}`).
  *AppSpec* is a parsed manifest resolved for one app id. The project's display
  name is *Kelso*; see Positioning.
- **User-facing text says "app".** Help text, CLI output, and the web UI say
  "app". "Bundle" and "manifest" are for app authors and for places where the
  file itself matters (`load`, `backup`). Don't call anything a "stack", and
  describe kelso the way Positioning does.
- ruff: 88 cols, **2-space indent**, double quotes, py312.
- **Comments: only what the code can't say.** Default to none. Write one only
  when its absence would let a competent reader introduce a bug — a non-local
  constraint (the caller holds this lock, this must run before X), surprising
  external behavior (docker recreates a missing bind source as root), or a
  deliberate deviation that reads as a mistake. Never to explain a design
  choice, justify wording, record an alternative you rejected, or restate a
  name. If the comment is longer than the code under it, it's the wrong
  comment. Existing files are more heavily commented than I now want — do not
  match their density.
- **Docstrings: one line.** A second only for a non-obvious contract (what it
  raises, what it assumes). No rationale.
- **Module docstrings** may run to a short paragraph when they orient a reader
  to something the file's contents don't show — what this module owns, and what
  it deliberately doesn't. Not a design record, not history.
- Errors are `ValueError` / `RuntimeError`, in plain English, for a person or
  an agent to act on. When the fix is obvious, the message names it, as the
  command to run where there is one. A message that is already clear on its
  own (`"a b" is not a valid app id`) needs nothing added. No error codes.
  Diagnostic views (`doctor`, `problems`, `ConfigIssue`) use a flat
  `{subject, problem, fix}` record rendered as text or `--json`, without error
  codes.
- **Output.** What a command produces -- a table, a value, a receipt -- is
  `print()`ed to stdout, so it can be piped. Everything else is narration and
  goes through `logging` (`getLogger("kelso.…")`), which the CLI shows on
  stderr and a job records in its activity log. Code under `kelso/lib` never
  prints. Prompts are `input()`.
- Tests must never reach the real docker daemon — `tests/conftest.py` enforces
  this. They don't run git either: `git_stub` records the commands and returns canned output. Test doubles live in `tests/`, never in `kelso/`.
- The suite runs in one process, in ~20s, and commands run in-process; see `docs/testing.md`
  before adding a test that spawns a subprocess or waits on a timeout. What
  cannot be tested without a real daemon is a live test, listed in that doc.
- **Docker Desktop loses recreated folders.** On a macOS workstation, a folder
  docker has bound that is deleted and made again, or renamed over, can fail
  the next start with `bind source path does not exist: /host_mnt/...` while
  the folder is there. Its VM trusts a name it has looked up for an hour, so
  after remaking one, stat it from inside a container (`show_to_docker`, on
  when `docker_in_vm()` is: on macOS). A change that deletes a run folder, or changes what
  a loaded app's folders link to, gets a live check on Docker Desktop: delete,
  then start, several times, because it fails only sometimes.
- Run `uv run ruff check kelso tests` and `uv run ruff format --check kelso tests`
  before reporting done. Don't report unrun tests as passing -- say which tests
  you ran, or that you ran none.
