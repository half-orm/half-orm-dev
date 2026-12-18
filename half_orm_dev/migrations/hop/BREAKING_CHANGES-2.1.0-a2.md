# half-orm-dev 2.1.0-a2 — Breaking Changes

## Nothing reaches production below a staged patch

A staged patch is validated (`patch merge` runs the tests) on top of the
releases in preparation below it, as they are at its merge. Until now,
something could still land below it afterwards, and reach production under
it without it ever being tested there. Some commands that went through are
now refused:

- `patch merge` into a release while a lower release is in preparation,
  **even an empty one** (until now: only one holding patches). Patches are
  staged in version order; an empty release can be promoted, which
  unblocks the higher one.
- `release create` of a lower level (1.3.6 while 1.4.0 has staged patches),
  and `release hotfix`: refused while a higher release has staged patches.
  The message lists them, and gives the command with `--force-unstage`.

`--force-unstage` puts those staged patches back to candidates, in the same
push as the new release: their release branch goes back to where it was
before its first staging, `ho-staged/<id>` becomes `ho-patch/<id>` again,
and their developers merge them again once the new release is in
production, which validates them on it.

## A release candidate is a production

Once 1.4.0-rc1 is published, the next productions are 1.4.0-rcN, then
1.4.0:

- `release create` below it (1.3.6) is refused, `--force-unstage` or not.
- `release hotfix` goes through: the hotfix goes on the servers of the
  current production, and 1.4.0 keeps its staged patches; a fix of 1.4.0,
  if needed, is a patch merged for its next release candidate.
- `release promote prod` takes 1.4.0 to production as its last release
  candidate: it is refused if a patch was staged since, or if a hotfix
  reached production since (its promotion merges it into 1.4.0). Run
  `release promote rc` first.

A release without a release candidate is promoted as before.

## Branches rewritten by half-orm-dev

Putting staged patches back to candidates takes them out of the release
branch: a patch branch that holds one of them (created after its staging,
or after a merge of the release branch) is rebased without it, in the same
push: its own commits are replayed, without the merges of the release
branch. A branch that holds none is left as it is. If a commit conflicts
without the other patch in code you wrote, nothing is done, and the message
names the branch and the files.

Your clone follows at your next half_orm dev command that changes the
origin: `ho-staged/<id>` becomes `ho-patch/<id>`, a rebased branch is moved
to the origin's, with the commits you had not pushed replayed on it. If
they conflict, the command stops, keeps your branch as it was, and gives
the `git rebase` to run. Then run `half_orm dev patch apply` on the branch,
and commit what it changes. The rewrites are recorded in `rewrites.toml`,
on `ho-state`.

A detached branch (`ho-detached/<id>`) is frozen: it is rebased when it is
attached again, by `release attach-patch`, if it holds a patch merged into a
release that the release it is attached to does not hold.

An older version of half_orm dev does not follow these rewrites: once a
clone has migrated the repository to 2.1.0-a2, the others install 2.1.0-a2
at their next command, as for 2.1.0-a1.

## New: `patch unstage`

```bash
half_orm dev patch unstage 456-user-auth
```

puts a staged patch back to candidates, to rework it. The patches staged
after it were validated with it: they go back to candidates too, and are
merged again after it; the ones staged before it stay. The release branch
goes back to just before the staging of the patch. Not once the release has
a release candidate.

## `patch merge` always makes a merge commit

`patch merge` no longer fast-forwards the release branch: each staged patch
is one merge commit on the release branch, with the patch's commits on its
second parent, and that merge is its `merge_commit` in the release file.
`git log --first-parent ho-release/X.Y.Z` shows one line per staged patch,
`git log --first-parent ho-prod` one per release. Nothing changes in the way
you work.

## All or nothing: `patch create`, `release hotfix`, `release attach-patch`

Like `release create` and `patch merge`, these commands now publish
everything in one atomic push: if someone pushes in between, nothing is
published, and the command says so: run it again. `patch create` reserves
the patch number with its tag `ho-patch/<number>` in that push: two
developers taking the same number can no longer both get it.
