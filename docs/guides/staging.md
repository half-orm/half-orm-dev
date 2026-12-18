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

Once a release has a release candidate, it reaches production as its last
one: `release promote prod` is refused if a patch was staged since, or if a
[hotfix](hotfix.md) reached production since (its promotion merges it into
the release), and says to publish a new release candidate first. No release
is opened below it in the meantime.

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
out at the tag of the target, on a local branch `ho-prod-1.3.6-rc2`. As in
production, the database is saved first, and `rollback` returns to a
previous candidate. A production server never sees the candidates.

The staging server keeps its own data from one upgrade to the next.

## Refresh from production

To try a candidate on the data of production, give `upgrade` a dump of the
production database:

```bash
# on the production server
pg_dump --no-owner --no-privileges -f blog-prod.sql blog
# on the staging server
half_orm dev upgrade --from-dump blog-prod.sql
```

The dump is a plain SQL one, without the owners and privileges of the
production roles, which the staging server may not have. The staging
database is saved, replaced by the dump (at the version of production),
then upgraded as usual; `rollback` returns to the staging database as it
was. The staging server never connects to the
production database. Its own data is lost, except in the saved copy.

Production data may be personal or confidential: a staging server that
receives it needs the same protection as production, or a dump made
anonymous first.
