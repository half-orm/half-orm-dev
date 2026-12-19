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
and updates `hop_version`. Until the repository is migrated, `migrate` is the
only command available.

`half_orm dev` alone, in a repository that needs a migration, offers the same
migration: it switches to `ho-prod`, migrates, and returns to the branch you
were on.

Only one person migrates the shared repository; the others upgrade
half-orm-dev, and their next command brings their clone up to date with it.

## From 2.0 to 2.1

The 2.1 moves `.hop/` out of the code branches (see
[How it works](../how-it-works.md#the-state-of-the-project-hop)). For you:

- one person runs `half_orm dev migrate`, on a clean clone; their commits
  not pushed yet are kept;
- in every other clone, after `pip install --upgrade half-orm-dev`, the
  first command sets `.hop/` up. A patch branch with work not pushed yet
  keeps it, with `.hop/` taken out of its index: commit that, then
  `git pull`;
- production and staging servers: `pip install --upgrade half-orm-dev`,
  then `half_orm dev upgrade` as usual;
- do not check out a tag of before 2.1 in the clone of the project: git
  refuses it now. Use another clone or `git worktree add`.

## Breaking changes

When the migration crosses versions with breaking changes, the title of each
change and a link to the note that explains them are shown before the
question. Read the notes, then type `yes` (not just `y`) to go on (they are
also in the *Breaking changes* menu of this site, to be read beforehand):

```
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
  ⚠️  BREAKING CHANGES
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

  half-orm-dev 2.2.0-a1
    • `half_orm dev recover` is gone
    • ...
    https://half-orm.github.io/half-orm-dev/2.2/breaking-changes/2.2.0-a1/

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
  Read them before going on. Without a network, they are in
  .../half_orm_dev/migrations/hop/BREAKING_CHANGES-<version>.md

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
it committed on (it finds the commits with the tag `ho-migration/<version>`)
and puts the repository back to its former version, in one push: all of it,
or nothing. Then install that version, which the command names. With it, call
`revert-migration` again to revert the migration before.

The modules the migration regenerated stay as they are. Reverting is refused,
and nothing is changed:

- once a release has been promoted to production since the migration;
- for the migration from 2.0 to 2.1, which moved `.hop/` to `ho-state`;
- when what the migration changed was changed since.
