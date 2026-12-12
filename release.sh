#!/usr/bin/env bash
# Releases kelso onto the `latest` branch. Each release is one commit whose tree
# is main's: its first parent is the release before, its second the main commit
# it ships. `git log --first-parent latest` is the list of releases.
set -euo pipefail

usage() {
  cat <<'EOF'
Usage: ./release.sh <command>

  log            the releases, newest first
  pending        what main has that latest does not
  cut [-m MSG]   release main as v<version in pyproject.toml>: makes the commit
                 and tag, then asks before pushing them and making the GitHub
                 release. Without -m, opens git's editor on the pending changes.
EOF
}

refuse() { printf 'release.sh: %s\n' "$*" >&2; exit 2; }

cd "$(dirname "$0")"

log() {
  git rev-parse -q --verify origin/latest >/dev/null || { echo "No releases yet."; return; }
  git log --first-parent --format='%h %ad %s' --date=short origin/latest
}

# The main commit the newest release shipped.
shipped() { git rev-parse -q --verify origin/latest^2 || true; }

pending() {
  local since
  since=$(shipped)
  git log --oneline --no-merges ${since:+"$since"..}origin/main
}

cut() {
  local message=""
  if [ "${1:-}" = -m ]; then
    message=${2:?-m needs a message}
  fi

  git fetch -q origin
  [ -z "$(git status --porcelain)" ] || refuse "the working tree has changes."
  [ "$(git branch --show-current)" = main ] || refuse "switch to main first."
  [ "$(git rev-parse HEAD)" = "$(git rev-parse origin/main)" ] \
    || refuse "main is not the same as origin/main; push or pull first."

  local version tag
  version=$(sed -n 's/^version = "\(.*\)"$/\1/p' pyproject.toml)
  [[ $version =~ ^[0-9]+\.[0-9]+(\.[0-9]+)?$ ]] \
    || refuse "pyproject.toml's version \"$version\" is not X.Y or X.Y.Z."
  tag="v$version"
  if git rev-parse -q --verify "refs/tags/$tag" >/dev/null \
    || [ -n "$(git ls-remote --tags origin "refs/tags/$tag")" ]; then
    refuse "$tag exists. Bump the version in pyproject.toml on main first."
  fi

  local parent
  if git rev-parse -q --verify origin/latest >/dev/null; then
    parent=$(git rev-parse origin/latest)
    [ "$(git rev-parse "origin/latest^{tree}")" != "$(git rev-parse "HEAD^{tree}")" ] \
      || refuse "main has nothing latest does not."
  else
    local empty
    empty=$(git hash-object -t tree /dev/null)
    parent=$(git commit-tree "$empty" -m "Releases of kelso")
    echo "No latest branch yet: starting it."
  fi

  local file
  file=$(mktemp)
  trap 'rm -f "$file"' RETURN
  if [ -n "$message" ]; then
    printf '%s\n\n%s\n' "$tag" "$message" >"$file"
  else
    {
      printf '%s\n\n' "$tag"
      pending | sed 's/^[0-9a-f]* /- /'
      printf '\n# Lines starting with # are dropped. Empty the file to stop.\n'
    } >"$file"
    local editor
    editor=$(git var GIT_EDITOR)
    sh -c "$editor \"\$@\"" "$editor" "$file"
  fi
  git stripspace --strip-comments <"$file" >"$file.clean" && mv "$file.clean" "$file"
  [ -s "$file" ] || refuse "empty message; nothing released."

  local commit
  commit=$(git commit-tree "HEAD^{tree}" -p "$parent" -p HEAD -F "$file")
  git tag -a "$tag" -F "$file" "$commit"
  git branch -f latest "$commit"

  echo
  git log --first-parent --format='%h %s' -n 3 "$commit"
  echo
  read -r -p "Push latest and $tag to origin? [y/N] " answer
  if [[ $answer =~ ^[yY] ]]; then
    git push origin "$commit:refs/heads/latest" "refs/tags/$tag"
    local notes
    notes=$(git log -1 --format=%b "$commit")
    if ! gh release create "$tag" --verify-tag --title "$tag" --notes "$notes"; then
      echo "Pushed, but the GitHub release was not made. To make it:" >&2
      echo "  git log -1 --format=%b $tag | gh release create $tag --verify-tag --title $tag --notes-file -" >&2
      exit 1
    fi
  else
    echo "Not pushed. To undo: git tag -d $tag, and move or delete the latest branch."
  fi
}

case "${1:-}" in
  log) log ;;
  pending) pending ;;
  cut) shift; cut "$@" ;;
  *) usage; exit 2 ;;
esac
