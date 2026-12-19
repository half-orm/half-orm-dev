"""The Repo class: the repository of a project, and access to its managers.
"""

from __future__ import annotations

import os
import sys
import shutil
import filecmp
import json
import urllib.parse
import urllib.request
import warnings

from functools import cached_property
from typing import Optional, Tuple
from pathlib import Path
from packaging import version

import half_orm
from half_orm import utils
from half_orm_dev.config import Config, LocalConfig
from half_orm_dev.database import Database
from half_orm_dev.errors import OutdatedHalfORMDevError, RepoError
from half_orm_dev.hgit import HGit
from git.exc import GitCommandError
from half_orm_dev.origin_sync import OriginSync
from half_orm_dev.schema_restore import SchemaRestore
from half_orm_dev.project_clone import clone_project
from half_orm_dev.project_init import ProjectInit
from half_orm_dev.patch_manager import PatchManager, PatchManagerError
from half_orm_dev.release_manager import ReleaseManager, ReleaseManagerError
from half_orm_dev.migration_manager import MigrationManager, MigrationManagerError
from half_orm_dev.release_file import ReleaseFile, ReleaseFileError
from half_orm_dev.hop_state import HopState, HopStateError
from half_orm_dev.decorators import with_dynamic_branch_lock

from .utils import TEMPLATE_DIRS, hop_version


class Repo:
    """Reads and writes the hop repo conf file.

    Implements Singleton pattern to ensure only one instance per base directory.
    """

    # Singleton storage: base_dir -> instance
    _instances = {}

    # Instance variables
    __new = False
    __checked: bool = False
    __base_dir: Optional[str] = None
    __config: Optional[Config] = None
    __local_config: Optional[LocalConfig] = None
    database: Optional[Database] = None
    hgit: Optional[HGit] = None
    _patch_directory: Optional[PatchManager] = None
    _release_manager: Optional[ReleaseManager] = None

    def __new__(cls):
        """Singleton implementation based on current working directory"""
        # Find the base directory for this context
        base_dir = cls._find_base_dir()

        # Return existing instance if it exists for this base_dir
        if base_dir in cls._instances:
            return cls._instances[base_dir]

        # Create new instance
        instance = super().__new__(cls)
        cls._instances[base_dir] = instance
        return instance

    def __init__(self):
        # Only initialize once per instance
        if hasattr(self, '_initialized'):
            return

        self._initialized = True
        self.__check()

    @staticmethod
    def _ensure_state_worktree(base_dir) -> None:
        """In a clone whose .hop/ is not the worktree of ho-state yet (a
        fresh git clone, a clone that pulled the migration to 2.1), check
        ho-state out at .hop/, when the project has it (#92)."""
        if not (os.path.isdir(base_dir) and os.path.exists(os.path.join(base_dir, '.git'))):
            return
        try:
            state = HopState(base_dir)
            if state.is_worktree() or (state.local_sha is None and state.origin_sha is None):
                return
            state.setup()
        except HopStateError as error:
            print(f"⚠️  {error}", file=sys.stderr)
        except OSError:
            pass

    @property
    def hop_state(self) -> 'HopState':
        "The worktree .hop/ of the branch ho-state (#92)."
        return HopState(self.__base_dir)

    @property
    def state_is_shared(self) -> bool:
        """Whether .hop/ is the worktree of ho-state (2.1), rather than a
        directory tracked by every branch (before the migration)."""
        return bool(self.__base_dir) and self.hop_state.is_worktree()

    @classmethod
    def _find_base_dir(cls):
        """Find the base directory for the current context (same logic as __check)"""
        base_dir = os.path.abspath(os.path.curdir)
        while base_dir:
            cls._ensure_state_worktree(base_dir)
            conf_file = os.path.join(base_dir, '.hop', 'config')
            if os.path.exists(conf_file):
                return base_dir
            par_dir = os.path.split(base_dir)[0]
            if par_dir == base_dir:
                break
            base_dir = par_dir
        return os.path.abspath(os.path.curdir)  # fallback to current dir

    @classmethod
    def clear_instances(cls):
        """Clear all singleton instances - useful for testing or cleanup"""
        for instance in cls._instances.values():
            if instance.database and instance.database.model:
                try:
                    instance.database.model.disconnect()
                except Exception:
                    pass
        cls._instances.clear()

    @property
    def new(self):
        "Returns if the repo is being created or not."
        return Repo.__new

    @property
    def checked(self):
        "Returns if the Repo is OK."
        return self.__checked

    @property
    def production(self):
        "Returns the production status of the database"
        return self.database.production

    @property
    def model(self):
        "Returns the Model (halfORM) of the database"
        return self.database.model

    def __check(self):
        """Searches the hop configuration file for the package.
        This method is called when no hop config file is provided.
        Returns True if we are in a repo, False otherwise.
        """
        base_dir = self._find_base_dir()
        while base_dir:
            if self.__set_base_dir(base_dir):
                self.database = Database(self)
                if self.devel:
                    self.hgit = HGit(self)
                self.__checked = True
                # NOTE: Migration is no longer automatic - user must run `half_orm dev migrate`
                # This prevents implicit changes and gives user control over when migration happens

                # Automatically check and update hooks/config (silent, uses cache)
                # This ensures Git hooks are always up-to-date for all commands
                self.check_and_update(silent=True)
                return
            par_dir = os.path.split(base_dir)[0]
            if par_dir == base_dir:
                break
            base_dir = par_dir

    def __set_base_dir(self, base_dir):
        conf_file = os.path.join(base_dir, '.hop', 'config')
        if os.path.exists(conf_file):
            self.__base_dir = base_dir
            self.__config = Config(base_dir)
            self.__local_config = LocalConfig(base_dir)
            self._validate_version()
            return True
        return False

    def _validate_version(self):
        """
        Validate that installed half_orm_dev version meets repository requirement.

        Raises:
            RepoError: If installed version is lower than required hop_version
        """
        required_version = self.__config.hop_version
        if not required_version:
            # No version requirement in .hop/config, skip validation
            return

        installed_version = hop_version()

        try:
            # Use centralized comparison method
            if self.compare_versions(installed_version, required_version) < 0:
                raise OutdatedHalfORMDevError(
                    required_version, installed_version, self.__base_dir)
        except OutdatedHalfORMDevError:
            # Re-raise downgrade errors immediately
            raise
        except RepoError as e:
            # If version parsing fails, log warning but don't block
            warnings.warn(
                f"Could not parse version: installed={installed_version}, "
                f"required={required_version}. Error: {e}",
                UserWarning
            )

    def compare_versions(self, version1: str, version2: str) -> int:
        """
        Compare two version strings using packaging.version.

        Properly handles pre-release versions (alpha, beta, rc) according to PEP 440.

        Args:
            version1: First version string (e.g., "0.17.2-a5")
            version2: Second version string (e.g., "0.17.2-a3")

        Returns:
            -1 if version1 < version2
             0 if version1 == version2
             1 if version1 > version2

        Raises:
            RepoError: If either version string is invalid

        Examples:
            >>> repo.compare_versions("0.17.2-a5", "0.17.2-a3")
            1  # 0.17.2a5 > 0.17.2a3
            >>> repo.compare_versions("0.17.2", "0.17.2-a5")
            1  # 0.17.2 > 0.17.2a5 (release > pre-release)
            >>> repo.compare_versions("0.17.1", "0.17.2")
            -1  # 0.17.1 < 0.17.2
            >>> repo.compare_versions("0.17.2", "0.17.2")
            0  # Equal
        """
        try:
            v1 = version.parse(version1)
            v2 = version.parse(version2)

            if v1 < v2:
                return -1
            elif v1 > v2:
                return 1
            else:
                return 0

        except version.InvalidVersion as e:
            raise RepoError(
                f"Invalid version format: {e}"
            ) from e

    def needs_migration(self) -> bool:
        """
        Check if repository needs migration.

        Compares installed half_orm_dev version with repository's hop_version.

        Returns:
            True if installed version > repository version (migration needed)
            False otherwise

        Examples:
            >>> repo.needs_migration()
            True  # Installed 0.18.0, repo at 0.17.2
        """
        if not hasattr(self, '_Repo__config') or not self.__config:
            return False

        installed_version = hop_version()
        config_version = self.__config.hop_version

        if not config_version:
            return False

        try:
            return self.compare_versions(installed_version, config_version) > 0
        except RepoError:
            # If version comparison fails, assume no migration needed
            return False

    @with_dynamic_branch_lock(lambda self, *args, **kwargs: 'ho-prod')
    def run_migrations_if_needed(self, silent: bool = False) -> dict:
        """
        Run pending migrations using MigrationManager.

        Detects and runs migrations based on current half_orm_dev version
        vs hop_version in .hop/config.

        Behavior:
        - On ho-prod: Runs migration with lock, creates commit, syncs to active branches
        - On other branches: Raises RepoError directing user to checkout ho-prod

        Args:
            silent: If True, suppress informational messages (only show errors)

        Returns:
            dict with keys:
                - migration_needed: bool - True if migration was needed
                - migration_run: bool - True if migration was executed
                - target_version: str - Target version migrated to
                - errors: list - Any errors encountered

        Raises:
            RepoError: If not on ho-prod branch and migration is needed

        Examples:
            # Run migration (raises if not on ho-prod)
            result = repo.run_migrations_if_needed()

            # Check result
            if result['migration_run']:
                print(f"Migrated to {result['target_version']}")
        """
        result = {
            'migration_needed': False,
            'migration_run': False,
            'target_version': None,
            'errors': []
        }

        if self.production:
            raise RepoError(
                "Repository migration is not available on a production server.\n\n"
                "  Production servers are read-only: no commits or pushes to origin.\n"
                "  Run 'half_orm dev migrate' on a development machine first, then deploy."
            )

        self.check_and_update(silent=False)

        try:
            migration_mgr = MigrationManager(self)
            current_version = hop_version()
            result['target_version'] = current_version

            if not migration_mgr.check_migration_needed(current_version):
                return result

            result['migration_needed'] = True

            # From here, all modifications are made by the migration itself.
            self._migration_running = True

            with self.hgit.on_branch('ho-prod', silent=silent):
                # Run migrations on ho-prod
                # Branch sync is handled automatically by the decorator
                migration_result = migration_mgr.run_migrations(
                    target_version=current_version,
                    create_commit=True
                )

                result['errors'] = migration_result.get('errors', [])
                result['regeneration_failures'] = migration_result.get(
                    'regeneration_failures', [])
                result['migration_run'] = True

                # Clean up orphaned ho-staged/* branches (patch IDs in .txt = already in production)
                try:
                    deleted = self.release_manager.cleanup_orphaned_staged_branches()
                    result['orphaned_staged_deleted'] = deleted
                except Exception:
                    result['orphaned_staged_deleted'] = []

                if not silent:
                    applied = migration_result.get('migrations_applied')
                    if applied:
                        print(f"✓ Applied {len(applied)} migration(s)")
                    else:
                        print(f"✓ Updated repository version to {current_version}")

        except RepoError:
            raise
        except MigrationManagerError as e:
            error_msg = f"Migration failed: {e}"
            result['errors'].append(error_msg)
            raise RepoError(error_msg) from e
        except Exception as e:
            error_msg = f"Unexpected migration error: {e}"
            result['errors'].append(error_msg)
            raise RepoError(error_msg) from e
        finally:
            self._migration_running = False

        return result

    # ── synchronization with the origin (origin_sync.py) ─────────────────

    @cached_property
    def origin_sync(self) -> OriginSync:
        "The branches of this clone and those of the origin."
        return OriginSync(self)

    def hop_sync_targets(self, *args, **kwargs) -> tuple:
        "See OriginSync.hop_sync_targets()."
        return self.origin_sync.hop_sync_targets(*args, **kwargs)

    def drop_leftover_recovery_refs(self) -> list:
        "See OriginSync.drop_leftover_recovery_refs()."
        return self.origin_sync.drop_leftover_recovery_refs()

    def check_ready_to_change_origin(self) -> None:
        "See OriginSync.check_ready_to_change_origin()."
        self.origin_sync.check_ready_to_change_origin()

    def sync_with_origin(self) -> None:
        "See OriginSync.sync_with_origin()."
        self.origin_sync.sync_with_origin()

    def sync_and_validate_ho_prod(self) -> None:
        "See OriginSync.sync_and_validate_ho_prod()."
        self.origin_sync.sync_and_validate_ho_prod()

    def commit_and_sync_to_active_branches(self, *args, **kwargs) -> dict:
        "See OriginSync.commit_and_sync_to_active_branches()."
        return self.origin_sync.commit_and_sync_to_active_branches(*args, **kwargs)

    def transaction(self):
        """A GitTransaction on this clone: refuses to push from a mirror."""
        from half_orm_dev.git_transaction import GitTransaction
        return GitTransaction(self.base_dir, before_push=self.hgit._ensure_reference)

    def move_directory_contents(self, old: str, new: str) -> list:
        """
        git mv each entry of directory `old` (relative to the repository)
        into directory `new`, on the current branch.

        An entry already in `new` is left where it is and reported: `git mv`
        would nest it, and which copy is right is the developer's call.
        Nothing happens when `old` does not exist.

        Returns:
            list of str: one message per entry left in `old`.
        """
        base = Path(self.base_dir)
        source = base / old
        if not source.is_dir():
            return []
        left = []
        for entry in sorted(source.iterdir()):
            destination = base / new / entry.name
            if destination.exists():
                left.append(
                    f"{old}/{entry.name} not moved: {new}/{entry.name} exists")
                continue
            destination.parent.mkdir(parents=True, exist_ok=True)
            try:
                self.hgit.mv(str(entry), str(destination))
            except GitCommandError as e:
                left.append(f"{old}/{entry.name} not moved: {e}")
        if source.is_dir() and not any(source.iterdir()):
            source.rmdir()
        return left

    def revert_migration(self) -> str:
        """Revert the most recently tagged migration; returns the version the
        repository is back to. Delegates to MigrationManager."""
        return MigrationManager(self).revert_migration()

    @property
    def base_dir(self):
        "Returns the base dir of the repository"
        return self.__base_dir

    @property
    def name(self):
        "Returns the name of the package"
        return self.__config and self.__config.package_name or None

    @property
    def database_name(self):
        """Returns the database name for DB connection.

        Uses .hop/alt_config if present (for clones with --database-name),
        otherwise falls back to package_name.

        This is different from `name` (package_name) which is used for
        Python module generation.
        """
        alt_config_path = os.path.join(self.__base_dir, '.hop', 'alt_config')
        if os.path.exists(alt_config_path):
            with open(alt_config_path, 'r', encoding='utf-8') as f:
                alt_name = f.read().strip()
                if alt_name:
                    return alt_name
        return self.name

    @property
    def git_origin(self):
        "Returns the git origin registered in .hop/config"
        return self.__config.git_origin
    @git_origin.setter
    def git_origin(self, origin):
        self.__config.git_origin = origin

    @property
    def staging(self):
        """Whether this checkout is a staging server (.hop/staging, #69)."""
        return (Path(self.base_dir) / '.hop' / 'staging').exists()

    @property
    def allow_rc(self):
        """Whether `upgrade` takes release candidates: on a staging server only.

        Not read from .hop/config any more, which every clone shares (#69).
        """
        return self.staging

    def __hop_version_mismatch(self):
        """Returns a boolean indicating if current hop version is different from
        the last hop version used with this repository.
        """
        return hop_version() != self.__config.hop_version

    @property
    def config(self):
        return self.__config

    @property
    def devel(self):
        return self.__config.devel

    @property
    def with_half_orm_meta(self):
        return self.__config.with_half_orm_meta

    @property
    def releases_dir(self):
        """Returns the path to the releases directory (.hop/releases)."""
        return os.path.join(self.__base_dir, '.hop', 'releases')

    @property
    def model_dir(self):
        """Returns the path to the model directory (.hop/model)."""
        return os.path.join(self.__base_dir, '.hop', 'model')

    @property
    def backups_dir(self):
        """
        Returns the path to the backups directory.

        Priority order:
        1. Environment variable HALF_ORM_BACKUPS_DIR
        2. .hop/local_config backups_dir setting
        3. Default: .hop/backups
        """
        # Check environment variable first
        env_backups = os.environ.get('HALF_ORM_BACKUPS_DIR')
        if env_backups:
            return env_backups

        # Check local_config
        if self.__local_config and self.__local_config.backups_dir:
            return self.__local_config.backups_dir

        # Default to .hop/backups
        return os.path.join(self.__base_dir, '.hop', 'backups')

    @property
    def state(self):
        "Returns the state (str) of the repository."
        res = [f'hop version: {utils.Color.bold(hop_version())}']
        res += [f'half-orm version: {utils.Color.bold(half_orm.__version__)}\n']
        if self.__config:
            hop_version_display = utils.Color.red(self.__config.hop_version) if \
                self.__hop_version_mismatch() else \
                utils.Color.green(self.__config.hop_version)
            res += [
                '[Hop repository]',
                f'- base directory: {self.__base_dir}',
                f'- package name: {self.__config.name}',
                f'- hop version: {hop_version_display}'
            ]
            res.append(self.database.state)
            res.append(str(self.hgit))
        return '\n'.join(res)

    @property
    def patch_manager(self) -> PatchManager:
        """
        Get PatchManager instance for patch-centric operations.

        Provides access to Patches/ directory management including:
        - Creating patch directories with minimal README templates
        - Validating patch structure following KISS principles
        - Applying SQL and Python files in lexicographic order
        - Listing and managing existing patches

        Lazy initialization ensures PatchManager is only created when needed
        and cached for subsequent accesses.

        Returns:
            PatchManager: Instance for managing Patches/ operations

        Raises:
            PatchManagerError: If repository not in development mode
            RuntimeError: If repository not properly initialized

        Examples:
            # Apply patch files using repo's model
            applied = repo.patch_manager.apply_patch_files("456-user-auth", repo.model)

            # List all existing patches
            patches = repo.patch_manager.list_all_patches()

            # Get detailed patch structure analysis
            structure = repo.patch_manager.get_patch_structure("456-user-auth")
            if structure.is_valid:
                print(f"Patch has {len(structure.files)} executable files")
        """
        # Validate repository is properly initialized
        if not self.__checked:
            raise RuntimeError(
                "Repository not initialized. PatchManager requires valid repository context."
            )

        # Validate development mode requirement
        if not self.devel:
            raise PatchManagerError(
                "PatchManager operations require development mode. "
                "Enable development mode in repository configuration."
            )

        # Lazy initialization with caching
        if self._patch_directory is None:
            try:
                self._patch_directory = PatchManager(self)
            except Exception as e:
                raise PatchManagerError(
                    f"Failed to initialize PatchManager: {e}"
                ) from e

        return self._patch_directory

    @property
    def release_manager(self) -> ReleaseManager:
        """
        Get ReleaseManager instance for release lifecycle operations.

        Provides access to releases/ directory management including:
        - Preparing new releases (stage files creation)
        - Version calculation and management
        - Release lifecycle (stage → rc → production)
        - Production version tracking

        Lazy initialization ensures ReleaseManager is only created when needed
        and cached for subsequent accesses.

        Returns:
            ReleaseManager: Instance for managing releases/ operations

        Raises:
            RuntimeError: If repository not properly initialized

        Examples:
            # Create new patch release
            result = repo.release_manager.create_release('patch')
            print(f"Created: {result['version']}")

            # Find latest version
            latest = repo.release_manager.find_latest_version()

            # Calculate next version
            next_ver = repo.release_manager.calculate_next_version(latest, 'minor')
        """
        # Validate repository is properly initialized
        if not self.__checked:
            raise RuntimeError(
                "Repository not initialized. ReleaseManager requires valid repository context."
            )

        # Lazy initialization with caching
        if self._release_manager is None:
            self._release_manager = ReleaseManager(self)

        return self._release_manager

    # ── creation of a project (project_init.py, project_clone.py) ────────

    @cached_property
    def project_init(self) -> ProjectInit:
        "Creation of a project: directory, configuration, package, Git repository."
        return ProjectInit(self)

    def init_git_centric_project(self, *args, **kwargs) -> None:
        "See ProjectInit.init_git_centric_project()."
        self.project_init.init_git_centric_project(*args, **kwargs)

    def _write_agent_instructions(self) -> list:
        "See ProjectInit._write_agent_instructions()."
        return self.project_init._write_agent_instructions()

    def _validate_git_origin_url(self, git_origin_url) -> bool:
        "See ProjectInit._validate_git_origin_url()."
        return self.project_init._validate_git_origin_url(git_origin_url)

    @classmethod
    def clone_repo(cls, *args, **kwargs) -> None:
        "See project_clone.clone_project()."
        clone_project(cls, *args, **kwargs)

    def stage_maintenance_file(self, relative_path: str) -> None:
        """Stage a file modified by an automated maintenance operation."""
        if not hasattr(self, '_maintenance_files'):
            self._maintenance_files = []
        abs_path = os.path.join(self.__base_dir, relative_path)
        if os.path.exists(abs_path):
            self.hgit.git_repo.index.add([relative_path])
            if relative_path not in self._maintenance_files:
                self._maintenance_files.append(relative_path)

    def install_git_hooks(self, force: bool = False) -> dict:
        """
        Install or update Git hooks from templates.

        Copies all hooks from templates/git-hooks/ to .git/hooks/ and makes them executable.
        Only updates if hook content has changed or if force=True.

        Args:
            force: If True, always install hooks even if content is identical

        Returns:
            dict with keys:
                'installed': bool - True if any hook was installed/updated
                'action': str - Overall action: 'installed', 'updated', or 'skipped'

        Examples:
            # Install hooks (only if different)
            result = repo.install_git_hooks()
            # → {'installed': True, 'action': 'updated'}

            # Force install
            result = repo.install_git_hooks(force=True)
            # → {'installed': True, 'action': 'installed'}
        """

        hooks_source_dir = os.path.join(TEMPLATE_DIRS, 'git-hooks')
        hooks_dest_dir = os.path.join(self.__base_dir, '.git', 'hooks')

        # Create .git/hooks directory if it doesn't exist
        os.makedirs(hooks_dest_dir, exist_ok=True)

        any_installed = False
        overall_action = 'skipped'

        # Install all hooks from templates/git-hooks/
        for hook_name in os.listdir(hooks_source_dir):
            hook_source = os.path.join(hooks_source_dir, hook_name)
            hook_dest = os.path.join(hooks_dest_dir, hook_name)

            # Skip non-files
            if not os.path.isfile(hook_source):
                continue

            # Determine action for this hook
            if not os.path.exists(hook_dest):
                action = 'installed'
                should_install = True
            elif force:
                action = 'installed'
                should_install = True
            elif not filecmp.cmp(hook_source, hook_dest, shallow=False):
                action = 'updated'
                should_install = True
            else:
                action = 'skipped'
                should_install = False

            # Install if needed
            if should_install:
                shutil.copy(hook_source, hook_dest)
                os.chmod(hook_dest, 0o755)
                any_installed = True
                # Update overall action (installed > updated > skipped)
                if action == 'installed' or overall_action == 'skipped':
                    overall_action = action

        return {
            'installed': any_installed,
            'action': overall_action
        }

    def _check_version_update(self) -> dict:
        """
        Check if a new version of half_orm_dev is available on PyPI.

        Returns:
            dict with keys:
                - current_version: Current installed version
                - latest_version: Latest version on PyPI (or None if check failed)
                - update_available: bool - True if update available
                - error: Error message if check failed

        Examples:
            version_info = repo._check_version_update()
            if version_info['update_available']:
                print(f"Update available: {version_info['latest_version']}")
        """
        result = {
            'current_version': None,
            'latest_version': None,
            'update_available': False,
            'error': None
        }

        # Get current version from version.txt
        try:
            version_file = Path(__file__).parent / 'version.txt'
            if version_file.exists():
                result['current_version'] = version_file.read_text().strip()
        except Exception as e:
            result['error'] = f"Could not read current version: {e}"
            return result

        # Check PyPI for latest version
        try:
            url = "https://pypi.org/pypi/half_orm_dev/json"
            with urllib.request.urlopen(url, timeout=5) as response:
                data = json.loads(response.read().decode())
                result['latest_version'] = data['info']['version']

                # Compare versions using packaging.version for proper semantic versioning
                if result['current_version'] and result['latest_version']:
                    try:
                        current = version.parse(result['current_version'])
                        latest = version.parse(result['latest_version'])
                        if current < latest:
                            result['update_available'] = True
                    except ValueError:
                        # Fallback to string comparison if packaging fails
                        if result['current_version'] != result['latest_version']:
                            result['update_available'] = True

        except Exception as e:
            result['error'] = f"Could not check PyPI: {e}"

        return result

    def check_and_update(
        self,
        dry_run: bool = False,
        silent: bool = True,
    ) -> dict:
        """
        Check and update project configuration.

        Checks project health and updates components as needed. Can be called
        automatically at the start of commands (with silent=True) or explicitly
        by the user (with silent=False).

        Always detects stale branches (branches that no longer exist on remote).
        When not in silent mode, prompts user to delete them.

        Args:
            dry_run: If True, don't make changes, just report what would be done
            silent: If True, don't print messages (for automatic checks)

        Returns:
            dict with keys:
                'hooks': dict from install_git_hooks()
                'stale_branches': dict with 'candidates', 'deleted', 'errors'
                'cache_hit': bool - True if cache was used

        Examples:
            # Automatic check (silent, uses cache)
            result = repo.check_and_update(silent=True)

            # Manual check with stale branch detection
            result = repo.check_and_update(silent=False)

        """


        result = {}

        # 0. Refuse a dirty working tree for an explicit check. ho-prod is
        # brought up to date with the other branches below, in place: it
        # used to be checked out, pulled, and left again, which restored
        # files deleted but not committed on the current branch.
        if self.hgit and not silent:
            if self.hgit.git_repo.is_dirty(untracked_files=False):
                raise RepoError(
                    f"Working directory has uncommitted changes.\n"
                    f"Please commit or stash your changes before running check:\n"
                    f"  git stash\n"
                    f"  OR\n"
                    f"  git add . && git commit -m \"your message\""
                )

        # 0b. Sync all active branches that are behind remote
        # Origin is the source of truth - always sync to match remote
        sync_result = {'synced': [], 'skipped': [], 'errors': []}
        if self.hgit and not dry_run:
            try:
                sync_result = self.hgit.sync_active_branches(
                    pattern="ho-*",
                    dead_branches=self.origin_sync._dead_patch_branches_after_fetch)
                self.origin_sync._report_dead_patch_branches(sync_result)
            except GitCommandError:
                pass  # Best effort - continue even if sync fails
        elif self.hgit:
            # Dry run: learn what origin has, move no local branch.
            try:
                self.hgit.git_repo.remotes.origin.fetch(prune=True)
            except (GitCommandError, IndexError, AttributeError):
                pass  # offline, no remote: report from what is known

        result['branch_sync'] = sync_result

        if self.hgit and not dry_run:
            self.hgit.update_snapshot()

        # 0c. Reload config and validate version after pull/sync.
        # Another developer may have run the migration and pushed a new hop_version.
        # The pull + sync above may have updated .hop/config on the current branch;
        # we must detect that before any further operation.
        if self.hgit:
            try:
                # A clone of before 2.1 that has just pulled the migration
                # lost the .hop/ its branches tracked: ho-state is checked out
                # there first (#92), or the config would be missing.
                self._ensure_state_worktree(self.__base_dir)
                self.__config = Config(self.__base_dir)
                self._validate_version()
            except OutdatedHalfORMDevError:
                raise
            except Exception:
                pass  # offline or version parsing error — don't block

        # 1. Check and update Git hooks
        if not dry_run:
            result['hooks'] = self.install_git_hooks()
        else:
            # Dry run: just check if update would be needed
            hooks_source_dir = os.path.join(TEMPLATE_DIRS, 'git-hooks')
            hooks_dest_dir = os.path.join(self.__base_dir, '.git', 'hooks')

            would_install = False
            would_update = False

            for hook_name in os.listdir(hooks_source_dir):
                hook_source = os.path.join(hooks_source_dir, hook_name)
                hook_dest = os.path.join(hooks_dest_dir, hook_name)

                if not os.path.isfile(hook_source):
                    continue

                if not os.path.exists(hook_dest):
                    would_install = True
                elif not filecmp.cmp(hook_source, hook_dest, shallow=False):
                    would_update = True

            if would_install:
                result['hooks'] = {'installed': False, 'action': 'would_install'}
            elif would_update:
                result['hooks'] = {'installed': False, 'action': 'would_update'}
            else:
                result['hooks'] = {'installed': False, 'action': 'skipped'}

        # 2. Get active branches status and release files
        try:
            # Release files are read from ho-prod, not from the working
            # tree: .hop/ on any other branch is a synced copy, frozen at
            # the last sync that branch received. A branch that stopped
            # receiving them (deleted on origin, never pushed) would
            # otherwise have `hop check` report a release that has since
            # been promoted, over and over, while the pull above had the
            # right answer all along.
            releases_info = None
            if hasattr(self, 'release_manager'):
                releases_info = self.release_manager.get_releases_info_on_ho_prod()

            # Fall back to the working tree when ho-prod cannot be read
            # (no git, no ho-prod yet, project being initialised).
            if releases_info is None and hasattr(self, 'release_manager'):
                releases_info = {}
                releases_dir = Path(self.releases_dir)

                # Read TOML patches files from local filesystem
                try:
                    for toml_file in releases_dir.glob('*-patches.toml'):
                        version = toml_file.stem.replace('-patches', '')

                        try:
                            # Use ReleaseFile to parse directly from filesystem
                            release_file = ReleaseFile(version, releases_dir)
                            metadata = release_file.get_metadata()

                            releases_info[version] = {
                                'patches_file': str(toml_file.relative_to(self.__base_dir)),
                                'candidates': release_file.get_patches(status='candidate'),
                                'staged': release_file.get_patches(status='staged'),
                                'metadata': metadata
                            }
                        except (ReleaseFileError, OSError):
                            # Failed to parse TOML - skip this file
                            pass

                except OSError:
                    pass  # Silent failure - will result in empty releases_info

            result['active_branches'] = self.hgit.get_active_branches_status(
                stage_files=[]  # No longer used with TOML format
            )
            result['releases_info'] = releases_info or {}

            # Production version, read on ho-prod for the same reason.
            production_version = None
            branch_version = None
            if hasattr(self, 'release_manager'):
                production_version = self.release_manager.get_production_version_on_ho_prod()
                try:
                    branch_version = self.release_manager._get_production_version()
                except ReleaseManagerError:
                    # No production version available (e.g., model/ doesn't exist yet)
                    pass
            result['production_version'] = production_version or branch_version

            # Report the gap rather than hiding it: this branch's .hop/
            # predates the current production, so anything read from it
            # here (and any release context rebuilt from it) is stale.
            if (
                production_version and branch_version
                and production_version != branch_version
            ):
                result['branch_behind_ho_prod'] = {
                    'branch': self.hgit.branch,
                    'branch_version': branch_version,
                    'production_version': production_version,
                }

            # Get detached patches. The PatchManager is built if needed: the
            # list used to be shown only when another step had built it,
            # i.e. never for `check` itself.
            detached_patches = []
            try:
                status_map = self.patch_manager.get_patch_status_map()
                detached_patches = [
                    patch_id for patch_id, info in status_map.items()
                    if info.get('status') == 'detached'
                ]
            except PatchManagerError:
                pass  # Not in devel mode, or no PatchManager for this repo
            result['detached_patches'] = detached_patches

        except Exception as e:
            print(f"⚠️  Warning: Failed to gather status info: {e}", file=sys.stderr)
            result['active_branches'] = {
                'current_branch': None,
                'patch_branches': [],
                'release_branches': []
            }
            result['releases_info'] = {}
            result['production_version'] = None
            result['detached_patches'] = []

        # 3. Detect and optionally prune stale branches
        # Always detect stale branches (for display), but only prompt/delete when not silent
        stale_branches_result = {
            'candidates': [],
            'unmerged': [],
            'deleted': [],
            'errors': []
        }

        if not silent:
            # Detect stale branches (dry_run=True to just get the list).
            # The current branch is included: origin is the source of
            # truth, and a branch deleted there has no reason to survive
            # locally just because it happens to be checked out - that is
            # precisely the case where the developer needs to hear about
            # it. Deleting it means leaving it first, which the deletion
            # path handles.
            detect_result = self.hgit.prune_local_branches(
                pattern="ho-*",
                dry_run=True,
                exclude_current=False
            )
            stale_branches_result['candidates'] = detect_result.get('deleted', [])
            stale_branches_result['unmerged'] = detect_result.get('unmerged', [])

        result['stale_branches'] = stale_branches_result

        # 3a. ho-patch/X of merged patches, locally or on the origin: listed
        # here, deleted by the CLI once confirmed (#82).
        result['dead_patch_branches'] = []
        if self.hgit:
            try:
                dead = self.origin_sync.dead_patch_branches()
                remote = {b[len('origin/'):] for b in self.hgit.get_remote_branches()}
                for branch, reason in sorted(dead.items()):
                    where = [w for w, there in (
                        ('local', self.hgit.branch_exists(branch)),
                        ('origin', branch in remote)) if there]
                    if where:
                        result['dead_patch_branches'].append((branch, reason, where))
            except Exception:
                pass  # Best effort

        # 3b. Delete orphaned ho-staged/* branches (patch in a .txt = already in production)
        orphaned_staged_deleted = []
        if not dry_run and hasattr(self, 'release_manager'):
            try:
                orphaned_staged_deleted = self.release_manager.cleanup_orphaned_staged_branches()
            except Exception:
                pass  # Best effort
        result['orphaned_staged_deleted'] = orphaned_staged_deleted

        # 4. Check version (only for explicit checks, not silent)
        if not silent:
            result['version'] = self._check_version_update()
        else:
            result['version'] = None

        return result


    # ── restore of the database (schema_restore.py) ──────────────────────

    @cached_property
    def schema_restore(self) -> SchemaRestore:
        "The database rebuilt from a snapshot or a dump."
        return SchemaRestore(self)

    def restore_database_from_schema(self) -> None:
        "See SchemaRestore.restore_database_from_schema()."
        self.schema_restore.restore_database_from_schema()

    def restore_database_from_version_schema(self, version: str) -> None:
        "See SchemaRestore.restore_database_from_version_schema()."
        self.schema_restore.restore_database_from_version_schema(version)

    def restore_database_from_dump(self, dump_file: Path) -> None:
        "See SchemaRestore.restore_database_from_dump()."
        self.schema_restore.restore_database_from_dump(dump_file)

    def _replace_database_contents(self, sql_files) -> None:
        "See SchemaRestore._replace_database_contents()."
        self.schema_restore._replace_database_contents(sql_files)

    def _deduce_data_path(self, schema_path: Path) -> Tuple[Optional[Path], Optional[str]]:
        "See SchemaRestore._deduce_data_path()."
        return self.schema_restore._deduce_data_path(schema_path)
