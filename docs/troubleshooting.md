# Troubleshooting

The messages below are those half-orm-dev prints; most of them already give
the command to run. When in doubt, `half_orm dev` alone shows the state of the
repository, and `half_orm dev check` repairs its configuration.

## First steps

**"Configuration directory /etc/half_orm is not writable"**
halfORM keeps the connection settings of each database in
`HALFORM_CONF_DIR`, `/etc/half_orm` by default. Point it to a directory of
yours (`export HALFORM_CONF_DIR=~/.half_orm`) and run the command again; see
[Get started](get-started.md#before-you-start).

**A test passes once, then fails with "duplicate key value violates unique constraint"**
Tests run on the development database, and the first run left its rows
there. Clean up in the test (a fixture that deletes what it inserted), or
run `half_orm dev patch apply` to rebuild the database.

## Creating a patch

**"Repository has uncommitted changes. Commit or stash changes before creating patch."**
Commit or stash, then retry.

**A branch "is ahead of" or "has diverged from" the origin**
A command that changes the origin first brings your `ho-*` branches up to
date, but cannot decide for you when a shared branch (`ho-prod`,
`ho-release/*`) carries commits that are not on the origin, or when a branch
has diverged: only half-orm-dev commits on shared branches. To put the
branch back on the origin without losing anything:

1. Look at the commits that are not on the origin:
   `git log origin/<branch>..<branch>`.
2. Keep them on a branch of their own: `git branch keep-<branch> <branch>`.
3. On the branch, reset it to the origin:
   `git reset --hard origin/<branch>`. This also discards the uncommitted
   changes of the working tree; there are none, since the command refuses to
   run with them.
4. Run the command again.

The commits stay on `keep-<branch>`. Bring those you need into a patch
(`git cherry-pick <commit>` on its `ho-patch/*` branch), then delete it:
`git branch -D keep-<branch>`.

**"Patch number N is used by patch … "**
The number is reserved by another patch, named in the message. Resume it if it
is in a release in progress, attach it again if it is detached
(`release attach-patch`), or choose another number.

## Merging a patch

**"Must be on a patch branch to close."**
Run `patch merge` from `ho-patch/<id>`.

**"Tests failed! Cannot close patch with failing tests."**
The last lines of the pytest output follow. Reproduce on the patch branch:
`half_orm dev patch apply`, then `pytest`. Fix, commit, merge again.

**"Patch validation failed: the generated code is out of date."**
Regenerating the package on the validation branch changed files. Either
`patch apply` was not run after the last change, or the patch branch is behind
the release. The message lists the commands; when behind:

```bash
git checkout ho-patch/<id>
git merge ho-release/X.Y.Z    # in generated files, keep either side
half_orm dev patch apply
git add -A && git commit
half_orm dev patch merge
```

**"Cannot merge patch in release X.Y.Z. Lower release(s) have unmerged patches"**
Releases reach production in order. Promote the smaller release first, or
detach its patches.

**"Failed to merge ho-patch/<id> into ho-release/X.Y.Z … The merge was aborted"**
A conflict outside the generated files. The release branch is unchanged:
merge the release into the patch branch, resolve, commit, push, and merge
again.

## Promoting a release

**"ho-prod (production X.Y.Z) conflicts with ho-release/A.B.C"**
The promotion merges production into each release still in preparation, and
the code of the promoted release conflicts with the code of A.B.C in the
files listed. Nothing was pushed and the promotion was rolled back. Bring the
promoted release into A.B.C by hand, as the message says
(`git checkout ho-release/A.B.C && git merge ho-release/X.Y.Z`, resolve,
commit, push), then promote again.

**"Cannot promote hotfix: N candidate patch(es) remain"**
A hotfix ships only what is staged: merge the candidates
(`patch merge` on their branch), or detach them (`patch detach`).

**"No hotfix in progress"**
`release promote hotfix` promotes the production version reopened by
`release hotfix`; run that first. To publish a release in preparation, use
`release promote prod`.

## Shared branches

**"Branch 'ho-prod' is locked by another process."**
Another command holds the lock: wait and retry. A lock older than its timeout
is removed by the next command. If the process died, delete the tag named in
the message (`git push origin :refs/tags/lock-…` and `git tag -d lock-…`).

**"A previous sync operation was interrupted (crash or network failure)."**
or **"Sync partially failed."**
A `.hop/` sync across the branches stopped half-way. Run:

```bash
half_orm dev recover
```

It pushes the branches whose commit was made, cleans the others, and releases
the lock.

## Versions and migrations

**"OUTDATED half_orm_dev VERSION"** or **"This repository requires half-orm-dev X"**
The repository was migrated by a newer half-orm-dev. On a development
machine, `half_orm dev` installs it; on a production server, install it:
`pip install half-orm-dev==X`.

**"Command '…' is not available: migration required."**
Your half-orm-dev is newer than the repository: run `half_orm dev migrate`
(from `ho-prod`), or reinstall the version the repository uses. See
[Upgrading half-orm-dev](guides/migrate.md).

**"No such command"** for a command listed in this documentation
Commands depend on where you are (see [Commands](commands.md)). In a mirror,
half-orm-dev names the reference repository; see
[Git origin and mirrors](guides/git-origin.md#mirrors).

## Production

**"Snapshot '…_hop_snap_X' already exists"**
A previous `upgrade` probably failed. The message lists the choices: retry
with `--force`, restore the snapshot first, or drop it.

**"--from-dump is for staging servers only"**
A production server never replaces its database; only a server cloned with
`--staging` does (see [Staging server](guides/staging.md)).

**"Failed to apply release X.Y.Z … ROLLBACK INSTRUCTIONS"**
Follow the numbered steps: restore the snapshot or the dump, check out
`ho-prod-<previous version>`, put `.venv` back if it was copied.
