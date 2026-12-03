# Staging server

A staging server runs the release candidates of a release before it reaches
production, so that it can be tried by its users on real data. It is set up
and upgraded as a [production server](production.md), with one difference:
it accepts release candidates, which a production server never does.

## Release candidates

A release candidate is a state of a release in preparation, tagged for
staging:

```bash
half_orm dev release promote rc
```

Run from anywhere in the repository, it promotes the smallest release in
preparation: it rebuilds the database from the production schema and applies
the staged patches of the release, then writes `1.3.6-rc1.txt` (the staged
patches and their merge commits) and tags `v1.3.6-rc1`. The release stays in
preparation: patches can still be merged into it, and a later
`release promote rc` tags `v1.3.6-rc2`.

A staged patch is never changed nor removed, so each candidate extends the
previous one, and the release extends its last candidate.

## Set up a staging server

```bash
half_orm dev clone git@github.com:user/blog.git --staging
```

As with `--production`, the clone is read-only (its Git hooks refuse commits,
pushes and tags) and only `upgrade` and `rollback` are available. The choice
belongs to the server: it is recorded in `.hop/staging`, which is not
committed.

!!! warning "Not implemented yet ([#69](https://github.com/half-orm/half-orm-dev/issues/69))"

    `clone` has no `--staging` option yet. The setting `allow_rc` read from
    `.hop/config` is shared by every clone, so it cannot tell a staging server
    from a production one.

## Upgrade

```bash
half_orm dev upgrade
```

On a staging server, `upgrade` lists the releases and the release candidates
newer than the database, in order:

```
1.3.5  <  1.3.6-rc1  <  1.3.6-rc2  <  1.3.6  <  1.4.0-rc1
```

and applies, for the target chosen, only what the database does not have
yet: from `1.3.6-rc1` to `1.3.6-rc2`, the patches added since rc1; from
`1.3.6-rc2` to `1.3.6`, those added since rc2, if any. The code is checked
out at the tag of the target. As in production, the database is saved first,
and `rollback` returns to a previous candidate.

The staging server keeps its own data from one upgrade to the next.

!!! warning "Not implemented yet ([#69](https://github.com/half-orm/half-orm-dev/issues/69))"

    `upgrade` never takes a release candidate as target yet, and moving
    between candidates has never been tried.

## Refresh from production

To try a candidate on the data of production, give `upgrade` a dump of the
production database:

```bash
# on the production server
pg_dump -f blog-prod.sql blog
# on the staging server
half_orm dev upgrade --from-dump blog-prod.sql
```

The staging database is saved, replaced by the dump (at the version of
production), then upgraded as usual. The staging server never connects to the
production database. Its own data is lost, except in the saved copy.

Production data may be personal or confidential: a staging server that
receives it needs the same protection as production, or a dump made
anonymous first.

!!! warning "Not implemented yet ([#69](https://github.com/half-orm/half-orm-dev/issues/69))"

    `upgrade` has no `--from-dump` option yet.
