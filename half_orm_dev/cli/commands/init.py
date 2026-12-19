"""
Init command - Initialize new half_orm_dev project (unified workflow)

Orchestrates database setup and project creation in a single command.
This is a convenience wrapper around the existing init-database and init-project logic.
"""

import click
from pathlib import Path
from half_orm import utils
from half_orm.model import Model
from half_orm_dev.database import Database
from half_orm_dev.errors import HalfORMDevError
from half_orm_dev.repo import Repo


class DatabaseExistsWithMetadataError(HalfORMDevError):
    """Raised when database already has metadata (existing project)."""
    pass


class ProjectDirectoryExistsError(HalfORMDevError):
    """Raised when project directory already exists."""
    pass


@click.command('init')
@click.argument('project_name')
@click.option('--host', default=None, help='PostgreSQL host (default: $PGHOST, then localhost)')
@click.option('--port', default=None, type=int, help='PostgreSQL port (default: $PGPORT, then 5432)')
@click.option('--user', default=None, help='Database user (default: $USER)')
@click.option('--password', default=None, help='Database password (prompts if missing)')
@click.option('--git-origin', default=None, help='Git remote origin URL (prompts if missing)')
@click.option('--production', is_flag=True, help='Mark as production environment (default: False)')
@click.option('--force-sync-only', is_flag=True, help='Skip metadata installation, force sync-only mode')
# Overridden by init, which creates the database when it does not exist:
# hidden rather than documented as a choice it is not.
@click.option('--create-db', is_flag=False, default=True, hidden=True)
@click.option('--docker', default='', help='Docker container name for PostgreSQL')
@click.option(
    '--with-meta', is_flag=False, flag_value='__ALL__', default=None,
    metavar='[NAMES]',
    help='Expose half_orm_meta data on the generated Model. Bare flag '
         'exposes everything; pass a comma-separated allowlist of '
         'fully-qualified relation names to expose only those, e.g. '
         '--with-meta=half_orm_meta.identity.user'
)
def init(project_name, host, port, user, password, git_origin, production, force_sync_only, create_db, docker, with_meta):
    """
    Create a project: its database, its Git repository, its Python package.

    PROJECT_NAME is the name of the database, of the project directory
    (created in the current directory) and of the Python package.

    The database is created if it does not exist, and the half_orm_dev
    metadata installed in it. A database that already has them belongs to
    an existing project: use `clone`. A database that exists without them
    gets them once you agree; otherwise, or with --force-sync-only, the
    project is in sync-only mode: code generation only, no patches or
    releases.

    The project directory gets a Git repository on ho-prod, pushed to
    --git-origin (asked for if missing; a bare repository on the same disk
    will do), .hop/ (configuration, releases, model), Patches/, bootstrap/,
    the package generated from the database, tests/ and pyproject.toml.

    \b
    Examples:
        $ half_orm dev init my_blog --git-origin git@github.com:user/my_blog.git
        $ half_orm dev init my_blog --host=localhost --user=dev
        $ half_orm dev init legacy_project --force-sync-only
    """
    try:
        database_name = project_name
        package_name = project_name.replace('-', '_')
        if package_name != project_name:
            click.echo(f"ℹ️  Package name: '{project_name}' → '{package_name}' (hyphens replaced by underscores)")

        click.echo(f"🚀 Initializing half_orm project '{project_name}'...")
        click.echo()

        # ============================================================
        # STEP 1: PRE-FLIGHT CHECKS
        # ============================================================

        # Check 1: Project directory must not exist
        project_dir = Path.cwd() / project_name
        if project_dir.exists():
            raise ProjectDirectoryExistsError(
                f"Directory '{project_name}' already exists in current directory.\n"
                f"Choose a different project name or remove the existing directory."
            )

        # Prepare connection options (will be used by both check and setup)
        connection_options = {
            'host': host,
            'port': port,
            'user': user,
            'password': password,
            'production': production,
            'docker_container': docker
        }

        # Check 2: Database status (exists? has metadata?)
        click.echo(f"🔍 Checking database status...")
        db_exists, has_metadata = _check_database_status(
            database_name, connection_options
        )

        # Check 3: Existing project detection
        if has_metadata:
            raise DatabaseExistsWithMetadataError(
                f"Database '{database_name}' already has half_orm_dev metadata (existing project).\n"
                f"To work on this project, use: half_orm dev clone <git-url>"
            )

        # ============================================================
        # STEP 2: DATABASE SETUP
        # ============================================================

        # Determine metadata installation strategy
        install_metadata = True
        create_db = not db_exists

        if db_exists:
            # Database exists without metadata
            click.echo(f"ℹ️  Database '{database_name}' exists without half_orm_dev metadata.")

            if force_sync_only:
                install_metadata = False
                click.echo("⚠️  Sync-only mode forced: metadata installation skipped.")
            else:
                # Interactive prompt
                install_metadata = click.confirm(
                    "Install half_orm_dev metadata for full development mode?",
                    default=True
                )
                if not install_metadata:
                    click.echo("⚠️  Continuing in sync-only mode (limited functionality).")

            click.echo()

        # Execute database setup (reuses existing Database.setup_database)
        click.echo(f"🗄️  Setting up database '{database_name}'...")
        Database.setup_database(
            database_name=database_name,
            connection_options=connection_options,
            create_db=create_db,
            add_metadata=install_metadata
        )

        click.echo(f"✅ Database '{database_name}' configured successfully.")
        click.echo()

        # ============================================================
        # STEP 3: PROJECT STRUCTURE CREATION
        # ============================================================

        # Prompt for git_origin if not provided
        if not git_origin:
            git_origin = _prompt_for_git_origin(project_name)

        click.echo(f"📁 Creating project structure...")

        # Now safe to instantiate Repo (database is configured)
        if with_meta is None:
            with_half_orm_meta = False
        elif with_meta == '__ALL__':
            with_half_orm_meta = True
        else:
            with_half_orm_meta = with_meta

        repo = Repo()
        repo.init_git_centric_project(
            package_name=package_name,
            git_origin=git_origin,
            with_half_orm_meta=with_half_orm_meta
        )

        # ============================================================
        # STEP 4: SUCCESS MESSAGE
        # ============================================================

        click.echo()
        click.echo(f"✅ Project '{project_name}' initialized successfully!")
        click.echo()
        click.echo("📂 Project structure:")
        click.echo(f"   {project_name}/")
        click.echo(f"   ├── .git/              (ho-prod branch)")
        click.echo(f"   ├── .hop/              (config, releases/, model/)")
        click.echo(f"   ├── Patches/")
        click.echo(f"   ├── bootstrap/")
        click.echo(f"   ├── {package_name}/    (Python package)")
        click.echo(f"   └── tests/")
        click.echo()
        click.echo("🚀 Next steps:")
        click.echo(f"   cd {project_name}/")

        if install_metadata:
            click.echo("   half_orm dev release create minor      # Prepare the next release")
            click.echo("   half_orm dev patch create <patch_id>   # Start developing")
        else:
            click.echo("   half_orm dev sync-package              # Sync Python code with schema")
            click.echo()
            click.echo("   ⚠️  Note: Sync-only mode has limited functionality.")
            click.echo("      To enable full development mode later, you'll need to:")
            click.echo("      1. Install metadata manually in the database")
            click.echo("      2. Reconfigure the project")

    except DatabaseExistsWithMetadataError as e:
        click.echo()
        utils.error(str(e), exit_code=1)

    except ProjectDirectoryExistsError as e:
        click.echo()
        utils.error(str(e), exit_code=1)

    except Exception as e:
        click.echo()
        utils.error(f"Project initialization failed: {e}", exit_code=1)


def _check_database_status(database_name, connection_options):
    """
    Check if database exists and has half_orm_dev metadata.

    Args:
        database_name (str): Name of the database to check
        connection_options (dict): Already collected connection parameters
            - host (str): PostgreSQL host
            - port (int): PostgreSQL port
            - user (str): Database user
            - password (str): Database password
            - production (bool): Production flag

    Returns:
        tuple: (db_exists: bool, has_metadata: bool)
            - (False, False): Database doesn't exist
            - (True, False): Database exists without metadata
            - (True, True): Database exists with metadata (existing project)

    Implementation:
        Attempts connection using Model. If successful, checks for
        half_orm_meta.hop_release table. Uses already-collected parameters
        to avoid re-prompting the user.
    """
    try:
        # Try to create Model instance
        # Model will attempt to read from ~/.half_orm/<database_name> config
        # If config doesn't exist yet, connection will fail and we return (False, False)
        model = Model(database_name)

        # Database exists and is accessible, check for metadata
        has_metadata = model.has_relation('half_orm_meta.hop_release')

        # Clean up
        model.disconnect()

        return (True, has_metadata)

    except FileNotFoundError:
        # Config file doesn't exist yet — expected for a new project
        return (False, False)
    except Exception as e:
        # Database doesn't exist or not accessible yet
        # This is expected for new databases before setup_database runs
        error_msg = str(e).lower()
        if 'does not exist' in error_msg or 'database' in error_msg or 'connection' in error_msg:
            return (False, False)
        else:
            # Unexpected error, re-raise
            raise


def _prompt_for_git_origin(project_name):
    """
    Interactively prompt user for git origin URL.

    Args:
        project_name (str): Project name (used for suggestion)

    Returns:
        str: Git origin URL provided by user

    Prompts:
        "Git remote origin URL (e.g., https://github.com/user/my_blog.git): "

    Validation:
        - Must not be empty
        - Basic URL format check (starts with http/git/ssh)
    """
    click.echo("🔗 Git repository configuration:")
    click.echo(f"   Example: https://github.com/<user>/{project_name}.git")
    click.echo()

    while True:
        git_origin = click.prompt(
            "Git remote origin URL",
            type=str,
            default=""
        )

        # Validation
        if not git_origin or git_origin.strip() == "":
            click.echo("❌ Git origin URL cannot be empty. Please provide a valid URL.")
            continue

        git_origin = git_origin.strip()

        # Basic format validation
        valid_prefixes = ('http://', 'https://', 'git://', 'git@', 'ssh://')
        if not any(git_origin.startswith(prefix) for prefix in valid_prefixes):
            click.echo(
                "⚠️  Warning: Git URL should start with http://, https://, git://, git@, or ssh://\n"
                "   Example: https://github.com/user/repo.git"
            )
            if not click.confirm("Use this URL anyway?", default=False):
                continue

        return git_origin
