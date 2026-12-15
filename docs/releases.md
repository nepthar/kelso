# Cutting a Kelso release

Run these commands from the Kelso repository root. Stay on `main`.
**Only [`./release.sh cut`](../release.sh) advances the `latest` branch.**
Never create a tag named `latest`, merge into that branch by hand, rebase it,
force-push it or merge it back into `main`.

[Hosts following `latest`](install.md) see an update as soon as the branch
advances. Hosts following `main` see every change. A version tag pins a host
to that release. Fixes to bundled apps ship with Kelso too.

## Review what will ship

Start with a clean checkout. If someone has work in progress, leave it intact.
Fetch first because `log` and `pending` read local copies of the remote refs.

```bash
git status --short --branch
git fetch --no-prune origin
git switch main
git merge --ff-only origin/main
git worktree list
./release.sh log
./release.sh pending
git diff --stat origin/latest origin/main
```

Keep `latest` free of checkouts in all worktrees. The script moves the local
branch before asking to push. If local `latest` exists and differs from
`origin/latest`, inspect it for an unpublished release before continuing.
If `origin/latest` is missing in an established repository, check the remote
and fetch configuration. The script treats a missing ref as a first release.

## Prepare the version on main

1. Choose a new version above the last release. Use `X.Y` for a regular
   release and `X.Y.Z` for a point release. For example, after `0.5` use
   `0.6` for the next regular release or `0.5.1` for a fix.
2. Set `version` in `pyproject.toml` without the `v`. Run `uv lock`, review
   the diff and land the version and lockfile changes on `main` through the
   usual review process. Skip the bump if the intended version is already
   on `main` and its tag is unused.
3. Fetch and fast-forward again. Confirm a clean `main` at `origin/main`,
   passing [checks](../.github/workflows/checks.yml) for that commit and
   GitHub CLI access to create a release. Review `./release.sh pending` again.
   The script checks the branch, clean tree and tag availability. It does
   not bump the version, enforce increasing versions or run tests.

## Cut and publish

```bash
./release.sh cut
```

Keep the version on the first line in the editor. Replace the suggested
commit list with release notes, or empty the file to cancel. To supply notes
directly, use `./release.sh cut -m "Release notes here"` instead.

The script creates a release commit, an annotated version tag and a local
`latest` branch pointing to the commit. It leaves `main` in place. Answer
`y` only when ready to publish. It pushes the branch and version tag, then
creates the GitHub release. Answering `n` leaves the local refs in place.

## Verify the release

Set `tag` to the version you just published. Compare the two commit IDs below.
They should match for the newest release. The tree diff should be empty.

```bash
tag=v0.6
git fetch --no-prune origin
git rev-parse origin/latest "$tag^{commit}"
git log --first-parent -3 --oneline origin/latest
git diff --exit-code origin/latest^2 origin/latest
gh release view "$tag"
```

Each release has two parents. The first is the previous release, so
`git log --first-parent origin/latest` lists releases back to the initial
empty commit. The second is the exact `main` commit shipped. The release
copies that commit’s tree. `pending` lists non-merge commits on `origin/main`
since that second parent.

## Recover an interrupted release

Set `tag` as above. Check the remote before changing local refs. Use
`--no-prune` here because a normal fetch can delete unpublished tags when
Git has tag pruning enabled.

```bash
git fetch --no-prune origin
git ls-remote origin refs/heads/latest "refs/tags/$tag" "refs/tags/$tag^{}"
git log -1 --format='%H %P %s' refs/heads/latest
git tag --points-at refs/heads/latest
```

- **Declined the push.** If the tag is absent remotely, the remote branch
  still points to the first parent of your unpublished local `latest`, and
  the second parent is the intended `main` commit, restore the local refs.
  Delete the local tag with `git tag -d "$tag"` only if it points to this
  unpublished commit. Skip deletion if Git already pruned the tag. Run
  `git branch -f latest origin/latest` to restore the local branch. Leave
  `main` alone. You can now run `cut` again.
- **Only one ref reached the remote.** Stop and compare the published commit
  with the intended release. Reconcile the missing ref with the maintainer
  before retrying. Never overwrite a published tag or rewind the branch.
- **Both refs landed but GitHub release creation failed.** Verify the tag and
  branch as above. If the GitHub release is missing, run only
  `git log -1 --format=%b "$tag" | gh release create "$tag" --verify-tag --title "$tag" --notes-file -`.
- **A published release needs a fix.** Fix it on `main` and cut a newer point
  release. Hosts may already have installed the previous one.
