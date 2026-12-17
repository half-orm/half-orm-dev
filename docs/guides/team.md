# Team collaboration

Everyone works on clones of the same origin repository. half-orm-dev reserves
patch numbers there, locks the shared branches while it changes them, and
keeps the state of the project in one branch, `ho-state`, checked out at
`.hop/` in each clone (see [Concepts](../concepts.md#working-together)).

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
merged first, its files land in `Patches/staged/456-dashboard/` on the
release branch. The next `patch apply` on `789-reports` reads them there and
replays `456-dashboard` before it: each patch is developed on top of the
release as it stands. half-orm-dev writes nothing on `ho-patch/789-reports`:
a patch branch is its developer's only, and pushing it is never in the way
of another developer's command.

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

## Several releases at once

A patch release (1.3.6) and a minor one (1.4.0) can be prepared together,
but they reach production in order: a patch cannot be merged into 1.4.0
while 1.3.6 still holds patches, and `release promote` always promotes the
smallest release. A patch of 1.4.0 is applied on top of the staged patches
of 1.3.6, then of 1.4.0. When 1.3.6 reaches production, its promotion merges
it into `ho-release/1.4.0` and regenerates the code there.

## Putting a patch aside

A candidate that will not make it into the release is detached, and attached
again later: see [Detached patches](detached-patches.md). At
`release promote prod`, the candidates still in the release are detached,
once you agree.
