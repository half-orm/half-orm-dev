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
from it, as after any `promote prod`: their `patch apply` restores
`schema-1.3.5.post1.sql` before replaying their own patches, and the
promotion merges `ho-prod` into each `ho-release/*` branch, so that the code
of the fix reaches them.

If a release in preparation already contains a patch doing the same thing,
it now runs on a database that has the fix: make it idempotent, or detach it.

!!! warning "Not implemented yet ([#67](https://github.com/half-orm/half-orm-dev/issues/67))"

    Today the releases in preparation are rebuilt from `schema-1.3.5.sql`,
    without the hotfix.

!!! warning "Not implemented yet ([#72](https://github.com/half-orm/half-orm-dev/issues/72))"

    Today neither `promote hotfix` nor `promote prod` merges `ho-prod` into
    the `ho-release/*` branches: they only copy `.hop/` to them, and the code
    of the promoted release does not reach the releases in preparation.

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
