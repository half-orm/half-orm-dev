# Concepts

## Patches and releases

A **patch** is one change to the database: the files of its directory,
executed in the lexicographic order of their names (`.sql` on the database
connection, `.psql` with `psql`, for its meta-commands, `.py` with the
project's Python), together with
the generated code, the business code and the tests that go with it. Its
identifier starts with a number reserved on the origin repository
(`456-user-auth`); on its branch, the commit hook appends `(#456)` to the
commit messages, which links them to the issue of that number on the forge.

A **release** is a version `X.Y.Z` of the database, made of patches. It is
created with `release create patch|minor|major`, from the latest production
version. Several releases can be in preparation at once (say 1.3.6 and
1.4.0); they reach production in increasing order, and a patch cannot be
merged into a release while a smaller one still holds patches. When a
release reaches production, the promotion merges `ho-prod` into the
branches of the releases still in preparation, which start from it, and
regenerates their code. If the promoted code conflicts with the code of a
release in preparation, the promotion stops before pushing anything and says
how to bring the promoted release into it by hand.

The version of a new release is computed from the production version
only: with 1.3.5 in production, `patch` gives 1.3.6, `minor` 1.4.0 and
`major` 2.0.0, whatever is already in preparation. There is therefore at
most one release in preparation per level, three in all, and `release
create` refuses a level that already has its release. A
[hotfix](guides/hotfix.md) is the only exception: it is a release of the
version in production, made while the others are in preparation.

## Life cycle of a patch

```mermaid
stateDiagram-v2
    direction LR
    [*] --> candidate: patch create
    candidate --> staged: patch merge
    staged --> released: release promote prod
    released --> [*]
    candidate --> detached: patch detach
    detached --> candidate: release attach-patch
```

`patch merge` stages a patch only if the tests pass. At `release promote prod`,
the candidates left in the release are detached.

| State | Recorded in | Directory | Branch |
|---|---|---|---|
| candidate | `X.Y.Z-patches.toml` | `Patches/<id>/` (on the patch branch) | `ho-patch/<id>` |
| staged | `X.Y.Z-patches.toml` | `Patches/staged/<id>/` | `ho-staged/<id>` |
| detached | nowhere | `Patches/detached/<id>/` | `ho-detached/<id>` |
| released | `X.Y.Z.txt` | `Patches/staged/<id>/` | none |

## Fixing or abandoning a patch

A **staged** patch is not edited: it was validated as it is, and its merge
commit is recorded. A fix is a new patch, in the same release if it is still
in preparation.

A **candidate** that is abandoned is detached (`patch detach`). There is no
command to delete a patch: it stays in `Patches/detached/`, its branch
`ho-detached/<id>` is kept, and its number remains taken. It can be attached
to a release later (see [Detached patches](guides/detached-patches.md)).

## Branches

| Branch | Role | Lifetime |
|---|---|---|
| `ho-prod` | Production history: what is released, and the [quick-fixes](guides/hotfix.md#quick-fix-a-change-production-does-not-run). No direct commits. | Permanent |
| `ho-release/X.Y.Z` | Integration branch of a release, or of a hotfix of production version X.Y.Z ([Hotfix](guides/hotfix.md)): staged patches are merged into it. | Until `promote prod` (or `promote hotfix`) |
| `ho-patch/<id>` | Development of a candidate patch. | Until `patch merge` or `patch detach` |
| `ho-staged/<id>` | The patch branch once merged, kept for reference. | Until `promote prod` (or `promote hotfix`) |
| `ho-detached/<id>` | A detached patch, frozen: commits refused by the hook. | Until `release attach-patch` |
| `ho-prod-X.Y.Z` | The state of production version X.Y.Z (or `X.Y.Z.postN`, a hotfix), for `upgrade` and `rollback`. | The three latest are kept |

Temporary branches also appear while a command runs: `ho-validate/<id>`
(`patch merge`), `ho-validate/release-X.Y.Z` (`release apply`),
`ho-promote/X.Y.Z-<target>` (`release promote`). They are deleted at the end.

```
ho-prod
├── ho-release/1.3.6
│   ├── ho-patch/12-fix-index
│   └── ho-staged/11-add-email        (merged)
└── ho-release/1.4.0
    └── ho-patch/15-orders

ho-detached/14-later                  (detached, waiting)
ho-prod-1.3.4  ho-prod-1.3.5          (production versions)

ho-state                              (the state of the project, checked out at .hop/)
```

## Release files

`.hop/releases/` records the content of every release:

```
.hop/releases/
├── 1.3.5.txt              # production 1.3.5: its patches, in order (immutable)
├── 1.3.5.post1.txt        # hotfix 1 of 1.3.5 (immutable)
├── 1.3.6-rc1.txt          # release candidate 1 of 1.3.6 (immutable)
├── 1.3.6-patches.toml     # 1.3.6 in preparation: its patches and their state
└── 1.4.0-patches.toml     # 1.4.0 in preparation
```

```toml
# .hop/releases/1.3.6-patches.toml
[patches]
"11-add-email" = { status = "staged", merge_commit = "3f2a9c1e" }
"12-fix-index" = { status = "candidate" }
```

The order of the patches is their order of application. A staged patch
records the commit that merged it into the release: its Python files are run
with the code of that commit.

The `.txt` files list one patch per line (`X.Y.Z-rcN.txt` adds the merge
commit: `11-add-email:3f2a9c1e`). At `release promote prod`, the TOML file is
replaced by `X.Y.Z.txt`; at `release promote hotfix`, by `X.Y.Z.postN.txt`.

## The database is rebuilt

`.hop/model/` holds, for each production version, `schema-X.Y.Z.sql` and
`data-X.Y.Z.sql` (the data of the release: half-orm-dev's metadata and what
the patches inserted), and `schema.sql`, a link to the latest version.

In development the database is never modified by hand. `patch apply` drops
the user schemas (`DROP SCHEMA ... CASCADE`: no superuser needed), restores
the latest production version, replays the patches staged in the releases in
preparation up to the release of the patch (1.3.6, then 1.4.0, for a patch of
1.4.0), applies the current patch, and regenerates the Python package.
What is in the database is therefore always what is in Git.

In production, the opposite: `upgrade` applies the patches of each new release
to the existing database, after a snapshot or a backup. See
[Production](guides/production.md).

## Tests block integration

`patch merge` does not trust the patch branch. On a temporary branch it
merges the patch into the release, replays the release, checks that
`patch apply` changes no file (the generated code is up to date), and runs
`pytest` in the project. If any step fails, nothing is committed.

The tests run as soon as the project has a `tests/` directory or a test
configuration file; a failing test blocks the merge. If `pytest` is not
installed, the merge goes on with a warning.

Before the tests, `patch merge` checks the Python code of the whole
repository for undefined names (a typo, a missing import, a name half-orm-dev
removed from the generated modules), with pyflakes: only the errors certain
to fail at run time, not unused imports nor style. Any one refuses the merge,
even outside the patch: code committed by `migrate` reaches the branches
without a merge, and the next merge is where it is caught. The pre-commit
hook (on the staged files), `patch apply`, `migrate` and `check` show them
without blocking. A name injected at run time is marked `# noqa: F821` on
its line.

!!! tip "Test the model first"

    A patch writes the model: tables, constraints, foreign keys, triggers.
    The SQL says everything about what the database accepts, so its
    constraints are tested with the patch that writes them, without any
    business code: a row that breaks one is refused, a valid row goes
    through. Since `patch merge` runs the tests, a later patch that weakens
    a constraint breaks them. Then come the predicates and the methods that
    write, and none of these tests replaces a relation with a mock: see
    [Testing a halfORM project](https://half-orm.github.io/half-orm/latest/guides/testing/) and
    [Get started](get-started.md#write-the-change).

The generated test of a table, `tests/<schema>/<table>/test_<schema>_<table>.py`,
and `tests/conftest.py`, which the tests need, start with directives
formatters and linters respect, and carry a fingerprint: half-orm-dev
rewrites them when their template changes. A file changed by hand is left as
it is: the version half-orm-dev writes goes next to it, as `<file>.honew`
(never committed), `patch apply`, `migrate` and `check` say so, and
`patch merge` refuses the patch until the file is the generated one again
(see [Troubleshooting](troubleshooting.md#creating-a-patch)). A file written before fingerprints and
never changed since is rewritten, formatting aside, at the first
`patch apply` (see [Troubleshooting](troubleshooting.md#creating-a-patch)).

The project's own fixtures go in `tests/custom_conftest.py`, which
`tests/conftest.py` imports (whether `tests/` is a package, with an
`__init__.py`, or not), for the whole test suite, or in a `conftest.py`
of a subdirectory of `tests/`, for the tests below it. An error raised
while importing `custom_conftest.py` is reported, not ignored.

The tests of the model of a table go next to its generated test, in
`tests/<schema>/<table>/test_<schema>_<table>_model.py`; the generated
`tests/conftest.py` gives them `tx` (`atx` when async), a transaction rolled
back at the end of each test. The README of a new patch says so.

Next to them, `patch apply` writes `constraints.txt`: the constraints of the
table as PostgreSQL renders them, and its `NOT NULL` columns. The file
changes only when a constraint does, so its diff in a commit is what the
patch did to the model, and its history that of the table; `patch merge`
checks it is up to date, like the generated code.

From these files, `patch apply` and `patch merge` list the named
constraints (`UNIQUE`, `CHECK`, foreign keys, `EXCLUDE`) that no test file
mentions, in full for the tables the patch changed, as a count for the
others. It is a reminder, never a refusal, and its test is coarse: a name
found anywhere in `tests/`, a comment included, counts. That is how a
constraint left untested on purpose is recorded. The primary key is not
listed, and `NOT NULL` cannot be checked this way: a test names the column,
not the constraint.

## The project's Python

The `.py` files of the patches and of `bootstrap/` run with the project's
own Python when the project has a `.venv` at its root, and with the Python of
half-orm-dev otherwise.

`clone` creates that `.venv` when the project has a `requirements.txt`, with
the project installed in it; you can also create it yourself. While a `.venv`
exists, `patch apply` and `upgrade` reinstall the dependencies whenever
`pyproject.toml` or `requirements.txt` changed, before running any script:
a release that adds a dependency brings it in before its scripts need it.
In production, `upgrade` also keeps a copy of `.venv` to restore it if the
upgrade fails (see [Production](guides/production.md#project-dependencies)).

## Your code

The package holds one module per relation, which `patch apply` rewrites
keeping only what is between the `PLACE YOUR CODE` marks, or at the end of
the file (see [Get started](get-started.md#write-the-change)). Business code
goes there, by [predicate locality](https://half-orm.github.io/half-orm/latest/essays/predicate-locality/):
a business predicate is a method of the class of the relation it
constrains, not of a service or a repository. The
[halfORM good practices](https://half-orm.github.io/half-orm/latest/good-practices/) give the other rules,
one line each.

The zone at the top of the class holds its attributes. A new module starts
there with an empty `Fkeys`: the aliases of the foreign keys go in it,
copied from the docstring, and `patch apply` then uses them in the generated
code. Pasted anywhere else, they would be overwritten.

Such a method reaches the database through the model of its class,
`self.ho_model` (half-orm 2.2.0), with no import: to call a SQL function,
for instance, in `blog/blog/post.py`:

```python
    #>>> PLACE YOUR CODE BELOW THIS LINE. DO NOT REMOVE THIS LINE!
    def trending(self, days):
        "The posts of the last days, by views per day."
        return self.ho_model.execute_function('blog.get_trending_posts', days)
    #<<< PLACE YOUR CODE ABOVE THIS LINE. DO NOT REMOVE THIS LINE!
```

What is the predicate of no relation, such as a health check of the
connection, goes in a module of its own in the package, which imports the
model of the package, `MODEL`:

```python
# blog/health.py
from blog import MODEL

def ping():
    "Whether the database answers, reconnecting if needed."
    return MODEL.ping()
```

The generated modules do not import `MODEL`: up to half-orm-dev 2.0.0-a6
they did, and code that used it from there must use `self.ho_model`, or
import it.

## Instructions for coding assistants

`init` writes `AGENTS.md` at the root of the project, the file coding
assistants read before working in a repository, and `CLAUDE.md`, which
imports it for Claude Code. It says how the project is developed: the
schema changes as SQL patches, the code goes between the `PLACE YOUR CODE`
marks, the generated tests are left alone, and it gives the
[halfORM good practices](https://half-orm.github.io/half-orm/latest/good-practices/),
one line each. Without it, an assistant writes the project like one of
another ORM: a service layer over the generated classes, code outside the
marks.

Both files belong to the project: half-orm-dev writes them once, if they do
not exist, and never again. Adapt them; a project created before them can
copy them from a new one.

## Working together

All developers share the **origin** repository recorded in `.hop/config`
(`git_origin`). half-orm-dev relies on it:

- **Patch numbers** are reserved there by pushing a tag `ho-patch/<number>`:
  two developers cannot take the same number.
- **Locks**: a command that changes a shared branch (`ho-prod`, a release
  branch) first pushes a tag `lock-<branch>-<timestamp>`, and removes it at
  the end. A lock older than its timeout (30 minutes by default) is
  considered stale and removed.
- **Up to date before changing anything**: such a command refuses to run
  with uncommitted changes. Once it holds the lock, it fetches the origin and
  brings every local `ho-*` branch up to date with it (creating those you do
  not have yet). It stops only on what needs you: a shared branch with
  commits that are not on the origin, a branch that has diverged, or an
  origin it cannot reach.
- **`.hop/` is the branch `ho-state`**: the state of the project (its
  configuration, release files and schemas) is one branch, with no common
  history with the code, checked out at `.hop/` in each clone (a git
  worktree). The code branches ignore `.hop/`. A command that changes the
  state (a patch added to a release, a promotion, a migration) makes one
  commit on `ho-state`: `git -C .hop log` is the journal of the project.
  Only half_orm dev writes it: `git switch ho-state` is refused by git, a
  commit on it by the hook. A plain `git clone` has no `.hop/`: the first
  half_orm dev command checks it out.
- **All or nothing** (`release create`, the other commands to follow): the
  command builds its commits without touching your working tree, then
  publishes them in one atomic push, each branch checked against the state
  the command started from. If someone pushed on one of them in between,
  nothing is published, and the command says so: run it again. This needs
  Git 2.38 or later.

A clone whose `origin` is another repository is a *mirror*: it can apply
patches but pushes nothing. See [Git origin and mirrors](guides/git-origin.md).

## Git hooks

`init`, `clone` and `check` install hooks in `.git/hooks/`:

- `pre-commit` refuses commits on `ho-prod` (only half-orm-dev commits there),
  on `ho-detached/*`, and on a `ho-*` branch deleted from the origin.
- `prepare-commit-msg` appends the patch number to commit messages on
  `ho-patch/*`.
- On a production or staging server, `pre-commit`, `pre-push` and
  `reference-transaction` refuse commits, pushes and tags: the server only
  follows the origin.

## The whole cycle

<figure markdown="span">
  ![The half-orm-dev life cycle](assets/lifecycle.svg)
  <figcaption markdown>
  Click to enlarge.
  Columns are Git branches, plus who acts; time flows downward. Orange boxes
  are `half_orm dev` commands; filled dots are commits; rightward arrows fork
  a branch, leftward arrows merge or read. *pytest* is run by `patch merge`.
  The DBA column is optional: a patch without schema change is written by
  developers alone. On `patch merge`, `ho-patch/N-name` becomes
  `ho-staged/N-name`; `release promote prod` ends it and `ho-release/X.Y.Z`
  (×), and cuts `ho-prod-X.Y.Z` from the tag. Below the dashed line, the
  production server.
  </figcaption>
</figure>
