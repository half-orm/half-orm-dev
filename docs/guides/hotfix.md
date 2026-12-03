# Hotfix

A hotfix corrects the version in production without waiting for the releases
in preparation. It is a release of its own, numbered after the production
version: the first hotfix of 1.3.5 is `1.3.5.post1`, the next one
`1.3.5.post2`.

## Reopen the production version

```bash
half_orm dev release hotfix
```

`release hotfix` recreates `ho-release/1.3.5` from the tag of the version in
production (`v1.3.5`, or `v1.3.5.post1` after a first hotfix), with an empty
`1.3.5-patches.toml`, and switches to it. Whatever version you name, the
version in production is the one reopened.

!!! warning "Not implemented yet ([#67](https://github.com/half-orm/half-orm-dev/issues/67))"

    Today the version reopened is read from `.hop/model/schema.sql`, which a
    hotfix does not move yet: after a first hotfix, it is still `X.Y.Z`.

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

From `ho-release/1.3.5`, once every patch of the hotfix is staged:

```bash
half_orm dev release promote hotfix
```

As `promote prod` does for a release, it merges the hotfix into `ho-prod`,
writes `1.3.5.post1.txt`, the schema and data of the new version
(`schema-1.3.5.post1.sql`, `data-1.3.5.post1.sql`, to which `schema.sql` now
points), tags `v1.3.5.post1`, creates the branch `ho-prod-1.3.5.post1`, and
deletes `ho-release/1.3.5`. You are left on `ho-prod`.

!!! warning "Not implemented yet ([#67](https://github.com/half-orm/half-orm-dev/issues/67))"

    Today `promote hotfix` writes `1.3.5.post1.txt` and tags `v1.3.5.post1`,
    but writes no `schema-1.3.5.post1.sql` nor `data-1.3.5.post1.sql`, leaves
    `schema.sql` on 1.3.5, and creates no `ho-prod-1.3.5.post1` branch.

## The releases in preparation

The hotfix is now part of production, so the releases in preparation start
from it: their `patch apply` restores `schema-1.3.5.post1.sql` before
replaying their own patches. The code of the fix reaches their branches with
`ho-prod`, merged into each `ho-release/*` branch.

If a release in preparation already contains a patch doing the same thing,
it now runs on a database that has the fix: make it idempotent, or detach it.

!!! warning "Not implemented yet ([#67](https://github.com/half-orm/half-orm-dev/issues/67))"

    Today the releases in preparation are rebuilt from `schema-1.3.5.sql`,
    without the hotfix. Whether `promote hotfix` merges `ho-prod` into the
    `ho-release/*` branches, or you do, is still to be decided.

## In production

```bash
half_orm dev upgrade
```

`upgrade` treats the hotfix as any release: `1.3.5.post1` comes after
`1.3.5` and before `1.3.6`. A server at 1.3.5 goes through `1.3.5.post1`
before reaching `1.3.6`, and `rollback` can return to either.

!!! warning "Not implemented yet ([#68](https://github.com/half-orm/half-orm-dev/issues/68))"

    Today `upgrade` lists `1.3.5.post1` but stops, as no
    `ho-prod-1.3.5.post1` branch exists; nothing is applied.
