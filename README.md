# half-orm-dev

**Git-centric patch management and PostgreSQL database versioning for [halfORM](https://github.com/half-orm/half-orm) projects**

[![Python 3.11+](https://img.shields.io/badge/python-3.11+-blue.svg)](https://www.python.org/downloads/)
[![License: GPLv3](https://img.shields.io/badge/License-GPLv3-blue.svg)](https://www.gnu.org/licenses/gpl-3.0)
[![half-orm](https://img.shields.io/badge/halfORM-compatible-green.svg)](https://github.com/half-orm/half-orm)
[![PyPI Downloads](https://static.pepy.tech/personalized-badge/half-orm-dev?period=total&units=INTERNATIONAL_SYSTEM&left_color=BLACK&right_color=GREEN&left_text=downloads)](https://pepy.tech/projects/half-orm-dev)

📖 **Documentation: <https://half-orm.github.io/half-orm-dev/>**

## **WARNING!** half-orm-dev is in alpha development phase!

> **Please report any issues at [GitHub Issues](https://github.com/half-orm/half-orm-dev/issues)**

> **Only the latest alpha is supported.** Upgrade regularly: each version
> migrates projects from the previous ones (`half_orm dev migrate`), but
> migrations from older alphas are best effort, and older alphas receive no
> fixes. In particular, half-orm-dev 0.17 relies on half-orm 0.17, which is
> no longer maintained.

## What is half-orm-dev?

- **Patches in Git**: each database change is a patch, developed on its own branch, grouped into semantically versioned releases
- **Tests block integration**: `patch merge` applies the whole release and runs the tests; if they fail, nothing is merged. A patch first tests its model: the constraints it adds, refused as they should be
- **Code generation**: halfORM classes regenerated from the schema
- **Safe deployments**: sequential upgrades with backups, no superuser privileges required

The code you write in the generated classes follows the
[halfORM good practices](https://half-orm.github.io/half-orm/latest/good-practices/): business code in the relation
classes, no repository layer, rules about the data in the schema. New
projects give them to coding assistants in an `AGENTS.md`.

## Installation

Python 3.11+, PostgreSQL 13+, Git 2.38+.

```bash
pip install half-orm-dev
half_orm dev --help
```

## Quick start

```bash
export HALFORM_CONF_DIR=~/.half_orm   # connection settings (default /etc/half_orm)
mkdir -p $HALFORM_CONF_DIR
half_orm dev init myproject --git-origin git@github.com:user/myproject.git
cd myproject
half_orm dev release create minor      # ho-release/0.1.0
half_orm dev patch create 1-author     # ho-patch/1-author
# write Patches/1-author/01_author.sql and tests
half_orm dev patch apply               # rebuild the database, regenerate the code
git add . && git commit -m "Add author table"
half_orm dev patch merge               # tests run; the patch is staged in 0.1.0
half_orm dev release promote prod      # merge into ho-prod, tag v0.1.0
```

See [Get started](https://half-orm.github.io/half-orm-dev/latest/get-started/) for the full walkthrough.

## Contributing

See [CONTRIBUTING.md](https://github.com/half-orm/half-orm-dev/blob/main/CONTRIBUTING.md).

## License

This project is licensed under the [GPL-3.0](https://github.com/half-orm/half-orm-dev/blob/main/LICENSE) license.
