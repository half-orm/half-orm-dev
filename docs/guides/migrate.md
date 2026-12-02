# Upgrading half-orm-dev

The version of half-orm-dev a project uses is recorded in `.hop/config`
(`hop_version`). Every developer of the project and every server must run
that version, or a newer one followed by a migration.

## Upgrade and migrate

```bash
pip install --upgrade half-orm-dev
half_orm dev migrate
```

Run `migrate` from `ho-prod`, with a clean working tree. It runs the
repository migrations between the recorded version and the installed one,
updates `hop_version`, commits on `ho-prod` and syncs `.hop/` to every active
branch. Until the repository is migrated, `migrate` is the only command
available.

`half_orm dev` alone, in a repository that needs a migration, offers the same
migration: it switches to `ho-prod`, migrates, and returns to the branch you
were on.

Only one person migrates the shared repository; the others pull it and
upgrade half-orm-dev.

## Breaking changes

When the migration crosses a version with breaking changes, they are shown
before the question, and you must type `yes` (not just `y`) to go on:

```
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
  ⚠️  BREAKING CHANGES
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
...
Type "yes" to confirm you have read the breaking changes and want to proceed.
Proceed? [no]:
```

When the migration also moves halfORM to a new major version, the link to
halfORM's breaking changes is shown: your application code may have to
change.

## A repository newer than your half-orm-dev

If the repository requires a newer half-orm-dev than the installed one, every
command stops. On a development machine, `half_orm dev` installs the required
version and starts again; on a production server, nothing is installed
behind your back: install it yourself with
`pip install half-orm-dev==<version>`.

## Undo a migration

```bash
half_orm dev revert-migration
```

From `ho-prod`, `revert-migration` reverts the last migration on every branch
it touched (it finds them with the tag `ho-migration/<version>`). Call it
again to revert the one before. It is no longer possible once a release has
been promoted to production since the migration.
