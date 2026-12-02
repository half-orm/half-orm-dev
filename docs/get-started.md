# Get started

This page takes a new project from an empty database to its first production
release, then shows how a second developer joins it. The whole cycle is drawn
in [Concepts](concepts.md#the-whole-cycle).

You need PostgreSQL access with the right to create a database, and an empty
Git repository to serve as origin (on a forge, or a bare repository on your
disk: see [Git origin and mirrors](guides/git-origin.md)).

## Create the project

```bash
half_orm dev init blog --git-origin git@github.com:user/blog.git
cd blog
```

`blog` is the name of the database, of the directory and of the Python
package. `init` creates the database if needed and installs the half-orm-dev
metadata in it. It then creates the repository on branch `ho-prod` and pushes
it to the origin. The repository holds the generated package `blog/`,
`tests/`, `Patches/`, `bootstrap/` and `.hop/` (configuration, releases, and
the schema of each production version).

## Create a release

Every patch belongs to a release. Start one:

```bash
half_orm dev release create minor
```

With no production version yet, `minor` gives `0.1.0`. half-orm-dev commits
`.hop/releases/0.1.0-patches.toml`, creates the integration branch
`ho-release/0.1.0`, and switches to it.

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
regenerates the package. The table now has its class `Author` in
`blog/blog/author.py` (package `blog`, schema `blog`), and a generated test in
`tests/blog/author/`. Run it
as often as you change the patch: the database is never edited by hand.

Business code goes into the generated module, between the lines
`#>>> PLACE YOUR CODE BELOW...` and `#<<< PLACE YOUR CODE ABOVE...` or at the
end of the file: that is what regeneration preserves. Tests go next to the
generated one:

```bash
cat > tests/blog/author/test_blog_author_methods.py << 'EOF'
from blog.blog.author import Author


def test_insert_author():
    author = Author(name='alice').ho_insert()
    assert author['name'] == 'alice'
EOF
pytest
```

Commit the work on the patch branch:

```bash
git add .
git commit -m "Add the author table"
```

## Merge the patch

```bash
half_orm dev patch merge
```

On a temporary branch, half-orm-dev merges the patch into the release,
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
are created, and the release and staged branches are deleted. A
`release promote rc` before it would tag a release candidate `v0.1.0-rc1`;
it is optional.

On a production server, the project is cloned with `--production` and
upgraded with `half_orm dev upgrade`: see [Production](guides/production.md).

## Join an existing project

```bash
half_orm dev clone git@github.com:user/blog.git
cd blog
```

`clone` creates the local database and restores it from the production
schema, then runs the `bootstrap/` scripts (see
[Bootstrap data](guides/bootstrap.md)). When the project has a
`requirements.txt`, it also creates a `.venv` with the project installed in
it.

Whenever a `.venv` exists (made by `clone` or by hand), `patch apply` and
`upgrade` reinstall the dependencies when `pyproject.toml` or
`requirements.txt` changed, and run the patches' Python files with its
interpreter. A release that adds a dependency therefore brings it in before
its scripts run. Without `.venv`, Python files run with the interpreter of
half-orm-dev.

From there, `patch create` works from any branch: on a release branch, the
patch goes into that release; elsewhere, half-orm-dev asks which release
(see [`patch create`](commands.md#half_orm-dev-patch-create)).
