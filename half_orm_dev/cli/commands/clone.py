"""
Clone command - Clone existing half_orm_dev project from Git repository

Clones a Git repository, checks out ho-prod branch, sets up local database,
and restores schema to production version.
"""

import click
from pathlib import Path
from half_orm_dev.repo import Repo, RepoError


@click.command('clone')
@click.argument('git_origin')
@click.option('--database-name', default=None, help='Custom local database name (default: use project name)')
@click.option('--dest-dir', default=None, help='Destination directory name (default: infer from git URL)')
@click.option('--host', default=None, help='PostgreSQL host (default: $PGHOST, then localhost)')
@click.option('--port', default=None, type=int, help='PostgreSQL port (default: $PGPORT, then 5432)')
@click.option('--user', default=None, help='Database user (default: $USER)')
@click.option('--password', default=None, help='Database password (prompts if missing)')
@click.option('--production', is_flag=True, help='Production mode (default: False)')
@click.option('--staging', is_flag=True,
              help='Staging server: production mode that also accepts release candidates')
@click.option('--no-create-db', is_flag=True, help='Skip database creation (database must exist)')
def clone(git_origin, database_name, dest_dir, host, port, user, password, production, staging,
          no_create_db):
    """
    Clone a project and set up its local database.

    Clones GIT_ORIGIN, checks out ho-prod, creates the database (unless
    --no-create-db) with the half_orm_dev metadata, and restores it from the
    production schema (.hop/model/schema.sql and its data). When the project
    has a requirements.txt, a .venv is created with the project installed
    in it. The bootstrap/ scripts are then run, once.

    With --production, the ho-prod-X.Y.Z branches are fetched too, for
    `upgrade` and `rollback`. --staging makes a staging server: a
    production server (read-only, `upgrade` and `rollback` only) whose
    `upgrade` also takes the release candidates vX.Y.Z-rcN. The choice is
    recorded in .hop/staging, which is not committed.

    \b
    Examples:
        $ half_orm dev clone https://github.com/user/project.git
        $ half_orm dev clone https://github.com/user/project.git --database-name my_local_db
        $ half_orm dev clone https://github.com/user/project.git --dest-dir my_project
        $ half_orm dev clone https://github.com/user/project.git --production --no-create-db
        $ half_orm dev clone https://github.com/user/project.git --staging
    """
    try:
        click.echo(f"🔄 Cloning half_orm project from {git_origin}...")
        click.echo()

        # Build connection options
        connection_options = {
            'host': host,
            'port': port,
            'user': user,
            'password': password,
            'production': production or staging,
            'staging': staging,
        }

        # Execute clone
        Repo.clone_repo(
            git_origin=git_origin,
            database_name=database_name,
            dest_dir=dest_dir,
            connection_options=connection_options,
            create_db=not no_create_db
        )

        # Determine project name for success message
        if dest_dir:
            project_name = dest_dir
        else:
            project_name = git_origin.rstrip('/').split('/')[-1]
            if project_name.endswith('.git'):
                project_name = project_name[:-4]

        click.echo()
        click.echo(f"✅ Project '{project_name}' cloned and configured successfully!")
        click.echo(f"   📁 Project directory: {Path.cwd()}")
        click.echo(f"   🗄️  Database restored to production version")
        click.echo()
        click.echo(f"Next steps:")
        click.echo(f"  • cd {project_name}")
        if production or staging:
            click.echo(f"  • half_orm dev upgrade  # Deploy the latest release")
        else:
            click.echo(f"  • half_orm dev patch create <patch_id>  # Start developing")
        click.echo()

    except FileExistsError as e:
        click.echo(f"❌ Error: {e}", err=True)
        click.echo(f"   Remove the existing directory or choose a different destination.", err=True)
        raise click.Abort()

    except RepoError as e:
        click.echo(f"❌ Clone failed: {e}", err=True)
        click.echo()
        click.echo(f"Common issues:")
        click.echo(f"  • Invalid or inaccessible Git URL")
        click.echo(f"  • Missing 'ho-prod' branch in repository")
        click.echo(f"  • Database connection or permission issues")
        click.echo(f"  • Missing model/schema.sql in repository")
        raise click.Abort()

    except Exception as e:
        click.echo(f"❌ Unexpected error: {e}", err=True)
        raise click.Abort()
