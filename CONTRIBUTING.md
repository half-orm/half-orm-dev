# Contributing to half-orm-dev

Thank you for considering contributing to half-orm-dev!

> **Note:** half-orm-dev is in **alpha development phase**: breaking changes
> may occur as the architecture is refined. Please report any issues at
> https://github.com/half-orm/half-orm-dev/issues

## Setup

Python 3.11+, PostgreSQL 13+ (for the integration and end-to-end tests), Git.

```bash
git clone https://github.com/half-orm/half-orm-dev.git
cd half-orm-dev
python -m venv .venv
source .venv/bin/activate
pip install -e .
half_orm dev --version      # shows the version and the path it runs from
```

`half_orm dev --version` tells which half_orm_dev answers: an editable
install runs the working tree, a released wheel does not.

The code is described in
[Architecture](https://half-orm.github.io/half-orm-dev/latest/development/architecture/).

## Tests

```bash
pytest                       # unit tests (tests/, e2e/ excluded)
pytest tests/patch_manager   # one directory
make test                    # installs the working tree, then every test, e2e included, in parallel
```

Unit tests mirror the source (`tests/patch_manager/` for
`half_orm_dev/patch_manager.py`, `tests/cli/` for the command modules) and
use the fixtures of `tests/conftest.py` (`temp_repo`, `patch_manager`,
`mock_database`...).

The end-to-end tests (`tests/e2e/`, marker `e2e`) drive the installed
`half_orm dev` against a real PostgreSQL, with a bare repository as origin.
They connect with libpq's defaults and `PGHOST`/`PGPORT`, as a role allowed to
create databases. `make clean-e2e` drops the databases left by interrupted
runs.

Every change comes with its tests: a bug fix with a test that fails without
it.

## Documentation

The site (https://half-orm.github.io/half-orm-dev/) is built from `docs/`
with MkDocs Material:

```bash
make docs          # build with --strict, as the CI does
make docs-serve    # preview on http://127.0.0.1:8000
make figures       # docs/assets/*.svg from figures/*.tex (needs LaTeX and dvisvgm)
```

The figures are LaTeX (TikZ, dirtree) in `figures/`; their SVG is committed,
so building the site needs no LaTeX.

The Commands page is generated from the Click help of the commands
(`half_orm_dev/cli/reference.py`): a help text is documentation, keep it
right. A change visible to users updates the page that describes it.

The guides describe some behaviour before it is implemented, under a
**"Not implemented yet"** note naming its issue. The change that implements
it removes the note (`grep -rn "Not implemented yet" docs/`).

## Code

- Command modules (`half_orm_dev/cli/commands/`) stay thin: options, a call
  to `Repo`, `PatchManager` or `ReleaseManager`, the output.
- A new command is added to `ALL_COMMANDS` (`cli/commands/__init__.py`), to
  the contexts where it is available (`Hop._determine_available_commands()` in
  `cli/main.py`), and to `cli/reference.py`.
- Nothing requires a PostgreSQL superuser: the tool must work on managed
  databases.
- No `shell=True`; user input (patch IDs, versions, branch names) is
  validated; SQL takes parameters.
- Docstrings in Google style.

## Versions and migrations

The version is in `half_orm_dev/version.txt`. The half-orm
dependency is declared in `pyproject.toml` (and copied to `requirements.txt`
for CI): `half-orm>=<min>,<<major+1>`. half-orm follows Semantic Versioning
from 2.0.0, and the `half_orm` CLI only loads an extension built for its own
major version, so half_orm_dev's major version is half-orm's; minor and patch
versions are independent. `make release` asks for the minimum half-orm
version and checks both.

half_orm_dev's own version number therefore cannot follow Semantic
Versioning: its major version is not its to change. A change that breaks
half_orm_dev itself (the `.hop/` layout, a command, the generated code)
ships within the current major version, with:

- a repository migration in `half_orm_dev/migrations/<major>/<minor>/<patch>/`
  (`.../a<N>/` for an alpha): a module `NN_description.py` defining
  `get_description()` and `migrate(repo)`, tested in
  `tests/migration_manager/`;
- if users must know, a note `half_orm_dev/migrations/hop/BREAKING_CHANGES-X.Y.Z.md`
  (`BREAKING_CHANGES-X.Y.Z-aN.md` for an alpha), which `half_orm dev migrate`
  announces before migrating, asking for an explicit "yes": the `##` titles
  and a link to the page of the note on the site. Add that page,
  `docs/breaking-changes/<version>.md`, and its entry in `mkdocs.yml`.

### Transitional code

A change of direction leaves code that only serves repositories made before
it: the migration, and sometimes code that still accepts the old state (a
frozen branch the migration cannot touch, for instance). It is written to be
removed:

- **A migration is self-contained.** It reads git and the files itself, and
  uses only stable primitives (`repo.hgit`, `repo.commit_and_sync_to_active_branches`,
  `repo.move_directory_contents`), never the current interpretation of the
  repository (`get_patch_status_map()` and the like): that interpretation
  changes with later versions, and the migration runs before their own
  migrations. It is removed with its tests without touching anything else.
- **Code that accepts the old state is marked**
  `# compat(<version>, #<issue>): <what it accepts>`, on every place it
  touches, `<version>` being the version whose migration made the old state
  obsolete.
- **Their tests carry the marker** `@pytest.mark.compat("<version>")`, and
  only them: a test of the current behaviour builds the current state, not
  the old one. A test file of transitional code alone is named
  `test_compat_<version>_<subject>.py`.

They go when the minimum version a repository must have reached before
upgrading is past `<version>`: the migrations up to it, their tests, and the
code and tests marked with it, found with

```bash
grep -rn "compat(" half_orm_dev tests
pytest -m compat --collect-only -q tests tests/e2e
```

Not implemented yet: half_orm_dev does not refuse a repository below a
minimum version, so nothing can be removed yet.

## Submitting changes

Open an issue first, then a pull request from a branch of your fork, with
tests, and the documentation updated.

Commit messages:

```
type(scope): what changes, in 50 characters or so (#123)

Why, and what it does, wrapped at 72 characters.
```

Types: `feat`, `fix`, `docs`, `test`, `refactor`, `build`, `chore`.

## Releasing (maintainers)

```bash
make release    # bump the version and the half-orm dependency, run every test, commit, tag
git push <github remote> main refs/tags/<version>
make publish    # check the release is on GitHub, build, upload to PyPI
```

`make release` runs the whole suite, e2e included, with the new version
installed, before committing: a test can depend on the version itself (the
breaking-changes notes a migration to it shows). If a test fails, the files
are restored and nothing is released.

`make publish` pushes nothing: it checks on GitHub that the tag of the
version names HEAD and that HEAD is on `main`, then builds the package
without running the tests again (`make dist`) and uploads it.

## Getting help

- **Issues**: https://github.com/half-orm/half-orm-dev/issues
- **Documentation**: https://half-orm.github.io/half-orm-dev/
- **halfORM**: https://half-orm.github.io/half-orm/latest/
