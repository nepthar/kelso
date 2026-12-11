#!/usr/bin/env bash
# Installs docker, uv and kelso on Ubuntu, Raspberry Pi OS or Debian, then runs
# `kelso system init --yes --web`, which ends with an address to open in a browser.
# docs/install.md lists the same steps to run by hand.
#
# Safe to paste again after a failure: it skips what is already installed. On
# an existing ~/kelso it only brings kelsod and kelso's own apps up to the kelso
# it installed.
set -euo pipefail

# The kelso to install: a tag or branch of the repo. `latest` is a tag moved to
# each release as it is cut.
KLSO_VERSION="${KLSO_VERSION:-latest}"

say() { printf '\n==> %s\n' "$*"; }
refuse() { printf 'install.sh: %s\n' "$*" >&2; exit 2; }

# In a function, called on the last line: a download cut short runs nothing.
main() {
  local guide="https://github.com/nepthar/kelso/blob/$KLSO_VERSION/docs/install.md"
  [ "$(uname -s)" != Darwin ] || refuse "this script does not set up macOS. See \"macOS with Docker Desktop\" in the install guide: $guide#macos-with-docker-desktop"
  [ "$(id -u)" -ne 0 ] || refuse "run this as the user kelso should run as, not root; it uses sudo where it needs to."
  command -v sudo >/dev/null || refuse "sudo is not installed."
  command -v apt-get >/dev/null || refuse "this script knows apt only (Ubuntu, Raspberry Pi OS, Debian). Follow the install guide by hand: $guide"
  [ -d /run/systemd/system ] || refuse "this machine does not run systemd. Follow the install guide by hand: $guide"

  local user joined_docker=no
  user="$(id -un)"

  if ! command -v git >/dev/null || ! command -v curl >/dev/null || ! command -v openssl >/dev/null; then
    say "Installing git, curl and openssl"
    sudo apt-get update </dev/null
    sudo apt-get install -y git curl openssl </dev/null
  fi

  if ! command -v docker >/dev/null; then
    say "Installing docker"
    curl -fsSL https://get.docker.com | sudo sh
  fi

  if ! id -nG "$user" | tr ' ' '\n' | grep -qx docker; then
    say "Adding $user to the docker group"
    sudo usermod -aG docker "$user"
    joined_docker=yes
  fi

  export PATH="$HOME/.local/bin:$PATH"
  if ! command -v uv >/dev/null; then
    say "Installing uv"
    curl -LsSf https://astral.sh/uv/install.sh | sh
  fi

  say "Installing kelso ($KLSO_VERSION)"
  uv tool install --force "git+https://github.com/nepthar/kelso@$KLSO_VERSION" </dev/null

  if [ -e "$HOME/kelso/config.toml" ]; then
    say "$HOME/kelso is already set up; bringing it up to $(kelso --version)"
    sudo -u "$user" -H env "PATH=$PATH" kelso system update --post </dev/null
    if [ ! -e "$HOME/kelso/var/run/net.klso.kelso-ui" ]; then
      printf '\nThe web UI is not set up. Choose its admin password, typed at a hidden prompt, and start it:\n'
      printf '  kelso config kelso-ui admin_pass=-\n  kelso start kelso-ui\n'
    fi
  else
    say "Setting up kelso in $HOME/kelso"
    # Through sudo, which reads $user's groups afresh: this shell started
    # before $user joined the docker group.
    # From the terminal, not this script's stdin: kelso asks before it starts
    # the web UI, and with no one to ask it stops there and says so.
    if (exec </dev/tty) 2>/dev/null; then
      sudo -u "$user" -H env "PATH=$PATH" kelso system init --yes --web </dev/tty
    else
      sudo -u "$user" -H env "PATH=$PATH" kelso system init --yes --web </dev/null
    fi
  fi

  if [ "$joined_docker" = yes ]; then
    printf '\nLog out and back in before using `kelso` in a terminal: a new login has the docker group.\n'
  fi
}

main "$@"
