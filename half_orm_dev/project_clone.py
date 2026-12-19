"""
clone: an existing project, from its Git origin, with its database.
"""

import os
import subprocess

from pathlib import Path
from typing import Optional

from half_orm_dev.config import Config
from half_orm_dev.database import Database
from half_orm_dev.errors import RepoError
from half_orm_dev.file_executor import execute_bootstrap_files
from half_orm_dev.hop_state import HopState, HopStateError


def clone_project(repo_class,
                  git_origin: str,
                  database_name: Optional[str] = None,
                  dest_dir: Optional[str] = None,
                  connection_options: Optional[dict] = None,
                  create_db: bool = True) -> None:
    """
    Clone existing half_orm_dev project and setup local database.

    This method clones a Git repository, checks out the ho-prod branch,
    creates/configures the local database, and restores the schema to
    the production version.

    Args:
        git_origin: Git repository URL (HTTPS, SSH, file://)
        database_name: Local database name (default: prompt or package_name)
        dest_dir: Clone destination (default: infer from git_origin)
        connection_options: Database connection parameters
            - host (str): PostgreSQL host (default: localhost)
            - port (int): PostgreSQL port (default: 5432)
            - user (str): Database user (default: $USER)
            - password (str): Database password (prompts if None)
            - production (bool): Production environment flag
        create_db: Create database if missing (default: True)

    Raises:
        RepoError: If clone fails, checkout fails, or database setup fails
        FileExistsError: If destination directory already exists

    Workflow:
        1. Determine destination directory from git_origin or dest_dir
        2. Verify destination directory doesn't exist
        3. Clone repository using git clone
        4. Checkout ho-prod branch
        5. Create .hop/alt_config if custom database_name provided
        6. Setup database (create + metadata if create_db=True)
        7. Restore database from model/schema.sql to production version
        8. Install Git hooks (pre-commit, prepare-commit-msg)

    Examples:
        # Interactive with prompts for connection params
        Repo.clone_repo("https://github.com/user/project.git")

        # With custom database name (creates .hop/alt_config)
        Repo.clone_repo(
            "https://github.com/user/project.git",
            database_name="my_local_dev_db"
        )

        # Non-interactive with explicit connection params
        Repo.clone_repo(
            "https://github.com/user/project.git",
            connection_options={'host': 'localhost', 'user': 'dev', 'password': 'secret'}
        )

    Notes:
        - Changes current working directory to cloned project
        - Empty connection_options {} triggers interactive prompts
        - restore_database_from_schema() loads production schema version
        - Returns None (command completes, no return value needed)
    """
    if connection_options is None:
        connection_options = {}
    # Step 1: Determine destination directory
    if dest_dir:
        dest_name = dest_dir
    else:
        # Extract project name from git_origin, remove .git extension
        dest_name = git_origin.rstrip('/').split('/')[-1]
        if dest_name.endswith('.git'):
            dest_name = dest_name[:-4]

    dest_path = Path.cwd() / dest_name
    connection_options = dict(connection_options or {})
    # Not a connection setting: recorded in .hop/staging below (#69)
    staging = connection_options.pop('staging', False)

    # Step 2: Verify destination doesn't exist
    if dest_path.exists():
        raise FileExistsError(
            f"Directory '{dest_name}' already exists in current directory. "
            f"Choose a different destination or remove the existing directory."
        )

    # Step 3: Clone repository
    # Clone fetches all remote refs (branches, tags)
    # setup_production_branches() will create local branches only for ho-prod*
    # Dev branches (ho-patch/*, ho-release/*) remain as remote refs only
    clone_cmd = ["git", "clone", git_origin, str(dest_path)]
    try:
        result = subprocess.run(
            clone_cmd,
            capture_output=True,
            text=True,
            check=True,
            timeout=300  # 5 minutes timeout for clone
        )
    except subprocess.CalledProcessError as e:
        raise RepoError(
            f"Git clone failed: {e.stderr.strip()}"
        ) from e
    except subprocess.TimeoutExpired:
        raise RepoError(
            f"Git clone timed out after 5 minutes. "
            f"Check network connection or repository size."
        )

    # Step 4: Change to cloned directory (required for Repo() singleton)
    os.chdir(dest_path)

    # Step 5: Checkout ho-prod branch
    try:
        result = subprocess.run(
            ["git", "checkout", "ho-prod"],
            capture_output=True,
            text=True,
            check=True,
            cwd=dest_path
        )
    except subprocess.CalledProcessError as e:
        raise RepoError(
            f"Git checkout ho-prod failed: {e.stderr.strip()}. "
            f"Ensure 'ho-prod' branch exists in the repository."
        ) from e

    # Step 5b: The state of the project (#92): ho-state checked out at
    # .hop/ (a project from before 2.1 tracks .hop/ on ho-prod).
    state = HopState(dest_path)
    if state.origin_sha is not None:
        try:
            state.setup()
        except HopStateError as e:
            raise RepoError(f"Could not check out ho-state at .hop/: {e}") from e

    # Step 7: Load config and setup database
    config = Config(dest_path)

    # Step 6: Create .hop/alt_config if custom database name provided
    if database_name:
        alt_config_path = dest_path / '.hop' / 'alt_config'
        try:
            with open(alt_config_path, 'w', encoding='utf-8') as f:
                f.write(database_name)
        except (OSError, IOError) as e:
            raise RepoError(
                f"Failed to create .hop/alt_config: {e}"
            ) from e
    else:
        database_name = config.package_name

    try:
        Database.setup_database(
            database_name=database_name,
            connection_options=connection_options,
            create_db=create_db,
            add_metadata=create_db  # Auto-install metadata for new DB
        )
    except Exception as e:
        raise RepoError(
            f"Database setup failed: {e}"
        ) from e

    # Step 8: Create Repo instance and restore production schema
    repo = repo_class()

    # Step 8b: Setup production branches (create local tracking branches for ho-prod-X.Y.Z)
    if connection_options.get('production'):
        # Production servers need all ho-prod-* branches for rollback support
        repo.hgit.setup_production_branches()

    try:
        repo.restore_database_from_schema()
    except RepoError as e:
        raise RepoError(
            f"Failed to restore database from schema: {e}"
        ) from e

    # If the project declares its own dependencies, give bootstrap
    # scripts a dedicated venv with them installed - rather than
    # whatever happens to be importable in half_orm_dev's own
    # environment.
    venv_python = None
    requirements_file = Path(repo.base_dir) / 'requirements.txt'
    if requirements_file.exists():
        from half_orm_dev.venv_setup import create_project_venv, VenvSetupError
        try:
            venv_python = create_project_venv(Path(repo.base_dir))
        except VenvSetupError as e:
            raise RepoError(f"Failed to set up project virtual environment: {e}") from e

    # Execute bootstrap scripts after restoring schema (one-time initialization)
    bootstrap_dir = Path(repo.base_dir) / 'bootstrap'
    execute_bootstrap_files(
        bootstrap_dir, repo.model,
        venv_python=venv_python, database_name=repo.database_name,
    )

    # Step 9: Set up production marker
    if connection_options.get('production'):
        # Mark this clone as production (read-only): blocks git commit/push via hooks.
        production_marker = Path(dest_path) / '.hop' / 'production'
        production_marker.parent.mkdir(parents=True, exist_ok=True)
        production_marker.touch()

    # Step 9b: A staging server also accepts the release candidates (#69):
    # its own choice, never committed (excluded locally, so that no
    # project needs a .gitignore entry for it).
    if staging:
        (Path(dest_path) / '.hop' / 'staging').touch()
        exclude = Path(dest_path) / '.git' / 'info' / 'exclude'
        exclude.parent.mkdir(parents=True, exist_ok=True)
        with open(exclude, 'a', encoding='utf-8') as f:
            f.write('\n.hop/staging\n')

    # Step 10: Install Git hooks
    repo.install_git_hooks()
