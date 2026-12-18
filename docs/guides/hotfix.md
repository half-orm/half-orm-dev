# Hotfix

A hotfix corrects the version in production without waiting for the releases
in preparation. It is a release for production like any other, and the only
exception to the rule of one release in preparation per level (see
[Concepts](../concepts.md#patches-and-releases)). It is numbered after the production
version: the first hotfix of 1.3.5 is `1.3.5.post1`, the next one
`1.3.5.post2`.

## When to use it

An urgent fix is a patch release first. With 1.3.5 in production:

- **No patch release in preparation**: no hotfix is needed. Create one with
  `half_orm dev release create patch` (1.3.6), write the fix in it, and
  promote it with `half_orm dev release promote prod`. A minor or major
  release in preparation does not get in the way.
- **1.3.6 is in preparation with candidate patches only**: the fix can go
  into 1.3.6, which is then promoted. `promote prod` detaches its candidates,
  to be attached again to the next release
  (see [Fixing or abandoning a patch](../concepts.md#fixing-or-abandoning-a-patch)).
  A hotfix avoids disturbing that work.
- **1.3.6 is in preparation with staged patches that are not ready for
  production** (on trial in a release candidate, for instance): use a hotfix.
  A staged patch is never removed from its release, so promoting 1.3.6 would
  ship them with the fix.
- **1.4.0 has a release candidate**: no 1.3.6 can be opened below it, but a
  hotfix goes through. 1.4.0 then needs a new release candidate, which holds
  the hotfix, before it reaches production (see
  [Release candidates](staging.md#release-candidates)).

A change that production does not run (the README, documentation, an
example) needs neither: see [Quick-fix](#quick-fix-a-change-production-does-not-run).

## Reopen the production version

```bash
half_orm dev release hotfix
```

`release hotfix` recreates `ho-release/1.3.5` from the tag of the version in
production (`v1.3.5`, or `v1.3.5.post1` after a first hotfix), with an empty
`1.3.5-patches.toml`, and switches to it. Whatever version you name, the
version in production is the one reopened.

## Write the fix

The fix is written as any patch, from `ho-release/1.3.5`:

```bash
half_orm dev patch create 42-fix-rounding
# write Patches/42-fix-rounding/, then:
half_orm dev patch apply
git add -A && git commit
half_orm dev patch merge
```

`patch apply` rebuilds the database from the production version, so the fix
is developed and tested against what runs in production, without the patches
of the releases in preparation.

## Publish it

Once every patch of the hotfix is staged, from any branch:

```bash
half_orm dev release promote hotfix
```

It runs `promote prod` with the version `1.3.5.post1`: it refuses candidate
patches, replays the patches of the hotfix on the production schema, merges
the hotfix into `ho-prod`, writes `1.3.5.post1.txt`, the schema and data of
the new version (`schema-1.3.5.post1.sql`, `data-1.3.5.post1.sql`, to which
`schema.sql` now points), tags `v1.3.5.post1`, creates the branch
`ho-prod-1.3.5.post1`, and deletes `ho-release/1.3.5` and the `ho-staged/*`
branches of the hotfix. You are left on `ho-prod`.

## The releases in preparation

The hotfix is now part of production, so the releases in preparation start
from it, as after any `promote prod`: their `patch apply` restores
`schema-1.3.5.post1.sql` before replaying their own patches, and the
promotion merges `ho-prod` into each `ho-release/*` branch, so that the code
of the fix reaches them.

If a release in preparation already contains a patch doing the same thing,
it now runs on a database that has the fix: make it idempotent, or detach it.

## In production

```bash
half_orm dev upgrade
```

`upgrade` treats the hotfix as any release: `1.3.5.post1` comes after
`1.3.5` and before `1.3.6`. A server at 1.3.5 goes through `1.3.5.post1`
before reaching `1.3.6`, and `rollback` can return to either.

## Quick-fix: a change production does not run

A typo in the README, a documentation page, an example: such a change needs
no patch, no release and no version. Write it on a branch of your own,
based on ho-prod, and hand it to `quick-fix`:

```bash
git switch -c fix-readme ho-prod
# edit, then:
git commit -am "README: fix the crontab example"
half_orm dev quick-fix
```

Under the ho-prod lock, once every branch is up to date with the origin,
`quick-fix` fast-forwards ho-prod to your branch, merges ho-prod into every
release in preparation (`ho-release/*`), pushes them all at once, and
deletes your branch. You are left on ho-prod. A patch in preparation gets
the change when it is merged into its release.

It refuses, with nothing changed:

- a branch named `ho-*`, or a detached HEAD;
- a branch that is not based on the latest ho-prod: `git rebase ho-prod`
  first;
- a change of the files of half_orm_dev: `Patches/`, `.hop/`, and the
  generated files of the package (`ho_baseclasses.py`, `ho_typeddicts.py`,
  the `__init__.py` files). A change of the database or of the generated
  code is a patch;
- a change that conflicts with a release in preparation, or a push the
  origin refuses: every branch, local or on the origin, is left as it was.

There is no version and no tag. Production servers run the frozen
`ho-prod-X.Y.Z` branches, not ho-prod: the quick-fix reaches them with the
next release. It is therefore not the way to correct code running in
production; that is a hotfix.
