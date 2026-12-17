# Get started

This page takes a new project from an empty database to its first production
release, then shows how a second developer joins it. The whole cycle is drawn
in [Concepts](concepts.md#the-whole-cycle).

## Before you start

You need:

- Git 2.38 or later;
- a PostgreSQL role allowed to create a database;
- an empty Git repository to serve as origin: on a forge, or a bare
  repository on your disk (see [Git origin and mirrors](guides/git-origin.md));
- a directory where halfORM keeps the connection settings of each database,
  given by `HALFORM_CONF_DIR`. It defaults to `/etc/half_orm`, which an
  ordinary user cannot write to, so set it, for instance in your shell
  profile:

```bash
mkdir -p ~/.half_orm && chmod 700 ~/.half_orm
export HALFORM_CONF_DIR=~/.half_orm
```

## Create the project

```bash
half_orm dev init blog --git-origin git@github.com:user/blog.git
cd blog
```

`init` asks for the database user (your login by default) and its password,
and saves them in `$HALFORM_CONF_DIR/blog`, the password in clear text: keep
that directory private, or leave the password empty if PostgreSQL
authenticates you by your login (`peer`). The server is taken from `PGHOST`
and `PGPORT` (default `localhost:5432`); `--host`, `--port`, `--user` and
`--password` give them on the command line.

`blog` is the name of the database, of the directory and of the Python
package. `init` creates the database if needed and installs the half-orm-dev
metadata in it. It then creates the repository on branch `ho-prod` and pushes
it to the origin. The repository holds the generated package `blog/`,
`tests/`, `Patches/`, `bootstrap/` and `.hop/` (the state of the project:
configuration, releases, and the schema of each production version, which
half-orm-dev manages), and the instructions for coding
assistants, `AGENTS.md` and `CLAUDE.md` (see
[Concepts](concepts.md#instructions-for-coding-assistants)).

## Create a release

Every patch belongs to a release. Start one:

```bash
half_orm dev release create minor
```

With no production version yet, `minor` gives `0.1.0`. half-orm-dev records
the release in `.hop/releases/0.1.0-patches.toml`, creates the integration
branch `ho-release/0.1.0`, and switches to it.

## Create a patch

```bash
half_orm dev patch create 1-author
```

The patch identifier starts with a number, reserved on the origin so that no
one else can take it; it is usually the number of the issue the patch
addresses. half-orm-dev adds `1-author` to release 0.1.0 as a *candidate*,
creates the branch `ho-patch/1-author` with the directory `Patches/1-author/`,
and switches to it.

## Write the change

A patch is made of SQL and Python files, run in the lexicographic order of
their names:

```bash
cat > Patches/1-author/01_author.sql << 'EOF'
CREATE SCHEMA blog;
CREATE TABLE blog.author (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    name text NOT NULL UNIQUE
);
EOF
```

Apply it:

```bash
half_orm dev patch apply
```

`patch apply` rebuilds the database: it restores the production schema,
replays the patches already merged into the release, applies yours, and
regenerates the package. Run it as often as you change the patch: the
database is never edited by hand.

The table now has its class `Author`, in the module `blog/blog/author.py`
(package `blog`, schema `blog`). Abridged:

```python
from blog import ho_baseclasses
#>>> PLACE YOUR CODE BELOW THIS LINE. DO NOT REMOVE THIS LINE!

#<<< PLACE YOUR CODE ABOVE THIS LINE. DO NOT REMOVE THIS LINE!

@register
class Author(ho_baseclasses.BC_BlogAuthor):
    """
    SCHEMA: blog
    TABLE: author

    FIELDS:
    - id:   (uuid) NOT NULL
    - name: (text) NOT NULL

    PRIMARY KEY (id)
    UNIQUE CONSTRAINT (name)
    """

    #>>> PLACE YOUR CODE BELOW THIS LINE. DO NOT REMOVE THIS LINE!
    Fkeys = {
    }
    #<<< PLACE YOUR CODE ABOVE THIS LINE. DO NOT REMOVE THIS LINE!
    def __init__(self, id: 'typing.Optional[uuid.UUID]'=None, name: 'typing.Optional[str]'=None, **kwargs):
        super().__init__(id=id, name=name, **kwargs)
        ...
```

`patch apply` rewrites this file each time, keeping only what is between the
`#>>>` and `#<<<` lines, or at the end of the file: that is where business
code goes (imports, methods of `Author`). The aliases of the foreign keys
go in the `Fkeys` of the class zone, which starts empty: the docstring of a
table with foreign keys lists them, ready to copy. A business predicate goes on the
class of the relation it constrains, not in a service or a repository: see
[Delete Your Repository Layer](https://half-orm.github.io/half-orm/latest/essays/predicate-locality/)
on predicate locality, and the
[halfORM good practices](https://half-orm.github.io/half-orm/latest/good-practices/) for the
other habits to leave at the door. The columns are those of the docstring; how to query
and modify a table is the subject of the
[halfORM documentation](https://half-orm.github.io/half-orm/latest/).

`patch apply` also generated a test, `tests/blog/author/test_blog_author.py`,
and, next to it, `tests/blog/author/constraints.txt`, the constraints of the
table:

```
# Constraints of blog.author, written by half-orm-dev at each patch apply: do not edit.
author_name_key	UNIQUE (name)
author_pkey	PRIMARY KEY (id)
NOT NULL	id, name
```

It changes only when a constraint does: in Git, its diff is what a patch did
to the model, and its history that of the table. `patch apply` ends with the
constraints no test names yet:

```
⚠ 1 constraint(s) of the relations of this patch are not tested (no test names them):
  blog.author  author_name_key  UNIQUE (name)
```

Your tests go next to the generated one.

!!! tip "Test the model first"

    The SQL of the patch is the model: it says which rows the database
    accepts. Its constraints are tested now, with the patch that writes
    them, and without any business code: a row that breaks one is refused,
    by that constraint. These tests run against the database, not against
    mocks; a unit test that replaces a relation with a mock tests how the
    code calls halfORM, and passes whatever the schema says. Business code
    does not check again what the database guarantees: it only translates
    the refusal. See
    [Testing a halfORM project](https://half-orm.github.io/half-orm/latest/guides/testing/).

The patch says that an author has a name, and that two authors cannot share
one:

```bash
cat > tests/blog/author/test_blog_author_model.py << 'EOF'
from half_orm.testing import rejected

from blog import MODEL
from blog.blog.author import Author


def test_two_authors_cannot_share_a_name(tx):
    Author(name='alice').ho_insert()
    with rejected(MODEL, constraint='author_name_key'):
        Author(name='alice').ho_insert()


def test_an_author_has_a_name(tx):
    with rejected(MODEL, kind='not_null', column='name'):
        Author().ho_insert()
EOF
pytest
```

The fixture `tx`, in the generated `tests/conftest.py`, runs each test in a
transaction that is rolled back at the end (`atx` for async tests): tests
run on the development database, which stays as it was. `rejected` fails
unless the block is refused by the constraint named (`half_orm.testing`).
Drop the `UNIQUE` of the patch, and the first test fails. Run
`half_orm dev patch apply` again: no constraint is left untested. A
constraint you decide not to test is named in a comment of a test, with the
reason; the reminder then lets it be.

Commit the work on the patch branch:

```bash
git add .
git commit -m "Add the author table"
```

## Merge the patch

```bash
half_orm dev patch merge
```

Once you confirm, on a temporary branch, half-orm-dev merges the patch into the release,
replays the release with it (`patch apply` must not change any file: the
generated code must be up to date), and runs `pytest`. If everything passes,
the patch is merged into `ho-release/0.1.0` and becomes *staged*, and its
branch is renamed `ho-staged/1-author`. Otherwise nothing is committed: fix the
patch and merge again.

After a few more patches, the project looks like this:

<figure markdown="span">
  ![Layout of a half-orm-dev project](assets/project-layout.svg){ width="420" }
  <figcaption markdown>
  *Italic*: written by half-orm-dev (the package and the base tests by
  `patch apply`, `.hop/` by the commands, `.hop/model/` by
  `release promote prod`). <u>*Underlined italic*</u>: generated, with a
  developer zone for business code. Regular: written by the developers.
  `bootstrap/` holds the scripts that initialise one instance at `clone`.
  `comment_type` has no developer tests yet.
  </figcaption>
</figure>

## Release to production

```bash
half_orm dev release promote prod
```

The release is merged into `ho-prod`. The schema and data of version 0.1.0
are saved in `.hop/model/`, the tag `v0.1.0` and the branch `ho-prod-0.1.0`
are created, and the release and staged branches are deleted. You are back
on `ho-prod`; the next cycle starts with `release create`. A
`release promote rc` before it would tag a release candidate `v0.1.0-rc1`,
for a [staging server](guides/staging.md); it is optional.

On a production server, the project is cloned with `--production` and
upgraded with `half_orm dev upgrade`: see [Production](guides/production.md).

## Join an existing project

```bash
half_orm dev clone git@github.com:user/blog.git
cd blog
```

The second developer needs the same [prerequisites](#before-you-start):
`clone` asks for their own database user and password. It creates the local
database and restores it from the production schema, then runs the `bootstrap/` scripts (see
[Bootstrap data](guides/bootstrap.md)). When the project has a
`requirements.txt`, it also creates a `.venv` with the project installed in
it (see [The project's Python](concepts.md#the-projects-python)).

From there, `patch create` works from any branch: on a release branch, the
patch goes into that release; elsewhere, half-orm-dev asks which release
(see [`patch create`](commands.md#half_orm-dev-patch-create)).
