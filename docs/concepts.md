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
1.4.0); they reach production in increasing order. A staged patch is
validated on top of the releases below it, which must not change
afterwards: a patch cannot be merged into a release while a smaller one is
in preparation, even an empty one, and a release cannot be opened below a
release that already has staged patches (`release create`, `release
hotfix`), unless `--force-unstage` puts them back to candidates. A release
candidate is a production: once a release has one, no release is opened
below it, but for a hotfix, and the release reaches production as its last
release candidate. When a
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
the candidates left in the release are detached. Where each state is
recorded: see [How it works](how-it-works.md#where-the-patches-are).

## Fixing or abandoning a patch

A **staged** patch is not edited: it was validated as it is, and its merge
commit is recorded. A fix is a new patch, in the same release if it is still
in preparation.

A **candidate** that is abandoned is detached (`patch detach`). There is no
command to delete a patch: it stays in `Patches/detached/`, its branch
`ho-detached/<id>` is kept, and its number remains taken. It can be attached
to a release later (see [Detached patches](guides/detached-patches.md)).

## Branches

You work with three branches:

| Branch | Role |
|---|---|
| `ho-prod` | Production: what is released. You never commit there. |
| `ho-release/X.Y.Z` | A release in preparation: the patches merged into it. |
| `ho-patch/<id>` | Your patch: `patch create` makes it, `patch merge` integrates it. |

Other `ho-*` branches and tags show up in `git branch -a` and `git tag`, and
`.hop/` holds the state of the project (the content of each release, the
production schemas): half-orm-dev manages them all, and you never edit them.
The [glossary](how-it-works.md#glossary) says what each one is.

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

All developers share the **origin** repository. No `git pull` is needed
before a command: each one that changes the origin brings your branches up
to date with it first. Patch numbers are reserved there, so two developers
cannot take the same, and a command that changes a shared branch holds a
lock meanwhile. If someone else changed the origin while your command ran,
it publishes nothing and says so: run it again. half-orm-dev never writes on
your patch branch after creating it. See [How it works](how-it-works.md#working-with-the-origin).

The Git hooks half-orm-dev installs refuse a commit on `ho-prod`, and append
the patch number to the commit messages of a patch branch (see
[How it works](how-it-works.md#git-hooks)).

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
