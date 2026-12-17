# half-orm-dev

**Git-centric patch management and PostgreSQL database versioning for
[halfORM](https://half-orm.github.io/half-orm/latest/) projects.**

[![Python 3.11+](https://img.shields.io/badge/python-3.11+-blue.svg)](https://www.python.org/downloads/)
[![License: GPLv3](https://img.shields.io/badge/License-GPLv3-blue.svg)](https://www.gnu.org/licenses/gpl-3.0)
[![PyPI Downloads](https://static.pepy.tech/personalized-badge/half-orm-dev?period=total&units=INTERNATIONAL_SYSTEM&left_color=BLACK&right_color=GREEN&left_text=downloads)](https://pepy.tech/projects/half-orm-dev)

!!! warning "half-orm-dev is in alpha development phase"

    **Only the latest alpha is supported**, and this documentation describes
    it. Upgrade regularly: each version migrates projects from the previous
    ones (`half_orm dev migrate`, see
    [Upgrading half-orm-dev](guides/migrate.md)); older alphas receive no
    fixes.

    Please report any issues at
    [GitHub Issues](https://github.com/half-orm/half-orm-dev/issues).

## What it does

[halfORM](https://half-orm.github.io/half-orm/latest/) maps the tables of a
PostgreSQL database to Python classes, without describing them in Python: the
database is the model. half-orm-dev manages the life of that database and of
the package generated from it, with Git as the only source of truth.

- **A patch is a database change**: SQL and Python files in
  `Patches/<patch_id>/`, developed on their own branch `ho-patch/<patch_id>`,
  with the tests and the business code that go with them.
- **Patches are grouped into releases**, numbered with semantic versioning
  (`patch`, `minor`, `major`), each integrated on its branch
  `ho-release/X.Y.Z`. Several releases can be prepared at once; they reach
  production in order.
- **The database is rebuilt, never patched by hand**: `patch apply` restores
  the production schema, replays the patches of the release, and regenerates
  the Python classes.
- **Tests guard the release**: `patch merge` replays the release with the
  patch on a temporary branch and runs the tests; if they fail, nothing is
  merged. The first tests of a patch are those of its model: the
  constraints it adds, refused as they should be
  ([Concepts](concepts.md#tests-block-integration)).
- **Production is upgraded release by release**, on the existing data, after
  a snapshot or a backup, with `upgrade` and `rollback`.
- **Teams share one origin repository**: patch numbers are reserved there,
  and the shared branches are locked while a command changes them.
- **No superuser needed**: the database is reset with `DROP SCHEMA ... CASCADE`,
  which works on managed services (RDS, Azure, GCP).

[Get started](get-started.md) walks through a first project. The ideas behind
it are in [Concepts](concepts.md); every command is in [Commands](commands.md).

!!! tip "Writing the code of a project"

    half-orm-dev generates the classes; what you write in them follows the
    [halfORM good practices](https://half-orm.github.io/half-orm/latest/good-practices/): business code in the
    relation classes, no repository layer, rules about the data in the
    schema and tested there. `init` gives them to coding assistants in the
    project's `AGENTS.md` (see
    [Instructions for coding assistants](concepts.md#instructions-for-coding-assistants)).

## Installation

- **Python**: [active versions](https://devguide.python.org/versions/) (currently 3.11+)
- **PostgreSQL**: [supported versions](https://www.postgresql.org/support/versioning/) (currently 13+)
- **Git**

```bash
pip install half-orm-dev
half_orm dev --version
```

half-orm-dev is an extension of halfORM: its commands are under `half_orm dev`.
Run `half_orm dev` alone in a project to see its state and the commands
available there.

## Getting help

- **Issues**: [GitHub Issues](https://github.com/half-orm/half-orm-dev/issues)
- **halfORM**: [halfORM documentation](https://half-orm.github.io/half-orm/latest/),
  and its [good practices](https://half-orm.github.io/half-orm/latest/good-practices/) for the code of a project

## License

half-orm-dev is licensed under the
[GPL-3.0](https://github.com/half-orm/half-orm-dev/blob/main/LICENSE).
