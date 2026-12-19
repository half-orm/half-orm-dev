# half-orm-dev 2.2.0-a1 — Breaking Changes

## `half_orm dev recover` is gone

The commands of the development workflow now publish everything they change
in one atomic push: all of it is on the origin, or nothing is. An
interrupted command leaves nothing half published, so there is nothing to
recover. If someone pushes in between, or if the origin refuses, the command
says that nothing was published and your clone is put back as it was: run it
again.

`release create`, `release hotfix`, `release attach-patch`, `patch create`
and `patch merge` worked this way already. Now also:

- `migrate`: the state of the project, `ho-prod` and the release branches
  together. A repository can no longer say it is migrated while its branches
  are not;
- `release promote` (rc, prod, hotfix): the branches, the tag, `ho-prod-X.Y.Z`
  and the state of the project together;
- `patch detach`, and the renaming of the branch by `patch merge`
  (`ho-patch/<id>` to `ho-staged/<id>`), which came after the merge, in a
  push of its own;
- `revert-migration` (below).

`set-git-origin` still makes several pushes, and reports those that fail.

**Before you upgrade**: if an earlier version stopped in the middle of a
command and asks you to run `half_orm dev recover`, run it first, with that
version. If you have already upgraded, the commands that change the origin,
`migrate` included, stop; the message gives the version to install to finish.

Remove `half_orm dev recover` from your scripts.

## `revert-migration` puts the whole repository back

Since 2.1, `revert-migration` reverted the branches but forgot the state of
the project (`ho-state`): it said the migration was reverted while the
repository still asked for the new version. It now reverts `ho-state`,
`ho-prod` and the release branches, and deletes the tag of the migration, in
one push. It then names the version to install.

It is refused, and nothing is changed:

- for the migration from 2.0 to 2.1: half-orm-dev 2.0 does not know
  `ho-state`;
- when what the migration changed was changed since;
- as before, once a release has been promoted to production since the
  migration.

## `patch detach` takes the directory from the patch's own branch

`patch detach` always keeps the `Patches/<id>/` of the patch's branch, from
wherever you run it. Until now, run from the release branch, it could
replace it with an older copy; run from the branch of another patch, it
added a commit to that branch.
