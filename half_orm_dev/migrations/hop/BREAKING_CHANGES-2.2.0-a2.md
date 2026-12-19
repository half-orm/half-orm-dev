# half-orm-dev 2.2.0-a2 — Breaking Changes

## `patch apply`, `clone` and `restore` give the rows the release published

The data of a release was loaded after its whole schema: the rows fired the
triggers, and were checked against the foreign keys. A `BEFORE` trigger
setting `updated_at` gave the time of the restore, an audit trigger logged
every row a second time, and two tables referencing each other could not be
restored at all. The data is now loaded before the indexes, constraints and
triggers, as `pg_dump` does, and no trigger fires.

The published files do not change, and the releases already published are
restored correctly too. Your development database may therefore hold other
rows after the next `patch apply`: those of the release. A test or a patch
written against the former ones has to be corrected.

## Materialized views are filled when a release is restored

They were left empty, and reading one failed ("has not been populated").
They are now refreshed at the end of the restore:

- one published empty on purpose (`WITH NO DATA`) is filled;
- one that cannot be refreshed makes the restore fail, and the database is
  left as it was. The usual cause is a function naming a table without its
  schema: write `public.setting`, not `setting`.
