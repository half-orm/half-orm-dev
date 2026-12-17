# half-orm-dev 2.0.0-a9 — Breaking Changes

## `patch merge` refuses undefined names, in the whole repository

Before running the tests, `patch merge` now checks the Python code of the
repository with pyflakes, for the errors certain to fail at run time: an
undefined name (a typo, a missing import), a local variable used before
assignment, an undefined name in `__all__`. Unused imports and style are
not checked. Any one refuses the merge, **even in a file the patch does
not touch**: a module that still uses `MODEL` without importing it (see the
breaking changes of 2.0.0-a7) blocks the next merge, whatever the patch.

The migration lists them at its end, as `half_orm dev check` and
`patch apply` do. Fix them in the next patch. A name injected at run time,
which pyflakes cannot see, is marked `# noqa: F821` on its line. String
annotations are checked too: `def f(x: 'UUID')` needs `UUID` imported.

The pre-commit hook shows the undefined names of the staged files; the
commit goes through.

## Generated tests: fingerprinted, rewritten, and not to be edited

The test half-orm-dev generates for each relation,
`tests/<schema>/<table>/test_<schema>_<table>.py`, now starts with
`# fmt: off`, `# isort: skip_file` and `# ruff: noqa`, which formatters and
linters respect, and carries a fingerprint (`# half-orm-dev: sha256=...`).
half-orm-dev rewrites it when its template changes.

At the first `patch apply`, every generated test that is still what
half-orm-dev wrote, formatting aside (quotes, blank lines, import order),
is rewritten with the directives and the fingerprint. **A generated test
you changed (a test added to it) stops `patch apply`**, which names it: move
your tests to another file of the same directory (for instance
`test_<schema>_<table>_model.py`), then delete the generated file, which
the next `patch apply` writes again.

## `constraints.txt` next to each generated test

`patch apply` now writes `tests/<schema>/<table>/constraints.txt`: the
constraints of the table as PostgreSQL renders them, and its NOT NULL
columns. The file changes only when a constraint does: its diff in a
commit is what the patch changed in the model. `patch merge` checks it is
up to date, like the generated code.

The first `patch apply` after the migration therefore changes many files
(one `constraints.txt` per table, and the generated tests): commit them
with the patch.

`patch apply` and `patch merge` then list the named constraints (UNIQUE,
CHECK, foreign keys, EXCLUDE) that no test file mentions: in full for the
tables the patch changes, as a count for the others. It is a reminder,
never a refusal. A constraint deliberately left untested is named in a
comment of a test, with the reason.

## `tests/conftest.py`: generated, protected, extended by `custom_conftest.py`

`tests/conftest.py`, which the tests need, is now generated and
fingerprinted like the generated tests. Its new version gives the tests of
the model `tx` and `atx`, a transaction rolled back at the end of each test
(see "Tests block integration" in the Concepts page:
https://half-orm.github.io/half-orm-dev/latest/concepts/#tests-block-integration).

At the first `patch apply`, a `tests/conftest.py` never changed since
`init` is rewritten with it. **One you changed stops `patch apply`**: move
your fixtures to `tests/custom_conftest.py`, which the new conftest imports
(the import of the old one, relative, never worked: `tests/` is not a
package), or to a `conftest.py` of a subdirectory of `tests/`; then delete
`tests/conftest.py`, which the next `patch apply` writes again.

## AGENTS.md and CLAUDE.md

The migration adds `AGENTS.md`, the instructions for coding assistants (how
the project is developed, and the halfORM good practices), and `CLAUDE.md`,
which imports it, when they are missing. They belong to the project: adapt
them; half-orm-dev never writes them again.

## Dependencies: half-orm 2.3.0 and pyflakes

half-orm-dev now requires half-orm 2.3.0 or later (for `half_orm.testing`:
`rejected`, `rollback`) and pyflakes.
