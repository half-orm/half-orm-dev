# Team collaboration

Everyone works on clones of the same origin repository (see
[Concepts](../concepts.md#working-together)).

## A release, several developers

Whoever prepares the release creates it:

```bash
half_orm dev release create minor          # ho-release/1.4.0
```

Each developer then creates a patch, from any branch:

```bash
half_orm dev patch create 456-dashboard --release 1.4.0
# ... write Patches/456-dashboard/, apply, code, test, commit ...
half_orm dev patch merge
```

No `git pull` is needed first: every command that changes the origin
brings your branches up to date with it (see
[Concepts](../concepts.md#working-together)).

Another developer does the same with `789-reports`. When `456-dashboard` is
merged first, the next `patch apply` on `789-reports` replays it before
`789-reports`: each patch is developed on top of the release as it stands.
Nothing is written on `ho-patch/789-reports` meanwhile: it is its
developer's only.

## When the patch branch is behind the release

The release branch also carries the code of the merged patches: business
code and regenerated classes. To bring it into a patch branch:

```bash
git checkout ho-patch/789-reports
git merge ho-release/1.4.0
# conflicts in generated files: keep either side, `patch apply` regenerates them
half_orm dev patch apply
git add -A && git commit
```

`patch merge` requires it when needed: if regenerating the package on the
validation branch changes a file, the merge is refused, and the message gives
these commands.

## Reworking a merged patch

A staged patch that needs more work goes back to candidates:

```bash
half_orm dev patch unstage 456-user-auth
```

The patches staged after it were validated with it: they go back to
candidates too, and are merged again after it, which validates them again;
the ones staged before it stay. `ho-release/1.4.0` goes back to just before
the staging of `456-user-auth`, its branch is `ho-patch/456-user-auth` again
(checked out), and a patch branch that holds a patch put back is rebased
without it, as in an un-staging (see below). Not once the release has a
release candidate: a fix then goes in a new patch.

## Several releases at once

A patch release (1.3.6) and a minor one (1.4.0) can be prepared together,
but they reach production in order: a patch cannot be merged into 1.4.0
while 1.3.6 is in preparation, even empty, and `release promote` always
promotes the smallest release. A patch of 1.4.0 is applied on top of the staged patches
of 1.3.6, then of 1.4.0. When 1.3.6 reaches production, its promotion merges
it into `ho-release/1.4.0` and regenerates the code there.

Once 1.4.0 has a staged patch, which was validated without 1.3.6,
`release create patch` is refused, and so is a [hotfix](hotfix.md) (`release
hotfix`): either would reach production before it. `release create patch
--force-unstage` puts the staged patches of 1.4.0 back to candidates
instead, in the same push: `ho-release/1.4.0` goes back to where it was
before its first staging, and their developers merge them again once 1.3.6
is in production. A patch branch of 1.4.0 that holds another patch put
back to candidates (created after it was staged, or after a merge of the
release branch) is rebased without it; the others are left as they are,
and a detached branch is rebased when it is attached again. If a commit of
such a branch conflicts without the other patch in code you wrote, nothing
is done. The clone of each developer concerned follows at
its next `half_orm dev` command that changes the origin: `ho-staged/<id>`
becomes `ho-patch/<id>`, a rebased branch is moved to the origin's, with
the commits not pushed yet replayed on it (if they conflict, the command
stops and gives the `git rebase` to run). Then `patch apply` on it.
`release hotfix --force-unstage` does the same.

Once 1.4.0 has a release candidate, it is a production, deployed or not: the
next ones are its release candidates, then 1.4.0 itself. No release is opened
below it, `--force-unstage` or not. A [hotfix](hotfix.md) still goes
through: 1.4.0 keeps its staged patches and gets its own fix, if it needs
one, in its next release candidate (see
[Release candidates](staging.md#release-candidates)).

## Putting a patch aside

A candidate that will not make it into the release is detached, and attached
again later: see [Detached patches](detached-patches.md). At
`release promote prod`, the candidates still in the release are detached,
once you agree.
