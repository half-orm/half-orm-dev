"""
revert-migration command - Revert the last migration.

Uses the annotated git tag ho-migration/<version> created during migration
to identify the exact commits to revert on each branch.

Not available after a production promotion (the tag is deleted at that point).
"""

import click
from half_orm_dev.repo import Repo, RepoError
from half_orm_dev.migration_manager import MigrationManagerError
from half_orm import utils


@click.command('revert-migration')
def revert_migration() -> None:
    """
    Revert the last migration applied by 'half_orm dev migrate'.

    Finds the commits of the migration with the tag ho-migration/<version>,
    and publishes what reverts them in one push: the branches, and the
    version of the repository. All of it, or nothing is changed.

    \b
    Constraints:
      • Must be on ho-prod branch
      • Not possible after a production promotion
      • The migration from 2.0 to 2.1 cannot be reverted

    \b
    Multiple migrations:
      Each call reverts the last one. Install the version the repository
      is back to before reverting the one before.
    """
    try:
        repo = Repo()

        if not repo.checked:
            click.echo(utils.Color.red("❌ Not in a hop repository"), err=True)
            raise click.Abort()

        back_to = repo.revert_migration()
        click.echo(f"✓ {utils.Color.green('Migration reverted successfully.')}")
        click.echo(f"  The repository is back to half-orm-dev {back_to}. Install it:\n"
                   f"    pip install half-orm-dev=={back_to}")

    except (RepoError, MigrationManagerError) as e:
        click.echo(utils.Color.red(f"❌ {e}"), err=True)
        raise click.Abort()
    except Exception as e:
        click.echo(utils.Color.red(f"❌ Unexpected error: {e}"), err=True)
        raise click.Abort()