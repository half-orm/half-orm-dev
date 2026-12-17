# half-orm-dev 2.0.0-a10 — Breaking Changes

2.0.0-a9 is yanked from PyPI. Two defects of it are fixed here; the
breaking changes of 2.0.0-a9 (above, if you migrate from an older version)
all stand.

## `tests/custom_conftest.py` was not imported when `tests/` is a package

The `tests/conftest.py` written by 2.0.0-a9 imported
`tests/custom_conftest.py` only when `tests/` is not a package. In a project
whose `tests/` contains an `__init__.py`, pytest imports the conftest as
`tests.conftest`, the import failed and was silently ignored: the fixtures of
`custom_conftest.py` were missing ("fixture '…' not found").

The new `tests/conftest.py` imports it in both cases, and lets an error
raised inside `custom_conftest.py` through instead of ignoring it. A
`tests/conftest.py` written by 2.0.0-a9 is rewritten automatically: by this
migration on `ho-prod` and the release branches, at the next
`half_orm dev patch apply` on a patch branch. Commit it with your next
change.

## A refusal to regenerate the modules is no longer hidden

After a migration, half-orm-dev regenerates the modules on `ho-prod` and the
release branches. When it refused to (a `tests/conftest.py` or a generated
test changed by hand), 2.0.0-a9 printed one warning line and reported the
migration as successful, without updating the files. `half_orm dev migrate`
now prints, for each branch concerned, the files and what to do, and exits
with 1. The migration itself is done and pushed: fix the files as said;
the next commands that regenerate the modules (`patch apply` on a patch
branch, `patch merge`, `release promote`) bring the branches up to date.
