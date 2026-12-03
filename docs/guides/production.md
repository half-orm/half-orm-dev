# Production

A production server holds a clone of the project in production mode. It
never commits, pushes or tags: it follows the origin, release by release.

## Set up a server

```bash
half_orm dev clone git@github.com:user/blog.git --production
```

The clone is marked as production (`.hop/production`), and its Git hooks
refuse commits, pushes and tags. The `ho-prod-X.Y.Z` branches are fetched,
for `upgrade` and `rollback`. Only these two commands are then available.

With `--no-create-db`, the database must already exist.

A production server never receives release candidates; a server that should
is a [staging server](staging.md) (`--staging`).

## Upgrade

```bash
half_orm dev upgrade
```

Run from `ho-prod` or a `ho-prod-X.Y.Z` branch, with a clean working tree.
`upgrade` fetches the origin, lists the releases newer than the database,
asks for the target (the latest by default), and applies the patches of each
release in order, on the existing data: nothing is dropped. A hotfix
(`1.3.5.post1`, see [Hotfix](hotfix.md)) is a release like the others. For each release
it checks out `ho-prod-X.Y.Z`, so the code matches the database.

```bash
half_orm dev upgrade --dry-run              # show what would be applied
half_orm dev upgrade --to-release 1.3.7     # stop at 1.3.7
half_orm dev upgrade --yes                  # no questions: all releases
```

### Before the first change

The database is saved first:

- with the `CREATEDB` privilege, as an instant **snapshot**: a copy of the
  database named `<database>_hop_snap_<version>`, created with
  `CREATE DATABASE ... TEMPLATE` (open connections are closed first);
- otherwise, as a **pg_dump** file `.hop/backups/<version>.sql`.

If a snapshot of that version already exists, a previous upgrade probably
failed: `upgrade` stops and says how to retry (`--force` replaces the
snapshot) or roll back first.

### Project dependencies

When a release of the upgrade changes the dependencies (`pyproject.toml` or
`requirements.txt`) and the project has a `.venv`, `upgrade` first copies
`.venv` to `.hop/backups/venv-<current version>`, then installs the target
release's dependencies, before the database backup and before any checkout.
If they cannot be installed, `.venv` is put back and the upgrade stops:
nothing was changed. The copy is removed with its `ho-prod-X.Y.Z` branch.

### If a release fails

`upgrade` stops at the failing release and prints the steps to restore the
previous state: the snapshot or the dump, the `ho-prod-X.Y.Z` branch of the
previous version, and `.venv` if it was copied.

## Roll back

```bash
half_orm dev rollback                       # to the previous version
half_orm dev rollback --to-version 1.3.5
```

`rollback` restores the database from a snapshot made by `upgrade` and checks
out the matching `ho-prod-X.Y.Z` branch. Only versions with a snapshot can be
targeted; a pg_dump backup is restored by hand (`psql -d <database> -f
.hop/backups/<version>.sql`).

Snapshots are kept until you drop them (`dropdb <database>_hop_snap_<version>`).
Each promotion to production (`release promote prod` or `hotfix`) keeps the
three latest `ho-prod-*` branches, which limits how far back `rollback` can
go.
