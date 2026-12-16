# Set up a workstation for an existing Kelso host

Use the computer where you write the app. You can get to a working local
preview without the host's address, an account on it or anyone's SSH key.

## Install the tool

Check `kelso --version` first. If installed, run `kelso agent-help` and
skip the installation. Otherwise check for Git, uv and Docker with Compose.
On a Mac, start Docker Desktop first. On Ubuntu, follow the prerequisites
in `kelso agent-help install`, or in `docs/install.md` of the Kelso repository
if kelso is not installed yet. The host installer sets up
hosting services. On a workstation install the CLI directly.

Use the same release as the host where possible. Substitute `@latest` for
`@main` for a host following the release branch. Deploy refuses an older
major or minor release on the host.

```bash
docker info
docker compose version
uv tool install "git+https://github.com/nepthar/kelso@main"
kelso --version
kelso agent-help
```

## Prepare the local preview

Run `kelso root`. Reuse the existing workstation root. If Kelso reports it
is uninitialized, have the person run `kelso system init --yes` in their
own terminal and save the recovery phrase privately. It belongs to this
workstation. On a machine with systemd, init also tries to install the
service. On a Mac the CLI can preview an app without kelsod or the web UI.

With the workstation owner's approval, enable `dev_mode = true` at the top
level of `$(kelso root)/config.toml` (above the first table). Run
`kelso doctor` for local setup problems. Restricted apps require Docker 27 or newer.
Enable this only on the workstation. It pauses scheduled backups for the
whole host. Manual backups still work for ordinary apps. Kelso never backs
up apps loaded with `--dev`.

Continue with `kelso agent-help write-app`. Skip the SSH checks below
until the app is ready to share.

## Operator only, before the first deployment

Deploy uses SSH without prompts and needs rsync on both machines. Use the
SSH destination approved by the operator. Replace `closet` throughout.
If SSH asks for setup, have the operator finish it before deploying.

```bash
rsync --version
ssh -o BatchMode=yes closet 'rsync --version'
ssh -o BatchMode=yes closet 'PATH=~/.local/bin:$PATH; kelso --version'
ssh -o BatchMode=yes closet 'PATH=~/.local/bin:$PATH; kelso root'
```

Only the operator needs this access. A gateway login opens apps. It gives
no permission to deploy. The operator also needs the gateway provider tag
and the domain. A domain alone doesn't tell you which host to deploy to.
