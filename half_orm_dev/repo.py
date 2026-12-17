"""The pkg_conf module provides the Repo class.
"""

from __future__ import annotations

import os
import sys
import shutil
import subprocess
import filecmp
import json
import urllib.parse
import urllib.request
import time
import keyword
import re
import warnings

from typing import Optional, Tuple
from pathlib import Path
from configparser import ConfigParser
from psycopg import OperationalError
from packaging import version

import half_orm
from half_orm import utils
from half_orm_dev.database import Database
from half_orm_dev.hgit import HGit
from half_orm_dev import modules
from half_orm.model import Model
from git.exc import GitCommandError
from half_orm_dev.patch_manager import PatchManager, PatchManagerError
from half_orm_dev.release_manager import ReleaseManager, ReleaseManagerError
from half_orm_dev.migration_manager import MigrationManager, MigrationManagerError
from half_orm_dev.release_file import ReleaseFile, ReleaseFileError
from half_orm_dev.hop_state import HopState, HopStateError
from half_orm_dev.file_executor import execute_bootstrap_files
from half_orm_dev import sync_lock
from half_orm_dev.release_file import tomli
from half_orm_dev.decorators import with_dynamic_branch_lock

from .utils import TEMPLATE_DIRS, hop_version

def _git_origin_to_https(git_origin: str) -> str:
    """Convert a git remote URL to its HTTPS equivalent for use as Homepage.

    Handles:
      - [user@]<host>:<path>          → https://<host>/<path>  (scp-like)
      - https://... / http://...      → unchanged, credentials removed
      - git://...                     → https://...
      - ssh://[user@]<host>[:port]/   → https://<host>/
    Strips trailing .git suffix.

    An origin that is no network address -- a local path, file://... --
    gives '': setuptools only accepts a URL with a host as Homepage, and
    `pip install -e .` fails on anything else.
    """
    if not git_origin or not git_origin.strip():
        return ''
    url = git_origin.strip().removesuffix('/').removesuffix('.git')
    if '://' in url:
        try:
            parts = urllib.parse.urlsplit(url)
            host, port = parts.hostname, parts.port
        except ValueError:  # invalid port
            return ''
        if not host or parts.scheme not in ('http', 'https', 'git', 'ssh'):
            return ''
        if parts.scheme in ('http', 'https'):
            netloc = host + (f':{port}' if port else '')
            return f'{parts.scheme}://{netloc}{parts.path}'
        return f'https://{host}{parts.path}'
    # scp-like [user@]host:path -- not a path (C:\..., ./a:b, /a:b)
    match = re.match(r'^(?:[^@/]+@)?([^:/\\]{2,}):(.+)$', url)
    if match:
        host, path = match.groups()
        return f'https://{host}/{path.lstrip("/")}'
    return ''


_HOMEPAGE_LINE = re.compile(r'^Homepage\s*=.*\n?', re.MULTILINE)


def _set_pyproject_homepage(pyproject: str, homepage: str) -> str:
    """
    pyproject.toml text with its [project.urls] Homepage set to homepage,
    or removed when homepage is '' -- with [project.urls], once empty.
    """
    if homepage:
        line = f'Homepage = "{homepage}"\n'
        if _HOMEPAGE_LINE.search(pyproject):
            return _HOMEPAGE_LINE.sub(lambda m: line, pyproject, count=1)
        header = re.search(r'^\[project\.urls\]\s*\n', pyproject, re.MULTILINE)
        if header:
            return pyproject[:header.end()] + line + pyproject[header.end():]
        return pyproject.rstrip('\n') + '\n\n[project.urls]\n' + line
    pyproject = _HOMEPAGE_LINE.sub('', pyproject, count=1)
    # [project.urls] left with no entry before the next table or the end
    return re.sub(r'^\[project\.urls\]\s*\n(?=\s*(?:\[|\Z))', '',
                  pyproject, count=1, flags=re.MULTILINE)


def _homepage_is_valid(pyproject: str) -> bool:
    """False when [project.urls] Homepage is set to something setuptools
    refuses (no scheme or no host); True when it is a URL or absent."""
    match = re.search(r'^Homepage\s*=\s*"([^"]*)"', pyproject, re.MULTILINE)
    if not match:
        return True
    parts = urllib.parse.urlsplit(match.group(1))
    return bool(parts.scheme and parts.netloc)


def _pg_command_error_detail(e: Exception) -> str:
    """Format a psql/pg_dump failure with its actual stderr, when available.

    str(subprocess.CalledProcessError) only shows the command and exit
    code - the actual SQL error psql printed to stderr (e.g. which
    statement failed and why) is on e.stderr and would otherwise be
    silently dropped from every RepoError raised around a restore.
    """
    stderr = getattr(e, 'stderr', None)
    if stderr:
        return f"{e}\n{stderr.strip() if isinstance(stderr, str) else stderr}"
    return str(e)


class RepoError(Exception):
    pass

class OutdatedHalfORMDevError(RepoError):
    """Raised when installed half_orm_dev version is older than repository requirement."""
    def __init__(self, required_version: str, installed_version: str, base_dir=None):
        self.required_version = required_version
        self.installed_version = installed_version
        # The repository that asked: what the CLI does about it -- install the
        # version on a development machine, refuse on a production server --
        # depends on what kind of checkout it is.
        self.base_dir = base_dir
        super().__init__(
            f"Repository requires half_orm_dev == {required_version} "
            f"but {installed_version} is installed.\n"
            f"Please run: pip install half_orm_dev=={required_version}"
        )

def _parse_with_half_orm_meta(raw: str) -> 'bool | str':
    """Parse the raw ".hop/config" `with_half_orm_meta` value.

    Stored either as the literal "True"/"False" (booleans, case-insensitive)
    or as a comma-separated allowlist of fully-qualified half_orm_meta.*
    relation names (e.g. "half_orm_meta.identity.user") — passed through
    as-is, half_orm.model.Model does the actual parsing/validation.
    """
    if raw.strip().lower() == 'true':
        return True
    if raw.strip().lower() == 'false' or not raw.strip():
        return False
    return raw.strip()


class Config:
    """
    Configuration manager for half_orm_dev projects.

    Stores project configuration in .hop/config including:
    - package_name: Python package name (immutable, set at init)
    - hop_version: half_orm_dev version
    - git_origin: Git remote URL
    - devel: Development mode flag

    Note: database_name may differ from package_name when cloning with --database-name.
    The package_name is always used for Python module generation.
    """
    __package_name: Optional[str] = None
    __git_origin: str = ''
    __devel: bool = False
    __hop_version: Optional[str] = None
    __with_half_orm_meta: 'bool | str' = False

    def __init__(self, base_dir, **kwargs):
        Config.__file = os.path.join(base_dir, '.hop', 'config')
        # package_name from kwargs takes priority (used during init)
        self.__package_name = kwargs.get('name')
        self.__devel = kwargs.get('devel', False)
        self.__with_half_orm_meta = kwargs.get('with_half_orm_meta', False)
        if os.path.exists(self.__file):
            sys.path.insert(0, base_dir)
            self.read()
        # Fallback to directory name if not set (new project without config)
        if not self.__package_name:
            self.__package_name = Path(base_dir).name

    def read(self):
        "Sets __package_name and __hop_version from .hop/config"
        config = ConfigParser()
        config.read(self.__file)
        self.__hop_version = config['halfORM'].get('hop_version', '')
        self.__git_origin = config['halfORM'].get('git_origin', '')
        self.__devel = config['halfORM'].getboolean('devel', False)
        self.__with_half_orm_meta = _parse_with_half_orm_meta(
            config['halfORM'].get('with_half_orm_meta', 'False')
        )
        # Read package_name from config (takes priority over directory name)
        stored_package_name = config['halfORM'].get('package_name', '')
        if stored_package_name:
            self.__package_name = stored_package_name

    def write(self):
        "Helper: write file in utf8"
        config = ConfigParser()
        self.__hop_version = hop_version()
        data = {
            'hop_version': self.__hop_version,
            'git_origin': self.__git_origin,
            'devel': self.__devel,
            'package_name': self.__package_name or '',
            'with_half_orm_meta': self.__with_half_orm_meta
        }
        config['halfORM'] = data
        with open(Config.__file, 'w', encoding='utf-8') as configfile:
            config.write(configfile)

    @property
    def package_name(self):
        """Returns the package name (alias for name)."""
        return self.__package_name

    @package_name.setter
    def package_name(self, name):
        self.__package_name = name

    @property
    def git_origin(self):
        return self.__git_origin
    @git_origin.setter
    def git_origin(self, origin):
        "Sets the git origin and register it in .hop/config"
        self.__git_origin = origin
        self.write()

    @property
    def hop_version(self):
        return self.__hop_version
    @hop_version.setter
    def hop_version(self, version):
        self.__hop_version = version
        self.write()

    @property
    def devel(self):
        return self.__devel
    @devel.setter
    def devel(self, devel):
        self.__devel = devel

    @property
    def with_half_orm_meta(self):
        return self.__with_half_orm_meta

    @with_half_orm_meta.setter
    def with_half_orm_meta(self, value):
        self.__with_half_orm_meta = value

class LocalConfig:
    """
    Manages local configuration stored in .hop/local_config (not versioned).

    This file contains machine-specific settings that should not be shared
    via Git, such as custom backup directories.
    """
    __backups_dir: Optional[str] = None

    def __init__(self, base_dir):
        self.__file = os.path.join(base_dir, '.hop', 'local_config')
        if os.path.exists(self.__file):
            self.read()

    def read(self):
        """Read local configuration from .hop/local_config"""
        config = ConfigParser()
        config.read(self.__file)
        if 'local' in config:
            self.__backups_dir = config['local'].get('backups_dir')

    def write(self):
        """Write local configuration to .hop/local_config"""
        config = ConfigParser()
        data = {}
        if self.__backups_dir:
            data['backups_dir'] = self.__backups_dir
        if data:
            config['local'] = data
            os.makedirs(os.path.dirname(self.__file), exist_ok=True)
            with open(self.__file, 'w', encoding='utf-8') as configfile:
                config.write(configfile)

    @property
    def backups_dir(self):
        """Returns the configured backups directory, or None if not set"""
        return self.__backups_dir

    @backups_dir.setter
    def backups_dir(self, path):
        """Set the backups directory and save to local_config"""
        self.__backups_dir = path
        self.write()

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

    def hop_sync_targets(self, source_branch: str, patch_branch: str = None) -> tuple:
        """
        The branches that receive the .hop/ of source_branch.

        All the active branches that exist on the origin (ho-prod, the
        release branches, the patch branches; ho-staged/* are frozen), but
        the source, the release branches of a later version than a source
        release branch, and the ho-patch/X whose patch is merged (#82).
        Since 2.1 (#93), no patch branch, but patch_branch: the branch of
        the patch a command moves (detach, attach).

        Returns:
            (targets, skipped): the branch names, and the skipped ones with
            the reason ("ho-patch/X (merged)").
        """
        branches_status = self.hgit.get_active_branches_status()
        # Only branches that still exist on the origin: a stale local branch
        # (ho-patch/X renamed ho-staged/X) is not synced.
        patch_branches = [b['name'] for b in branches_status.get('patch_branches', [])
                          if b.get('exists_on_remote', True)]
        release_branches = [b['name'] for b in branches_status.get('release_branches', [])
                            if b.get('exists_on_remote', True)]
        all_branches = ['ho-prod'] + release_branches + patch_branches

        source_version = None
        if source_branch.startswith('ho-release/'):
            try:
                source_version = version.parse(source_branch.replace('ho-release/', ''))
            except ValueError:
                pass

        # A ho-patch/X whose patch is merged is a leftover: committing to it
        # and pushing it would bring it back on every clone (#82).
        dead = self.dead_patch_branches()

        # 2.1 (#93): a patch branch is the developer's only; half-orm-dev
        # writes nothing on it after its creation.
        shared = self.state_is_shared

        targets, skipped = [], []
        for branch in all_branches:
            if branch == source_branch:
                continue
            if shared and branch.startswith('ho-patch/') and branch != patch_branch:
                continue
            if branch in dead:
                skipped.append(f"{branch} ({dead[branch]})")
                continue
            if source_version and branch.startswith('ho-release/'):
                try:
                    if version.parse(branch.replace('ho-release/', '')) > source_version:
                        skipped.append(f"{branch} (version > {source_version})")
                        continue
                except ValueError:
                    pass
            targets.append(branch)
        return targets, skipped

    @staticmethod
    def hop_copy_changes(source_entries: dict, target_entries: dict) -> dict:
        """
        The changes that give a branch the .hop/ of the source.

        Every file of the source's .hop/ is copied; a file of the target's
        .hop/ that the source does not have is removed, except a release
        file (.hop/releases/X.Y.Z...) of a version the source has no file
        for: the target keeps the releases it knows of and the source does
        not (a later release, on a release branch).

        Args:
            source_entries, target_entries: {path: (mode, object)} of .hop/.

        Returns:
            {path: (mode, object) or None to remove}, for GitTransaction.commit.
        """
        def release_version(path):
            if not path.startswith('.hop/releases/'):
                return None
            match = re.match(r'^(\d+\.\d+\.\d+)[-.]', path[len('.hop/releases/'):])
            return match.group(1) if match else None

        source_versions = {release_version(p) for p in source_entries} - {None}
        changes = {path: entry for path, entry in source_entries.items()
                   if target_entries.get(path) != entry}
        for path in set(target_entries) - set(source_entries):
            is_release = path.startswith('.hop/releases/')
            found = release_version(path)
            if is_release and found and found not in source_versions:
                continue  # a release the source does not know of
            changes[path] = None
        return changes

    def add_hop_sync(self, tx, source_branch: str, source_commit: str, reason: str) -> dict:
        """
        Add to the transaction tx, for every branch that receives the .hop/
        of source_branch (hop_sync_targets), a commit that copies into it
        the .hop/ of source_commit. Built off the working tree; a branch
        whose .hop/ is already the same gets no commit.

        Returns:
            {'synced_branches': [...], 'skipped_branches': [...]}
        """
        targets, skipped = self.hop_sync_targets(source_branch)
        source_entries = tx.entries(source_commit, '.hop/')
        message = f"[HOP] Sync .hop/ from {source_branch} ({reason})"
        synced = []
        for branch in targets:
            base = tx.remote_sha(branch) or tx.local_sha(branch)
            if base is None:
                skipped.append(f"{branch} (not found)")
                continue
            changes = self.hop_copy_changes(source_entries, tx.entries(base, '.hop/'))
            new = tx.commit(base, message, changes) if changes else None
            if new is None:
                skipped.append(branch)
                continue
            tx.update(branch, new)
            synced.append(branch)
        return {'synced_branches': synced, 'skipped_branches': skipped}

    def transaction(self):
        """A GitTransaction on this clone: refuses to push from a mirror."""
        from half_orm_dev.git_transaction import GitTransaction
        return GitTransaction(self.base_dir, before_push=self.hgit._ensure_reference)

    def sync_hop_to_active_branches(
        self,
        reason: str = "update",
        additional_files: list = None,
        removed_files: list = None,
        defer_push: bool = False,
        modified_branches: list = None,
        moved_paths: list = None,
        patch_branch: str = None
    ) -> dict:
        """
        Synchronize .hop/ directory and optional files from current branch to all other active branches.

        This method ensures that any changes made to .hop/ on the current branch
        are propagated to all other active branches (ho-patch/*, ho-release/*, ho-prod).

        The sync logic is:
        - Source: current branch
        - Targets: all active branches + ho-prod - current branch

        Uses git checkout to copy the entire .hop/ directory from current branch,
        ensuring perfect consistency across all branches.

        Args:
            reason: Description of why sync is happening (for commit message)
            additional_files: Optional list of additional file paths to sync
                             (e.g., ['pyproject.toml'] for migration files)
            moved_paths: Optional list of (old, new) directories renamed on
                          each target branch with its own content (cf.
                          move_directory_contents), before any copy.
            removed_files: Optional list of paths to delete on the target
                          branches. The counterpart of additional_files:
                          a `git checkout <source> -- <path>` adds and
                          overwrites but never deletes, so propagating a
                          move takes both halves (e.g. syncing
                          Patches/staged/{id} while removing the stale
                          Patches/{id} copy).
            defer_push: If True, collect branches instead of pushing immediately (for atomic transactions)
            modified_branches: List to collect modified branches when defer_push=True

        Returns:
            dict with keys:
                - synced_branches: List of branch names that were synced
                - skipped_branches: List of branches that were skipped (no changes)
                - errors: List of error messages for failed syncs

        Examples:
            # After modifying .hop/config on ho-prod
            result = repo.sync_hop_to_active_branches("migration 0.17.1 → 0.17.2")
            print(f"Synced {len(result['synced_branches'])} branches")

            # After modifying .hop/ and pyproject.toml on ho-prod
            result = repo.sync_hop_to_active_branches(
                "migration",
                additional_files=['pyproject.toml']
            )

            # Deferred mode (for atomic transactions)
            branches = []
            result = repo.sync_hop_to_active_branches(
                "update",
                defer_push=True,
                modified_branches=branches
            )
            # ... more operations ...
            for branch in branches:
                repo.push_synced_branch(branch)
        """
        result = {
            'synced_branches': [],
            'skipped_branches': [],
            'errors': [],
            'branch_commits': {},  # branch → commit SHA of the sync commit created
        }

        if not self.hgit:
            result['errors'].append("No git repository available")
            return result

        # Source branch is the current branch
        source_branch = self.hgit.branch

        # 2.1 (#92): .hop/ is ho-state, shared by all: only the other files
        # given are copied; with none, there is nothing to do.
        shared = self.state_is_shared
        if shared and not (additional_files or removed_files or moved_paths):
            return result

        try:
            target_branches, skipped = self.hop_sync_targets(source_branch, patch_branch)
            result['skipped_branches'].extend(skipped)
        except Exception as e:
            result['errors'].append(f"Failed to get active branches: {e}")
            return result

        # Phase 1 — local commits only (no push yet).
        # All commits are made locally first so that a failure on any branch
        # can be fully rolled back via git reset --hard, leaving a clean state.
        original_shas = {}   # branch → SHA recorded after checkout/fast-forward
        committed_branches = []  # branches that received a new local commit
        commit_msg = f"[HOP] Sync .hop/ from {source_branch} ({reason})"
        # Branches whose recovery ref was already there: an earlier sync of
        # the same command committed on them and could not push (leftovers
        # of earlier commands are dropped when the command starts, #81).
        # Their ref keeps the state before that commit, and the push is
        # tried again (#80).
        unpushed_branches = []

        def _drop_recovery_ref(branch):
            """A branch with nothing to push needs no recovery (#81)."""
            if branch in unpushed_branches:
                return
            try:
                self.hgit._HGit__git_repo.git.update_ref(
                    '-d', f'refs/hop/sync/before/{branch}')
            except GitCommandError:
                pass

        def _rollback_phase1():
            """Undo all local commits made during Phase 1."""
            for rb, sha in original_shas.items():
                try:
                    self.hgit.checkout(rb)
                    self.hgit._HGit__git_repo.git.reset('--hard', sha)
                except Exception:
                    pass
            try:
                self.hgit.checkout(source_branch)
                self.__config = Config(self.base_dir)
            except Exception:
                pass

        for branch in target_branches:
            try:
                self.hgit.checkout(branch)

                # Fast-forward if behind remote (safe — no local commits lost)
                remote_ref = f"origin/{branch}"
                try:
                    synced, status = self.hgit.is_branch_synced(branch)
                    if not synced and status == "behind":
                        self.hgit._HGit__git_repo.git.reset('--hard', remote_ref)
                except GitCommandError:
                    status = None
                if status == "diverged":
                    # The branch was rewritten on origin, or here: a sync
                    # commit on the local history could not be pushed, and
                    # pushing it by force would undo the rewrite. Left to
                    # the developer.
                    result['errors'].append(
                        f"{branch}: not synced, it has diverged from {remote_ref}. "
                        f"Reconcile it (git checkout {branch} && git pull, or "
                        f"git reset --hard {remote_ref}), then run 'half_orm dev check'."
                    )
                    result['skipped_branches'].append(f"{branch} (diverged)")
                    continue

                # Record SHA after fast-forward: this is the rollback target
                original_shas[branch] = self.hgit._HGit__git_repo.head.commit.hexsha

                # Persist before-SHA as a recovery ref (survives process
                # crashes), unless an earlier sync of this command left one:
                # its commit is not pushed yet (#80).
                try:
                    self.hgit._HGit__git_repo.git.rev_parse(
                        '--verify', '--quiet', f'refs/hop/sync/before/{branch}')
                    if branch not in unpushed_branches:
                        unpushed_branches.append(branch)
                except GitCommandError:
                    try:
                        self.hgit._HGit__git_repo.git.update_ref(
                            f'refs/hop/sync/before/{branch}', original_shas[branch]
                        )
                    except Exception:
                        pass

                self.__config = Config(self.base_dir)

                for old, new in moved_paths or []:
                    for error in self.move_directory_contents(old, new):
                        result['errors'].append(f"{branch}: {error}")

                # Copy .hop/ from source branch (before 2.1)
                if not shared:
                    self.hgit._HGit__git_repo.git.checkout(source_branch, '--', '.hop/')

                if additional_files:
                    for file_path in additional_files:
                        try:
                            self.hgit._HGit__git_repo.git.checkout(source_branch, '--', file_path)
                        except GitCommandError:
                            pass

                if removed_files:
                    for file_path in removed_files:
                        # --ignore-unmatch: a branch that never had the
                        # path is already in the target state.
                        try:
                            self.hgit._HGit__git_repo.git.rm(
                                '-r', '--ignore-unmatch', '--', file_path
                            )
                        except GitCommandError:
                            pass

                # Remove files that exist in target but no longer in source
                if not shared:  # before 2.1: .hop/ is on the branches
                    try:
                        target_files_output = self.hgit._HGit__git_repo.git.ls_files('.hop/')
                        target_files = set(f for f in target_files_output.split('\n') if f.strip())
                        source_files_output = self.hgit._HGit__git_repo.git.ls_tree('-r', '--name-only', source_branch, '.hop/')
                        source_files = set(f for f in source_files_output.split('\n') if f.strip())
                        source_versions = set()
                        for file_path in source_files:
                            if file_path.startswith('.hop/releases/'):
                                filename = file_path.replace('.hop/releases/', '')
                                match = re.match(r'^(\d+\.\d+\.\d+)[-.]', filename)
                                if match:
                                    source_versions.add(match.group(1))
                        safe_to_delete = []
                        for file_path in target_files - source_files:
                            if not file_path:
                                continue
                            if file_path.startswith('.hop/releases/'):
                                filename = file_path.replace('.hop/releases/', '')
                                match = re.match(r'^(\d+\.\d+\.\d+)[-.]', filename)
                                if match:
                                    if match.group(1) in source_versions:
                                        safe_to_delete.append(file_path)
                                else:
                                    safe_to_delete.append(file_path)
                            else:
                                safe_to_delete.append(file_path)
                        for file_path in safe_to_delete:
                            self.hgit._HGit__git_repo.git.rm(file_path)
                    except Exception:
                        pass

                if not shared:
                    self.hgit.add('.hop/')
                if additional_files:
                    for file_path in additional_files:
                        try:
                            self.hgit.add(file_path)
                        except GitCommandError:
                            pass

                # What is staged only: an untracked file of the working tree
                # (a .env the branch does not ignore yet) is not a change to
                # commit, and `git commit` would fail on it (#79).
                status = self.hgit._HGit__git_repo.git.status(
                    '--porcelain', '--untracked-files=no')
                if not status.strip():
                    del original_shas[branch]  # nothing to roll back for this branch
                    if branch in unpushed_branches:
                        # Nothing new, but the commit of the earlier sync
                        # is still to push (#80).
                        committed_branches.append(branch)
                        continue
                    result['skipped_branches'].append(branch)
                    _drop_recovery_ref(branch)
                    continue

                self.hgit.commit('-m', commit_msg)

                result['branch_commits'][branch] = (
                    self.hgit._HGit__git_repo.head.commit.hexsha
                )
                committed_branches.append(branch)

            except Exception as e:
                if branch == 'ho-prod':
                    # ho-prod may have a protective hook that blocks direct
                    # commits. Put ho-prod back as it was so the next
                    # checkout succeeds, then skip gracefully. --hard also
                    # removes the files the sync brought from the source
                    # branch (additional_files, e.g. Patches/detached/<id>):
                    # left untracked, they block checking out a branch that
                    # tracks them. The working tree was clean before the
                    # sync, so nothing else is lost.
                    try:
                        self.hgit._HGit__git_repo.git.reset('--hard', 'HEAD')
                    except Exception:
                        pass
                    original_shas.pop('ho-prod', None)
                    _drop_recovery_ref('ho-prod')
                    result['errors'].append(f"ho-prod: sync skipped (commit blocked): {e}")
                else:
                    # Any other branch failure aborts and rolls back all local commits.
                    _rollback_phase1()
                    raise RepoError(
                        f"Sync commit failed on '{branch}': {e}\n"
                        f"All local sync commits have been rolled back.\n"
                        f"Run 'half_orm dev check' to diagnose."
                    ) from e

        # Return to source branch before pushing
        try:
            self.hgit.checkout(source_branch)
            self.__config = Config(self.base_dir)
        except Exception as e:
            result['errors'].append(f"Failed to return to {source_branch}: {e}")

        # Phase 2 — push all committed branches (or defer)
        # The distributed lock ensures no conflicting pushes; errors here are
        # unexpected but collected rather than raised.
        if defer_push:
            # Deferred mode: collect branches for later push
            if modified_branches is not None:
                modified_branches.extend(committed_branches)
            result['synced_branches'].extend(committed_branches)
        else:
            # Normal mode: push immediately
            for branch in committed_branches:
                try:
                    self.push_synced_branch(branch)
                    result['synced_branches'].append(branch)
                except Exception as e:
                    result['errors'].append(f"{branch}: push failed: {e}")

        return result

    def push_synced_branch(self, branch: str) -> None:
        """Push a branch the .hop/ sync committed to, then drop its recovery
        ref: the branch is safely on the origin, 'recover' has nothing left
        to do for it.

        A deferred push (defer_push=True) must go through here too: a
        recovery ref left behind outlives the command; a later partial
        failure then keeps the lock for it, and 'recover' pushes the branch
        again long after it was renamed or deleted (#81).
        """
        self.hgit.push_branch(branch)
        try:
            self.hgit._HGit__git_repo.git.update_ref(
                '-d', f'refs/hop/sync/before/{branch}')
        except GitCommandError:
            pass

    def dead_patch_branches(self, ref: Optional[str] = None) -> dict:
        """The ho-patch/* branches that must not exist any more (#82).

        `patch merge` renames ho-patch/X to ho-staged/X: once X is staged
        in a release (status staged in X.Y.Z-patches.toml) or listed in a
        release file (X.Y.Z.txt, rc, hotfix), a ho-patch/X branch is a
        leftover, and pushing it again only brings it back to every clone.

        Read from the working tree, or from `ref` (e.g. 'origin/ho-prod',
        to know what the origin says right after a fetch).

        Returns {branch: reason}, e.g. {'ho-patch/2-feature': 'in release
        0.2.0'}.
        """
        files = {}  # file name in .hop/releases/ -> content
        if ref is None:
            releases_dir = Path(self.base_dir) / '.hop' / 'releases'
            if releases_dir.is_dir():
                for path in releases_dir.iterdir():
                    if path.suffix in ('.txt', '.toml') and path.is_file():
                        files[path.name] = path.read_text(encoding='utf-8')
        else:
            git = self.hgit._HGit__git_repo.git
            # ho-state has the release files at its root (#92).
            prefix = 'releases/' if ref.endswith('ho-state') else '.hop/releases/'
            try:
                names = git.ls_tree('--name-only', ref, prefix).splitlines()
            except GitCommandError:
                return {}
            for name in names:
                if name.endswith(('.txt', '.toml')):
                    try:
                        files[os.path.basename(name)] = git.show(f'{ref}:{name}')
                    except GitCommandError:
                        pass

        dead = {}
        for name, content in sorted(files.items()):
            if name.endswith('-patches.toml'):
                version = name[:-len('-patches.toml')]
                try:
                    patches = tomli.loads(content).get('patches', {})
                except tomli.TOMLDecodeError:
                    continue
                for patch_id, entry in patches.items():
                    if isinstance(entry, dict) and entry.get('status') == 'staged':
                        dead.setdefault(
                            f'ho-patch/{patch_id}', f'merged into release {version}')
            elif name.endswith('.txt'):
                version = name[:-len('.txt')]
                for line in content.splitlines():
                    patch_id = line.strip()
                    if patch_id and not patch_id.startswith('#'):
                        dead[f'ho-patch/{patch_id}'] = f'in release {version}'
        return dead

    def _dead_patch_branches_after_fetch(self) -> dict:
        """Dead patch branches, for HGit.sync_active_branches: what the
        origin says (ho-prod's .hop/ just fetched), and what this clone
        already knows (#82)."""
        # Before 2.1, ho-prod's .hop/; since, ho-state (#92).
        ref = 'origin/ho-state' if self.state_is_shared else 'origin/ho-prod'
        dead = self.dead_patch_branches(ref)
        for branch, reason in self.dead_patch_branches().items():
            dead.setdefault(branch, reason)
        return dead

    def _report_dead_patch_branches(self, sync_result: dict) -> None:
        """Say, once per process, which branches of merged patches the
        origin still has and were ignored (#82)."""
        skipped = sync_result.get('skipped') if isinstance(sync_result, dict) else None
        if not isinstance(skipped, list):
            return
        reported = self.__dict__.setdefault('_dead_branches_reported', set())
        dead_on_origin = [
            (branch, status[len('dead: '):])
            for branch, status in skipped
            if status.startswith('dead: ') and branch not in reported]
        if not dead_on_origin:
            return
        reported.update(branch for branch, _ in dead_on_origin)
        print(
            "⚠️  Branches of patches already merged are still on the origin; ignored:\n"
            + '\n'.join(f"  • {b} ({reason})" for b, reason in dead_on_origin)
            + "\n  To delete them: half_orm dev check",
            file=sys.stderr)

    def drop_leftover_recovery_refs(self) -> list:
        """Delete the recovery refs left by earlier commands (#81).

        Only when no sync is pending ('.git/hop-sync-lock' absent): the refs
        then belong to no interrupted operation, 'recover' has nothing to do
        with them. Returns the branches whose ref was deleted.
        """
        if not self.hgit:
            return []
        if os.path.exists(sync_lock.path(self.base_dir)):
            return []
        git = self.hgit._HGit__git_repo.git
        try:
            refs = git.for_each_ref('--format=%(refname)', 'refs/hop/sync/before/')
        except GitCommandError:
            return []
        dropped = []
        for refname in refs.splitlines():
            refname = refname.strip()
            if not refname:
                continue
            try:
                git.update_ref('-d', refname)
                dropped.append(refname[len('refs/hop/sync/before/'):])
            except GitCommandError:
                pass
        return dropped

    def recovery_plan(self) -> list:
        """What 'recover' is going to do, branch by branch, without doing it (#80).

        Returns a list of (branch, action): 'push' when the sync commit is on
        the branch but was not pushed, 'clean up' when the branch did not
        move, 'missing' when there is no local branch of that name, 'dead'
        for the ho-patch/X of a merged patch (#82).
        """
        dead = self.dead_patch_branches()
        git = self.hgit._HGit__git_repo.git
        try:
            refs = git.for_each_ref(
                '--format=%(refname) %(objectname)', 'refs/hop/sync/before/')
        except GitCommandError:
            return []
        plan = []
        for line in refs.splitlines():
            if not line.strip():
                continue
            refname, before_sha = line.split()
            branch = refname[len('refs/hop/sync/before/'):]
            if branch in dead:
                plan.append((branch, 'dead'))
                continue
            try:
                head = git.rev_parse('--verify', '--quiet', f'refs/heads/{branch}')
            except GitCommandError:
                plan.append((branch, 'missing'))
                continue
            plan.append((branch, 'push' if head.strip() != before_sha else 'clean up'))
        return plan

    def recover(self) -> dict:
        """Complete or clean up a sync interrupted by a crash or network failure.

        Reads .git/hop-sync-lock (ownership proof) and refs/hop/sync/before/*
        (branch states before the interrupted sync) then either pushes branches
        whose Phase 1 commit completed, or restores clean state for branches
        where the crash occurred mid-commit.

        Returns a dict: lock_tag, pushed_branches, cleaned_branches, errors.
        """
        result = {
            'lock_tag': None,
            'pushed_branches': [],
            'cleaned_branches': [],
            'ignored_branches': [],  # (branch, reason): neither checked out nor pushed
            'errors': [],
        }

        sync_lock_path = sync_lock.path(self.base_dir)
        try:
            lock_info = sync_lock.read(self.base_dir)
        except OSError as e:
            result['errors'].append(f"Could not read lock file: {e}")
            return result
        if lock_info is None:
            result['errors'].append("No interrupted sync found (.git/hop-sync-lock missing).")
            return result
        lock_tag = lock_info['tag']
        result['lock_tag'] = lock_tag

        # Verify ownership: the lock tag must still exist on origin
        lock_on_origin = False
        try:
            remote_output = self.hgit._HGit__git_repo.git.ls_remote(
                '--tags', 'origin', lock_tag
            )
            lock_on_origin = bool(remote_output.strip())
        except GitCommandError as e:
            result['errors'].append(f"Could not verify lock on origin: {e}")

        if not lock_on_origin:
            self._recover_cleanup_refs(result)
            try:
                os.unlink(sync_lock_path)
            except FileNotFoundError:
                pass
            result['errors'].append(
                "Lock tag not found on origin — it may have expired or been released already."
            )
            return result

        # Read recovery refs: refs/hop/sync/before/<branch> → original SHA
        before_refs = {}
        try:
            refs_output = self.hgit._HGit__git_repo.git.for_each_ref(
                '--format=%(refname) %(objectname)', 'refs/hop/sync/before/'
            )
            for line in refs_output.splitlines():
                if line.strip():
                    refname, sha = line.split()
                    branch = refname[len('refs/hop/sync/before/'):]
                    before_refs[branch] = sha
        except GitCommandError as e:
            result['errors'].append(f"Could not read recovery refs: {e}")

        current_branch = self.hgit._HGit__git_repo.active_branch.name
        dead = self.dead_patch_branches()
        try:
            for branch, before_sha in before_refs.items():
                # Never recreate a branch: a checkout of a branch absent
                # locally would rebuild it from a stale origin/<branch>
                # (DWIM), and the push below bring it back on the origin;
                # nor push the ho-patch/X of a merged patch (#82).
                reason = dead.get(branch)
                if reason is None:
                    try:
                        self.hgit._HGit__git_repo.git.rev_parse(
                            '--verify', '--quiet', f'refs/heads/{branch}')
                    except GitCommandError:
                        reason = 'no local branch'
                if reason is not None:
                    result['ignored_branches'].append((branch, reason))
                    try:
                        self.hgit._HGit__git_repo.git.update_ref(
                            '-d', f'refs/hop/sync/before/{branch}')
                    except GitCommandError as e:
                        result['errors'].append(
                            f"{branch}: could not delete recovery ref: {e}")
                    continue
                try:
                    self.hgit.checkout(branch)
                except GitCommandError as e:
                    result['errors'].append(f"{branch}: checkout failed: {e}")
                    continue

                current_head = self.hgit._HGit__git_repo.head.commit.hexsha
                if current_head != before_sha:
                    # Phase 1 completed but push did not — finish Phase 2
                    try:
                        self.hgit.push_branch(branch)
                        result['pushed_branches'].append(branch)
                    except GitCommandError as e:
                        result['errors'].append(f"{branch}: push failed: {e}")
                        continue
                else:
                    # Crash before commit — repo was clean before, restore it
                    try:
                        self.hgit._HGit__git_repo.git.reset('HEAD')
                        self.hgit._HGit__git_repo.git.checkout('--', '.hop/')
                        result['cleaned_branches'].append(branch)
                    except GitCommandError as e:
                        result['errors'].append(f"{branch}: cleanup failed: {e}")
                        continue

                try:
                    self.hgit._HGit__git_repo.git.update_ref(
                        '-d', f'refs/hop/sync/before/{branch}'
                    )
                except GitCommandError as e:
                    result['errors'].append(f"{branch}: could not delete recovery ref: {e}")
        finally:
            try:
                self.hgit.checkout(current_branch)
            except GitCommandError:
                pass

        try:
            self.hgit.release_branch_lock(lock_tag)
        except GitCommandError as e:
            result['errors'].append(f"Could not release lock '{lock_tag}': {e}")

        try:
            os.unlink(sync_lock_path)
        except FileNotFoundError:
            pass

        # Clean up any remaining recovery refs (e.g., from other branches not in before_refs)
        self._recover_cleanup_refs(result)

        return result

    def _recover_cleanup_refs(self, result: dict) -> None:
        """Delete stale refs/hop/sync/before/* refs (lock already gone)."""
        try:
            refs_output = self.hgit._HGit__git_repo.git.for_each_ref(
                '--format=%(refname)', 'refs/hop/sync/before/'
            )
        except GitCommandError:
            return
        for refname in refs_output.splitlines():
            if refname.strip():
                try:
                    self.hgit._HGit__git_repo.git.update_ref('-d', refname.strip())
                except GitCommandError as e:
                    result['errors'].append(f"Could not delete ref {refname}: {e}")

    def check_ready_to_change_origin(self):
        """
        What a command that changes the origin checks before taking the lock
        (#70), without reaching the origin.

        Raises:
            RepoError: a previous sync was interrupted ('half_orm dev
                recover' first), or the working tree has uncommitted changes.
        """
        if not self.hgit:
            return

        # Block if a previous sync was interrupted — operator must run 'hop recover' first
        try:
            lock_info = sync_lock.read(self.base_dir)
        except OSError:
            lock_info = {'tag': '?'}
        if lock_info is not None:
            raise RepoError(sync_lock.describe(lock_info))

        # Skipped during migration: _migration_running means the dirty check
        # was already done once at the start of run_migrations_if_needed(),
        # and all subsequent modifications are committed by the migration itself.
        if getattr(self, '_migration_running', False):
            return
        git_repo = self.hgit.git_repo
        if git_repo.is_dirty(untracked_files=False):
            status = git_repo.git.status('--short')
            raise RepoError(
                f"Working directory has uncommitted changes.\n"
                f"Please commit or stash your changes before running this command:\n"
                f"  git stash\n"
                f"  OR\n"
                f"  git add . && git commit -m \"your message\"\n"
                f"Dirty files:\n{status}"
            )

    def sync_with_origin(self):
        """
        Bring the local ho-* branches up to date with the origin (#70).

        Run under the ho-prod lock by every command that changes the origin,
        so that nobody pushes in between: fetch --prune, fast-forward every
        ho-* branch behind its origin counterpart (in place, without
        checkout) and create the local ones missing. Then the .hop/config
        received is read, and the installed half_orm_dev checked against it.

        Refuses only what needs the developer: a shared branch (ho-prod,
        ho-release/*) with commits that are not on the origin (only
        half_orm_dev commits on them), a shared or patch branch that has
        diverged, a branch that could not be updated, an origin that cannot
        be reached.

        Raises:
            RepoError: origin unreachable, or branches to reconcile first.
            OutdatedHalfORMDevError: the repository needs a newer half_orm_dev.
        """
        if not self.hgit:
            return

        result = self.hgit.sync_active_branches(
            dead_branches=self._dead_patch_branches_after_fetch)
        self._report_dead_patch_branches(result)

        problems = []
        for branch, error in result.get('errors', []):
            if branch == 'fetch':
                raise RepoError(
                    f"Cannot reach the origin, nothing was changed:\n  {error}\n"
                    f"A command that changes the origin first brings your branches "
                    f"up to date with it. Check the network and the remote "
                    f"(git remote -v), then run the command again."
                )
            problems.append(f"{branch} could not be brought up to date: {error}")

        for branch, status in result.get('skipped', []):
            shared = branch == 'ho-prod' or branch.startswith('ho-release/')
            if status == 'diverged' and (shared or branch.startswith('ho-patch/')):
                problems.append(f"{branch} has diverged from origin/{branch}")
            elif status == 'ahead' and shared:
                problems.append(
                    f"{branch} is ahead of origin/{branch} (commits that are not on the origin)")

        if problems:
            raise RepoError(
                "Your branches must be reconciled with the origin first; nothing was changed:\n"
                + '\n'.join(f"  • {p}" for p in problems) + "\n"
                "Only half_orm dev commits on ho-prod and ho-release/*. To put such a "
                "branch back on the origin without losing anything:\n"
                "  git branch keep-<branch> <branch>      # keep its commits aside\n"
                "  git checkout <branch> && git reset --hard origin/<branch>\n"
                "then bring the commits you need into a patch (git cherry-pick).\n"
                "A ho-patch/* branch that has diverged: git checkout <branch> && git pull --rebase.\n"
                "See Troubleshooting in the documentation."
            )

        # The state: .hop/ brought to origin/ho-state (#92). What a command
        # left in it without publishing it is dropped.
        if self.state_is_shared:
            try:
                self.hop_state.refresh()
            except HopStateError as error:
                raise RepoError(f"Cannot bring .hop/ up to date with origin/ho-state: {error}")

        # The rollback of a failed command restores the branches as they are
        # now, up to date, not as they were when the command started.
        self.hgit.update_snapshot()

        # The .hop/config just received may require a newer half_orm_dev.
        # Raise only when installed < required (tool too old); when installed >
        # required, needs_migration() handles it via the CLI.
        self.__config = Config(self.__base_dir)
        installed_version = hop_version()
        required_version = self.__config.hop_version
        if self.compare_versions(installed_version, required_version) < 0:
            raise OutdatedHalfORMDevError(
                required_version, installed_version, self.__base_dir)

    def sync_and_validate_ho_prod(self):
        """
        check_ready_to_change_origin() then sync_with_origin(), for a caller
        that is not under the lock yet but needs the origin's state (the
        releases in preparation, to choose one for a new patch).
        """
        self.check_ready_to_change_origin()
        self.sync_with_origin()

    def commit_and_sync_to_active_branches(
        self,
        message: str,
        reason: str = None,
        files: list = None,
        removed_files: list = None,
        defer_push: bool = False,
        modified_branches: list = None,
        moved_paths: list = None,
        patch_branch: str = None,
        others: bool = True
    ) -> dict:
        """
        Commit files on current branch, push it, and sync .hop/ to all other active branches.

        This is a unified method that combines:
        1. Stage files (always includes .hop/)
        2. Commit on current branch with provided message
        3. Push current branch (or defer if defer_push=True)
        4. Sync .hop/ to all other active branches

        Args:
            message: Commit message
            reason: Optional reason for sync (if not provided, extracts from message)
            files: Optional list of additional files to stage (beyond .hop/)
            removed_files: Optional list of paths to delete on the other
                          active branches (already removed on this one)
            defer_push: If True, collect branches instead of pushing immediately (for atomic transactions)
            modified_branches: List to collect modified branches when defer_push=True
            moved_paths: Optional list of (old, new) directories, already
                          renamed on this branch, to rename on each other
                          active branch with its own content

        Returns:
            dict: {
                'commit_hash': str,
                'pushed_branch': str or None (if deferred),
                'sync_result': dict from sync_hop_to_active_branches()
            }

        Example:
            # Normal mode (push immediately)
            result = repo.commit_and_sync_to_active_branches(
                message="[HOP] Create release 0.2.0 branch and patches file",
                files=['Patches/0.2.0-candidates.txt']
            )

            # Deferred mode (for atomic transactions)
            branches = []
            result = repo.commit_and_sync_to_active_branches(
                message="[HOP] Move patch to stage",
                defer_push=True,
                modified_branches=branches
            )
            # ... more operations ...
            for branch in branches:
                repo.push_synced_branch(branch)
        """
        result = {
            'commit_hash': None,
            'pushed_branch': None,
            'sync_result': None
        }

        current_branch = self.hgit.branch

        # 2.1 (#92): .hop/ is the worktree of ho-state; its changes are
        # published there, the branches get only the other files.
        shared = self.state_is_shared
        all_files = [] if shared else ['.hop/']
        if files:
            all_files.extend(f for f in files if not (shared and f.startswith('.hop')))

        # 1. Stage files
        for file_path in all_files:
            self.hgit.add(file_path)

        # 2. Commit on current branch (2.1: only if something besides .hop/ changed)
        if shared:
            state_commit = self.hop_state.publish(message)
            result['state_commit'] = state_commit
            if not self.hgit.git_repo.git.diff('--cached', '--name-only').strip():
                self.hgit.update_snapshot()
                result['sync_result'] = {'synced_branches': [], 'skipped_branches': [], 'errors': []}
                if files and any(not f.startswith('.hop') for f in files):
                    result['sync_result'] = self.sync_hop_to_active_branches(
                        reason=reason or message,
                        additional_files=[f for f in files if not f.startswith('.hop')],
                        removed_files=removed_files or None,
                        defer_push=defer_push, modified_branches=modified_branches,
                        moved_paths=moved_paths, patch_branch=patch_branch)
                return result
        commit_hash = self.hgit.commit("-m", message)
        result['commit_hash'] = commit_hash

        # 3. Push current branch (or defer)
        if not defer_push:
            self.hgit.push_branch(current_branch)
            result['pushed_branch'] = current_branch
        else:
            # Collect branch for later push
            if modified_branches is not None:
                modified_branches.append(current_branch)
            result['pushed_branch'] = None  # Deferred

        # 4. Extract reason from message if not provided
        if reason is None:
            # Try to extract a short reason from commit message
            # Remove common prefixes like "[HOP]" and take first part
            reason_text = message.replace('[HOP]', '').strip()
            # Take first sentence or first 50 chars
            if '.' in reason_text:
                reason = reason_text.split('.')[0]
            else:
                reason = reason_text[:50]

        if not others:
            # The files concern the current branch only (attach-patch, #93).
            result['sync_result'] = {'synced_branches': [], 'skipped_branches': [], 'errors': []}
            self.hgit.update_snapshot()
            return result

        # 5. Sync .hop/ (and additional files) to all other active branches
        # Filter out .hop/ since sync_hop_to_active_branches always syncs it
        additional_files = [f for f in (files or []) if not f.startswith('.hop')]
        sync_result = self.sync_hop_to_active_branches(
            reason=reason,
            additional_files=additional_files if additional_files else None,
            removed_files=removed_files if removed_files else None,
            defer_push=defer_push,
            modified_branches=modified_branches,
            moved_paths=moved_paths,
            patch_branch=patch_branch
        )
        result['sync_result'] = sync_result
        for error in sync_result.get('errors', []):
            print(f"⚠️  Sync: {error}", file=sys.stderr)

        self.hgit.update_snapshot()

        return result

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

    def revert_migration(self) -> None:
        """Revert the most recently tagged migration. Delegates to MigrationManager."""
        mgr = MigrationManager(self)
        mgr.revert_migration()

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
            # Create new patch directory
            repo.patch_manager.create_patch_directory("456-user-auth")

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

    def clear_patch_directory_cache(self) -> None:
        """
        Clear cached PatchManager instance.

        Forces re-initialization of PatchManager on next access.
        Useful for testing or when repository configuration changes.

        Examples:
            # Clear cache after configuration change
            repo.clear_patch_directory_cache()

            # Next access will create fresh instance
            new_patch_dir = repo.patch_manager
        """
        self._patch_directory = None

    def has_patch_directory_support(self) -> bool:
        """
        Check if repository supports PatchManager operations.

        Validates that repository is in development mode and properly
        initialized without actually creating PatchManager instance.

        Returns:
            bool: True if PatchManager operations are supported

        Examples:
            if repo.has_patch_directory_support():
                patches = repo.patch_manager.list_all_patches()
            else:
                print("Repository not in development mode")
        """
        return self.__checked and self.devel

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

    def clear_release_manager_cache(self) -> None:
        """
        Clear cached ReleaseManager instance.

        Forces re-initialization of ReleaseManager on next access.
        Useful for testing or when repository configuration changes.

        Examples:
            # Clear cache after configuration change
            repo.clear_release_manager_cache()

            # Next access will create fresh instance
            new_release_mgr = repo.release_manager
        """
        self._release_manager = None

    def init_git_centric_project(self, package_name, git_origin, with_half_orm_meta=False):
        """
        Initialize new halfORM project with Git-centric architecture.

        Creates a complete project structure with Git repository, configuration,
        and generated Python package from database schema. This is the main entry
        point for creating new projects, replacing the legacy init(package_name, devel)
        workflow.

        Args:
            package_name: Name for the project directory and Python package
            git_origin: Git remote origin URL (HTTPS, SSH, or Git protocol)
            with_half_orm_meta (bool | str): If True, the generated package's
                Model is instantiated with with_half_orm_meta=True, exposing
                every half_orm_meta schema relation. If a comma-separated
                string of fully-qualified dotted relation names (e.g.
                "half_orm_meta.identity.user"), only those are exposed —
                an explicit opt-in allowlist, forwarded as-is to Model.

        Raises:
            ValueError: If package_name or git_origin are invalid
            FileExistsError: If project directory already exists
            OperationalError: If database connection fails

        Process:
            1. Validate package name and git origin URL
            2. Verify database is configured
            3. Connect to database and detect mode (metadata → devel=True)
            4. Create project directory structure
            5. Generate configuration files (.hop/config with git_origin)
            6. Create Git-centric directories (Patches/, releases/)
            7. Initialize Database instance (self.database)
            8. Generate Python package structure
            9. Initialize Git repository with ho-prod branch
            10. Generate template files (README, .gitignore, pyproject.toml,
                AGENTS.md and CLAUDE.md for coding assistants)
            11. Save model/schema-0.0.0.sql

        Git-centric Architecture:
            - Main branch: ho-prod (replaces hop_main)
            - Patch branches: ho-patch/<patch-name>
            - Directory structure: Patches/<patch-name>/ for schema files
            - Release management: releases/X.Y.Z-stage.txt workflow

        Mode Detection:
            - Full development mode: Database has half_orm_meta schemas
            - Sync-only mode: Database lacks metadata (read-only package sync)

        Examples:
            # After database configuration with valid git origin
            repo = Repo()
            repo.init_git_centric_project(
                "my_blog",
                "https://github.com/user/my_blog.git"
            )
            # → Creates my_blog/ with full development mode if metadata present

            # With SSH URL
            repo.init_git_centric_project(
                "my_app",
                "git@github.com:user/my_app.git"
            )

            # Self-hosted Git server
            repo.init_git_centric_project(
                "company_project",
                "https://git.company.com/team/project.git"
            )

        Migration Notes:
            - Replaces Repo.init(package_name, devel) from legacy workflow
            - Database creation moved to separate init-database command
            - Mode detection replaces explicit --devel flag
            - Git branch naming updated (hop_main → ho-prod)
            - git_origin is now mandatory (was optional/auto-discovered)
        """
        # Step 1: Validate and normalize package name (e.g. hyphens → underscores)
        package_name = self._validate_package_name(package_name)

        # Step 1b: Validate git origin URL (EARLY validation)
        self._validate_git_origin_url(git_origin)

        # Step 2: Connect to database and detect mode
        devel_mode = self._detect_development_mode(package_name)

        # Step 4: Setup project directory
        self._create_project_directory(package_name)

        # Step 5: Initialize configuration (now includes git_origin)
        self._initialize_configuration(package_name, devel_mode, git_origin.strip(), with_half_orm_meta)

        # Step 6: Create Git-centric directories
        self._create_git_centric_structure()

        # Step 7: Initialize Database instance (CRITICAL - must be before generate)
        self.database = Database(self)

        # Step 8: Generate Python package
        self._generate_python_package()

        # Step 9: Generate template files
        self._generate_template_files()

        # Step 10: Save initial schema dump
        self._dump_initial_schema()

        # Step 11: Initialize Git repository with ho-prod branch
        self._initialize_git_repository()

        # step 12: Protect ho-prod from direct commits
        self.install_git_hooks()

    def stage_maintenance_file(self, relative_path: str) -> None:
        """Stage a file modified by an automated maintenance operation."""
        if not hasattr(self, '_maintenance_files'):
            self._maintenance_files = []
        abs_path = os.path.join(self.__base_dir, relative_path)
        if os.path.exists(abs_path):
            self.hgit.git_repo.index.add([relative_path])
            if relative_path not in self._maintenance_files:
                self._maintenance_files.append(relative_path)

    def commit_maintenance_files(self, message: str = 'update maintenance files') -> bool:
        """Commit all staged maintenance files in a single [HOP] commit (skip hooks)."""
        if not getattr(self, '_maintenance_files', None):
            return False
        try:
            self.hgit.git_repo.index.commit(
                f'[HOP] {message}',
                skip_hooks=True,
            )
            self._maintenance_files = []
            return True
        except Exception:
            return False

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
                    dead_branches=self._dead_patch_branches_after_fetch)
                self._report_dead_patch_branches(sync_result)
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
                dead = self.dead_patch_branches()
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

    def _validate_package_name(self, package_name):
        """
        Validate package name follows Python package naming conventions.

        Args:
            package_name (str): Package name to validate

        Raises:
            ValueError: If package name is invalid

        Rules:
            - Not None or empty
            - Valid Python identifier (letters, numbers, underscore)
            - Cannot start with digit
            - Recommended: lowercase with underscores

        Examples:
            _validate_package_name("my_blog")      # Valid
            _validate_package_name("my-blog")      # Valid (converted to my_blog)
            _validate_package_name("9invalid")     # Raises ValueError
            _validate_package_name("my blog")      # Raises ValueError
        """
        # Check for None
        if package_name is None:
            raise ValueError("Package name cannot be None")

        # Check type
        if not isinstance(package_name, str):
            raise ValueError(f"Package name must be a string, got {type(package_name).__name__}")

        # Check for empty string
        if not package_name or not package_name.strip():
            raise ValueError("Package name cannot be empty")

        # Clean the name
        package_name = package_name.strip()

        # Convert hyphens to underscores (common convention)
        normalized_name = package_name.replace('-', '_')

        # Check if starts with digit
        if normalized_name[0].isdigit():
            raise ValueError(f"Package name '{package_name}' cannot start with a digit")

        # Check for valid Python identifier characters
        # Allow only letters, numbers, and underscores
        if not normalized_name.replace('_', '').isalnum():
            raise ValueError(
                f"Package name '{package_name}' contains invalid characters. "
                "Use only letters, numbers, underscore, and hyphen."
            )

        # Check for Python reserved keywords
        if keyword.iskeyword(normalized_name):
            raise ValueError(
                f"Package name '{package_name}' is a Python reserved keyword"
            )

        # Store normalized name for later use
        return normalized_name

    def _detect_development_mode(self, package_name):
        """
        Detect development mode based on metadata presence in database.

        Automatically determines if full development mode (with patch management)
        or sync-only mode based on half_orm_meta schemas presence.

        Args:
            package_name (str): Database name to check

        Returns:
            bool: True if metadata present (full mode), False if sync-only

        Detection Logic:
            - Query database for half_orm_meta.hop_release table
            - Present → devel=True (full development mode)
            - Absent → devel=False (sync-only mode)

        Examples:
            # Database with metadata
            mode = _detect_development_mode("my_blog")
            assert mode is True  # Full development mode

            # Database without metadata
            mode = _detect_development_mode("legacy_db")
            assert mode is False  # Sync-only mode
        """
        from half_orm.model import Model # Needed here for tests ?

        # Check if we already have a Model instance (from _verify_database_configured)
        if hasattr(self, 'database') and self.database and hasattr(self.database, 'model'):
            model = self.database.model
        else:
            # Create new Model instance
            model = Model(package_name)

        # Check for metadata table presence
        return model.has_relation('half_orm_meta.hop_release')

    def _create_project_directory(self, package_name):
        """
        Create project root directory with validation.

        Args:
            package_name (str): Name for project directory

        Raises:
            FileExistsError: If directory already exists
            OSError: If directory creation fails

        Process:
            1. Build absolute path from current directory
            2. Check directory doesn't already exist
            3. Create directory
            4. Store path in self.__base_dir

        Examples:
            # Success case
            _create_project_directory("my_blog")
            # Creates: /current/path/my_blog/

            # Error case
            _create_project_directory("existing_dir")
            # Raises: FileExistsError
        """
        # Build absolute path
        cur_dir = os.path.abspath(os.path.curdir)
        project_path = os.path.join(cur_dir, package_name)

        # Check if directory already exists
        if os.path.exists(project_path):
            raise FileExistsError(
                f"Directory '{package_name}' already exists at {project_path}.\n"
                "Choose a different project name or remove the existing directory."
            )

        # Create directory
        try:
            os.makedirs(project_path)
        except PermissionError as e:
            raise PermissionError(
                f"Permission denied: Cannot create directory '{project_path}'.\n"
                f"Check your write permissions for the current directory."
            ) from e
        except OSError as e:
            raise OSError(
                f"Failed to create directory '{project_path}': {e}"
            ) from e

        # Store base directory path
        self._Repo__base_dir = project_path

        return project_path


    def _initialize_configuration(self, package_name, devel_mode, git_origin, with_half_orm_meta=False):
        """
        Initialize .hop/config file with project settings.

        Creates .hop directory and config file with project metadata including
        package name, hop version, development mode, and git origin URL.

        Args:
            package_name: Name of the Python package
            devel_mode: Boolean indicating full development vs sync-only mode
            git_origin: Git remote origin URL

        Creates:
            .hop/config file with INI format containing:
            - package_name: Project/package name
            - hop_version: Current half_orm_dev version
            - devel: Development mode flag
            - git_origin: Git remote URL

        Examples:
            _initialize_configuration("my_blog", True, "https://github.com/user/my_blog.git")
            # Creates .hop/config:
            # [halfORM]
            # package_name = my_blog
            # hop_version = 0.17.0
            # devel = True
            # git_origin = https://github.com/user/my_blog.git
        """
        # Create .hop directory
        hop_dir = os.path.join(self.__base_dir, '.hop')
        os.makedirs(hop_dir, exist_ok=True)

        # Initialize Config object (stores git_origin)
        self.__config = Config(
            self.__base_dir, name=package_name, devel=devel_mode,
            with_half_orm_meta=with_half_orm_meta
        )

        # Set git_origin in config
        self.__config.git_origin = git_origin

        # Write config file (Config.write() handles the actual file writing)
        self.__config.write()

    def _create_git_centric_structure(self):
        """
        Create Git-centric directory structure for patch management.

        Creates directories required for Git-centric workflow:
        - Patches/ for patch development
        - .hop/releases/ for release management
        - .hop/model/ for schema snapshots
        - .hop/backups/ for database backups (or custom location)

        Only created in development mode (devel=True).

        Directory Structure:
            Patches/
            ├── README.md          # Patch development guide
            .hop/
            ├── releases/
            │   └── README.md      # Release workflow guide
            ├── model/
            └── backups/

        Examples:
            # Development mode
            _create_git_centric_structure()
            # Creates: Patches/, .hop/releases/, .hop/model/, .hop/backups/

            # Sync-only mode
            _create_git_centric_structure()
            # Skips creation (not needed for sync-only)
        """
        # Only create structure in development mode
        if not self.__config.devel:
            return

        # Create directories
        patches_dir = os.path.join(self.__base_dir, 'Patches')
        releases_dir = self.releases_dir
        model_dir = self.model_dir
        backups_dir = self.backups_dir
        bootstrap_dir = os.path.join(self.__base_dir, 'bootstrap')

        os.makedirs(patches_dir, exist_ok=True)
        os.makedirs(releases_dir, exist_ok=True)
        os.makedirs(model_dir, exist_ok=True)
        os.makedirs(backups_dir, exist_ok=True)
        os.makedirs(bootstrap_dir, exist_ok=True)

        # Create README files for guidance
        patches_readme = os.path.join(patches_dir, 'README.md')
        with open(patches_readme, 'w', encoding='utf-8') as f:
            f.write("""# Patches Directory

Each patch is a directory `Patches/<patch-id>/`, created by
`half_orm dev patch create <patch-id>` on its branch `ho-patch/<patch-id>`.
Once merged, it moves to `Patches/staged/<patch-id>/`; a detached patch is
in `Patches/detached/<patch-id>/`.

## Files

Executed in the lexicographic order of their names (use `01_`, `02_`...):

- `*.sql`: run on the database connection
- `*.psql`: run with psql (meta-commands allowed)
- `*.py`: run with the project's Python

## Workflow

1. `half_orm dev patch create <patch-id>`
2. Add the files to `Patches/<patch-id>/`
3. `half_orm dev patch apply`, write the code and the tests, commit
4. `half_orm dev patch merge`

Documentation: https://half-orm.github.io/half-orm-dev/
""")

        releases_readme = os.path.join(releases_dir, 'README.md')
        with open(releases_readme, 'w', encoding='utf-8') as f:
            f.write("""# Releases Directory

The content of every release of the project.

```
.hop/releases/
├── 1.3.5.txt            # production 1.3.5: its patches, in order
├── 1.3.5.post1.txt      # hotfix 1 of 1.3.5
├── 1.3.6-rc1.txt        # release candidate 1 of 1.3.6
└── 1.3.6-patches.toml   # 1.3.6 in preparation: its patches and their state
```

Managed by half-orm-dev: do not edit these files.

- `half_orm dev release create patch|minor|major`: new X.Y.Z-patches.toml
- `half_orm dev patch merge`: a candidate patch becomes staged
- `half_orm dev release promote rc`: X.Y.Z-rcN.txt, tag vX.Y.Z-rcN
- `half_orm dev release promote prod`: X.Y.Z.txt, tag vX.Y.Z
- `half_orm dev upgrade`: applies the releases on a production server

Documentation: https://half-orm.github.io/half-orm-dev/
""")

        bootstrap_readme = os.path.join(bootstrap_dir, 'README.md')
        with open(bootstrap_readme, 'w', encoding='utf-8') as f:
            f.write("""# Bootstrap Scripts

This directory contains data initialization scripts executed on empty databases.

## File Naming

Files are named with alphabetic prefixes for execution order:
- `01-init-roles.sql`
- `02-seed-config.py`
- `03-reference-data.sql`

Files are executed **alphabetically** (not numerically parsed).

## Execution Context

Bootstrap scripts run **once**: when a brand-new instance is created via
`clone`. They do NOT run on `patch apply`, `patch merge`, or
`release promote` - there is no database reset between those, so a
script that isn't independently idempotent would corrupt the database if
it ran more than once.

Reserve `bootstrap/` for data that is genuinely specific to *this*
instance (e.g. an initial admin account, a per-site secret) - never for
reference/system data that every instance should have.

Reference/system data that every instance should ship with (e.g. a new
system role) does NOT belong in `bootstrap/`: write it as ordinary
idempotent DML in a **patch** instead. It reaches existing instances
through the normal `half_orm dev upgrade` path, and gets captured automatically
in `model/data-X.Y.Z.sql` (the schema+data snapshot restored by every
`patch apply`) once shipped - `bootstrap/` scripts never are.

## Python Files

Python files can define a `run(model)` function to share the database connection:

```python
def run(model):
    # model is the halfORM Model instance with active connection
    MyModel = model.get_relation_class('schema.table')
    MyModel(field='value').ho_insert()
```

Without `run(model)`, the file executes as a subprocess (must handle own connection).

## SQL Files

SQL files can use any SQL commands:

```sql
-- Initialize roles
INSERT INTO public.roles (name) VALUES ('admin'), ('user');
```

## Notes

- No tracking mechanism (files execute on every restore)
- Not idempotent (assumes empty database)
- Maintained manually by developers
""")

    def _generate_python_package(self):
        """
        Generate Python package structure from database schema.

        Uses modules.generate() to create Python classes for database tables.
        Creates hierarchical package structure matching database schemas.

        Process:
            1. Call modules.generate(self)
            2. Generates: <package>/<package>/<schema>/<table>.py
            3. Creates __init__.py files for each level
            4. Generates base_test.py and sql_adapter.py

        Generated Structure:
            my_blog/
            └── my_blog/
                ├── __init__.py
                ├── base_test.py
                ├── sql_adapter.py
                └── public/
                    ├── __init__.py
                    ├── user.py
                    └── post.py

        Examples:
            _generate_python_package()
            # Generates complete package structure from database
        """
        # Delegate to existing modules.generate()
        modules.generate(self)

    def _initialize_git_repository(self):
        """
        Initialize Git repository with ho-prod main branch.

        Replaces hop_main branch naming with ho-prod for Git-centric workflow.

        Process:
            1. Initialize Git repository via HGit
            2. Create initial commit
            3. Set main branch to ho-prod
            4. Configure remote origin (if available)

        Branch Naming:
            - Main branch: ho-prod (replaces hop_main)
            - Patch branches: ho-patch/<patch-name>

        Examples:
            _initialize_git_repository()
            # Creates: .git/ with ho-prod branch
        """
        # Delegate to existing hgit.HGit.init
        self.hgit = HGit().init(self.__base_dir, self.__config.git_origin)
        # The state of the project (#92): ho-state, from the files written
        # in .hop/, checked out at .hop/.
        try:
            HopState(self.__base_dir).create_from_directory('[HOP] Initial state (release: 0.0.0)')
        except Exception as error:
            utils.error(f'Could not create the branch ho-state: {error}\n', exit_code=1)

    def _generate_template_files(self):
        """
        Generate template files for project configuration.

        Creates standard project files:
        - README.md: Project documentation
        - .gitignore: Git exclusions
        - pyproject.toml: Python packaging (PEP 517/518)
        - AGENTS.md, CLAUDE.md: instructions for coding assistants
          (see _write_agent_instructions)

        Templates read from TEMPLATE_DIRS and formatted with project variables.

        Examples:
            _generate_template_files()
            # Creates: README.md, .gitignore, pyproject.toml
        """
        # Read templates
        readme_template = utils.read(os.path.join(TEMPLATE_DIRS, 'README'))
        pyproject_template = utils.read(os.path.join(TEMPLATE_DIRS, 'pyproject.toml'))
        git_ignore = utils.read(os.path.join(TEMPLATE_DIRS, '.gitignore'))

        # Format templates with project variables
        package_name = self.__config.package_name

        homepage = _git_origin_to_https(self.git_origin)
        pyproject = _set_pyproject_homepage(pyproject_template.format(
            dbname=package_name,
            package_name=package_name,
            half_orm_dev_version=hop_version(),
            homepage=homepage
        ), homepage)

        readme = readme_template.format(
            hop_version=hop_version(),
            dbname=package_name,
            package_name=package_name
        )

        # Write files
        utils.write(os.path.join(self.__base_dir, 'pyproject.toml'), pyproject)
        utils.write(os.path.join(self.__base_dir, 'README.md'), readme)
        utils.write(os.path.join(self.__base_dir, '.gitignore'), git_ignore)
        self._write_agent_instructions()

    # Written once, at init, and the project's afterwards: never regenerated.
    AGENT_INSTRUCTIONS = ('AGENTS.md', 'CLAUDE.md')

    def _write_agent_instructions(self):
        """
        Write the instructions for coding assistants of a new project.

        AGENTS.md (the common convention) says how the project is developed:
        schema changes as SQL patches, code between the PLACE YOUR CODE
        marks, generated tests left alone, and the halfORM good practices.
        CLAUDE.md, read by Claude Code, imports it. A file that already
        exists is left untouched: both belong to the project.

        Returns:
            list of str: the names of the files written.
        """
        package_name = self.__config.package_name
        written = []
        for name in self.AGENT_INSTRUCTIONS:
            path = os.path.join(self.__base_dir, name)
            if os.path.exists(path):
                continue
            template = utils.read(os.path.join(TEMPLATE_DIRS, name))
            utils.write(path, template.format(
                package_name=package_name,
                dbname=package_name,
                hop_version=hop_version(),
            ))
            written.append(name)
        return written

    def _dump_initial_schema(self):
        # Schema dump is only meaningful in development mode (model_dir exists).
        # In sync-only mode the .hop/model/ directory is never created.
        if not self.devel:
            return
        self.database._generate_schema_sql("0.0.0", Path(self.model_dir))

    def _validate_git_origin_url(self, git_origin_url):
        """
        Validate Git origin URL format.

        Validates that the provided URL follows valid Git remote URL formats.
        Supports HTTPS, SSH (git@), and git:// protocols for common Git hosting
        services (GitHub, GitLab, Bitbucket) and self-hosted Git servers.

        Args:
            git_origin_url: Git remote origin URL to validate

        Raises:
            ValueError: If URL is None, empty, or has invalid format
            UserWarning: If URL contains embedded credentials (discouraged)

        Valid URL formats:
            - HTTPS: https://git.example.com/user/repo.git
            - SSH: git@git.example.com:user/repo.git
            - SSH with port: ssh://git@host:port/path/repo.git
            - Git protocol: git://git.example.com/user/repo.git

        Examples:
            # Valid URLs
            _validate_git_origin_url("https://git.example.com/user/repo.git")
            _validate_git_origin_url("git@git.example.com:user/repo.git")
            _validate_git_origin_url("https://git.company.com/team/project.git")

            # Invalid URLs raise ValueError
            _validate_git_origin_url("not-a-url")  # → ValueError
            _validate_git_origin_url("http://git.example.com/user/repo.git")  # → ValueError (HTTP not allowed)
            _validate_git_origin_url("")  # → ValueError

        Notes:
            - URLs with embedded credentials trigger a warning but are accepted
            - Leading/trailing whitespace is automatically stripped
            - .git extension is optional
        """
        # Type validation
        if git_origin_url is None:
            raise ValueError("Git origin URL cannot be None")

        if not isinstance(git_origin_url, str):
            raise ValueError(
                f"Git origin URL must be a string, got {type(git_origin_url).__name__}"
            )

        # Strip whitespace
        git_origin_url = git_origin_url.strip()

        # Empty check
        if not git_origin_url:
            raise ValueError("Git origin URL cannot be empty")

        # Warn about embedded credentials (security issue)
        if re.search(r'://[^@/]+:[^@/]+@', git_origin_url):
            warnings.warn(
                "Git origin URL contains embedded credentials. "
                "Consider using SSH keys or credential helpers instead.",
                UserWarning
            )

        # Define valid URL patterns
        patterns = [
            # HTTPS: https://github.com/user/repo.git or https://user:pass@github.com/user/repo.git
            r'^https://(?:[^@/]+@)?[a-zA-Z0-9._-]+(?:\.[a-zA-Z]{2,})+(?::[0-9]+)?/.+$',

            # SSH (git@): git@git.example.com:user/repo.git or git@git.example.com:user/repo
            r'^git@[a-zA-Z0-9._-]+(?:\.[a-zA-Z]{2,})+:.+$',

            # SSH with explicit protocol and port: ssh://git@host:port/path/repo.git
            r'^ssh://git@[a-zA-Z0-9._-]+(?:\.[a-zA-Z]{2,})+(?::[0-9]+)?/.+$',

            # Git protocol: git://git.example.com/user/repo.git
            r'^git://[a-zA-Z0-9._-]+(?:\.[a-zA-Z]{2,})+(?::[0-9]+)?/.+$',

            # File protocol: file:///path/to/repo
            r'^file:///[a-zA-Z0-9._/-]+|^/[a-zA-Z0-9._/-]+'
        ]

        # Check if URL matches any valid pattern
        is_valid = any(re.match(pattern, git_origin_url) for pattern in patterns)

        if not is_valid:
            raise ValueError(
                f"Invalid Git origin URL format: '{git_origin_url}'\n"
                "Valid formats:\n"
                "  - HTTPS: https://git.example.com/user/repo.git\n"
                "  - SSH: git@git.example.com:user/repo.git\n"
                "  - Git protocol: git://git.example.com/user/repo.git"
            )

        # Additional validation: ensure URL has a repository path
        # Extract path component based on URL type
        if git_origin_url.startswith('git@'):
            # SSH format: git@host:path
            parts = git_origin_url.split(':', 1)
            if len(parts) < 2 or not parts[1].strip():
                raise ValueError(
                    "Git origin URL must include repository path. "
                    f"Got: '{git_origin_url}'"
                )
        elif git_origin_url.startswith(('https://', 'git://', 'ssh://')):
            # Protocol-based format: check for path after host
            # Split on first / after protocol://host
            protocol_end = git_origin_url.index('://') + 3
            remaining = git_origin_url[protocol_end:]

            # Find first / (path separator)
            if '/' not in remaining:
                raise ValueError(
                    "Git origin URL must include repository path. "
                    f"Got: '{git_origin_url}'"
                )

            path = remaining.split('/', 1)[1]
            if not path.strip():
                raise ValueError(
                    "Git origin URL must include repository path. "
                    f"Got: '{git_origin_url}'"
                )

        # Validation passed
        return True

    def _reset_schemas_statements(self) -> list:
        """The statements that drop all user schemas with CASCADE (including
        half_orm_meta), then recreate an empty public schema.

        They are run by _replace_database_contents, in the same transaction
        as the files restored after them.

        Note: Database-level objects persist and are NOT reset:
        - Extensions (will be recreated by schema.sql with IF NOT EXISTS)
        - Foreign Data Wrappers and servers
        - Event triggers
        - Database settings (ALTER DATABASE SET)

        This is by design: these objects are typically configured once
        and should persist across schema resets.
        """
        schemas_to_drop = {'half_orm_meta', 'half_orm_meta.view'}

        # Enumerate schemas from the PostgreSQL catalog rather than from
        # self.model.desc(), which only lists *relations*: a schema holding
        # no table/view (only functions, types, sequences - or nothing at
        # all) is invisible there, so it would survive the reset and then
        # collide with the CREATE SCHEMA emitted by the file being
        # restored ("schema already exists"), leaving the database in a
        # state that no longer matches the dump.
        cursor = self.model.execute_query(
            "SELECT nspname FROM pg_catalog.pg_namespace "
            "WHERE nspname NOT IN ('pg_catalog', 'information_schema') "
            "AND nspname NOT LIKE 'pg\\_%'"
        )
        for row in cursor:
            schemas_to_drop.add(row['nspname'])

        statements = []
        for schema_name in sorted(schemas_to_drop):
            quoted = schema_name.replace('"', '""')
            statements.append(f'DROP SCHEMA IF EXISTS "{quoted}" CASCADE')

        # Recreate public schema (PostgreSQL standard schema)
        # The public schema is expected to exist by many applications and tools
        if 'public' in schemas_to_drop:
            statements.append('CREATE SCHEMA public')
            statements.append('GRANT ALL ON SCHEMA public TO public')
        return statements

    def _replace_database_contents(self, sql_files) -> None:
        """Replace every user schema with what `sql_files` create, atomically.

        The drops and the files run in one psql transaction (`-1`, with
        ON_ERROR_STOP): when any statement fails, PostgreSQL rolls all of
        it back and the database is left as it was. Dropping through the
        Model and then loading with psql used to be separate steps, so a
        file that failed to load left a database with no schema at all --
        not even half_orm_meta, without which half_orm dev does not start.

        The files are concatenated into one script after the drops: psql -f
        through Docker reads a single file (from stdin).

        Raises:
            RepoError: if the restore fails (the database is unchanged), or
                for any unexpected error around it.
        """
        import tempfile

        names = ' + '.join(Path(f).name for f in sql_files)
        script = None
        try:
            statements = self._reset_schemas_statements()
            script = tempfile.NamedTemporaryFile(
                'w', encoding='utf-8', suffix='.sql', prefix='hop-restore-', delete=False)
            with script:
                script.write(''.join(f'{statement};\n' for statement in statements))
                for sql_file in sql_files:
                    script.write(f'\n-- {Path(sql_file).name}\n')
                    with open(sql_file, encoding='utf-8') as source:
                        shutil.copyfileobj(source, script)
                    script.write('\n')
                # The snapshot carries the half_orm_meta of its time (#68)
                from half_orm_dev.database import HALF_ORM_META_UPDATES
                script.write('\n-- half_orm_meta-updates.sql\n')
                with open(HALF_ORM_META_UPDATES, encoding='utf-8') as source:
                    shutil.copyfileobj(source, script)
                script.write('\n')
            try:
                self.database.execute_pg_command(
                    'psql', '-X', '-1', '-v', 'ON_ERROR_STOP=1',
                    '-d', self.database_name, '-f', script.name
                )
            except Exception as e:
                raise RepoError(
                    f"Failed to restore the database from {names}; it was left "
                    f"unchanged: {_pg_command_error_detail(e)}"
                ) from e
            self.model.reconnect(reload=True)
        except RepoError:
            raise
        except Exception as e:
            raise RepoError(f"Database restoration failed: {e}") from e
        finally:
            if script is not None:
                os.unlink(script.name)

    def restore_database_from_schema(self) -> None:
        """
        Restore database from model/schema.sql and its data snapshot.

        Restores database to clean production state by dropping all user schemas
        and loading the schema structure and its matching data snapshot
        (half_orm_meta bookkeeping + all application data).
        Used for patch development (patch apply).

        Process:
        1. Verify model/schema.sql exists (file or symlink)
        2. Drop all user schemas with CASCADE (no superuser privileges needed)
        3. Load schema structure from model/schema.sql using psql -f
        4. Load data from model/data-X.Y.Z.sql using psql -f (if exists)
        5. Reload halfORM Model metadata cache

        The method uses DROP SCHEMA CASCADE instead of dropdb/createdb, allowing
        operation without CREATEDB privilege or superuser access. This makes it
        compatible with cloud databases (RDS, Azure) and restricted environments.

        File Resolution:
        - Accepts model/schema.sql as regular file or symlink
        - Symlink typically points to versioned schema-X.Y.Z.sql file
        - Follows symlink automatically during psql execution
        - Deduces version from schema.sql symlink target to find the matching
          model/data-X.Y.Z.sql
        - Missing data file is silently skipped (backward compatibility)

        Error Handling:
        - Raises RepoError if model/schema.sql not found
        - Raises RepoError if schema drop fails
        - Raises RepoError if psql schema/data load fails
        - On any failure the database is left unchanged (one transaction,
          see _replace_database_contents)

        Usage Context:
        - Called by clone_repo workflow (from-scratch installation)
        - Called by apply-patch workflow (Step 1: Database Restoration)
        - Ensures clean state with all reference data before applying patches

        Returns:
            None

        Raises:
            RepoError: If schema file not found
            RepoError: If database restoration fails at any step

        Examples:
            # Restore database from model/schema.sql before applying patch
            repo.restore_database_from_schema()
            # Database now contains: schema + data

            # Typical apply-patch workflow
            repo.restore_database_from_schema()  # Step 1: Clean state + all data
            patch_mgr.apply_patch_files("456-user-auth", repo.model)  # Step 2: Apply patch

            # With versioned files
            # If schema.sql → schema-1.2.3.sql exists, loads data-1.2.3.sql

        Notes:
            - Uses DROP SCHEMA CASCADE - no superuser or CREATEDB privilege required
            - Works on cloud databases (AWS RDS, Azure Database, etc.)
            - Uses Model.reconnect(reload=True) to refresh metadata cache
            - Supports both schema.sql file and schema.sql -> schema-X.Y.Z.sql symlink
            - Data file is optional (backward compatibility)
            - All PostgreSQL commands use repository connection configuration
        """
        # 1. Verify model/schema.sql exists
        schema_path = Path(self.model_dir) / "schema.sql"

        if not schema_path.exists():
            raise RepoError(
                f"Schema file not found: {schema_path}. "
                "Cannot restore database without model/schema.sql."
            )

        # A regular schema.sql (no version to deduce) has no data file.
        data_path, _ = self._deduce_data_path(schema_path)
        self._restore_snapshot(schema_path, data_path)

    def _restore_snapshot(self, schema_path: Path, data_path: Optional[Path]) -> None:
        """Restore a schema snapshot and, when it exists, its data file.

        A missing data file is not an error (backward compatibility: older
        releases published the schema only).
        """
        files = [schema_path]
        if data_path is not None and data_path.exists():
            files.append(data_path)
        self._replace_database_contents(files)

    def restore_database_from_version_schema(self, version: str) -> None:
        """
        Restore database from the published schema/data snapshot of an
        exact past version (model/schema-X.Y.Z.sql), regardless of what
        model/schema.sql currently points to.

        Unlike restore_database_from_schema(), which always targets the
        version model/schema.sql is symlinked to (i.e. the current
        production version), this loads model/schema-{version}.sql
        directly - used by the `restore` CLI command to restore to an
        exact published version instead of silently landing on prod.

        Args:
            version: Exact version string (e.g., "0.3.5") matching an
                existing model/schema-{version}.sql file.

        Raises:
            RepoError: If model/schema-{version}.sql doesn't exist, or if
                restoration fails at any step.
        """
        schema_path = Path(self.model_dir) / f"schema-{version}.sql"

        if not schema_path.exists():
            raise RepoError(
                f"Schema file not found: {schema_path}. "
                f"No published schema snapshot for version {version}."
            )

        self._restore_snapshot(schema_path, Path(self.model_dir) / f"data-{version}.sql")

    def restore_database_from_dump(self, dump_file: Path) -> None:
        """
        Restore database from a pg_dump SQL file.

        Alternative to restore_database_from_schema() for working with
        production data snapshots. Useful for testing patches against
        realistic data.

        Process:
        1. Verify dump file exists
        2. Drop all user schemas with CASCADE
        3. Load dump using psql -f
        4. Reload halfORM Model metadata cache

        Note: Bootstrap scripts are NOT executed since the dump
        already contains the data.

        Args:
            dump_file: Path to SQL dump file (plain text format from pg_dump)

        Raises:
            RepoError: If dump file not found or restoration fails

        Examples:
            # Use production dump for patch development
            repo.restore_database_from_dump(Path("/path/to/prod_dump.sql"))
            patch_mgr.apply_patch_files("456-feature", repo.model)
        """
        dump_path = Path(dump_file)

        if not dump_path.exists():
            raise RepoError(
                f"Dump file not found: {dump_path}. "
                "Please provide a valid pg_dump SQL file."
            )

        # Bootstrap scripts are NOT executed - the dump contains the data
        self._replace_database_contents([dump_path])

    def _deduce_data_path(self, schema_path: Path) -> Tuple[Optional[Path], Optional[str]]:
        """
        Deduce data file path from schema.sql symlink target.

        If schema.sql is a symlink pointing to schema-X.Y.Z.sql,
        returns (Path to data-X.Y.Z.sql, version) in the same directory.
        Always returns a 2-tuple so callers can unconditionally unpack the
        result, even when no version could be deduced.

        Args:
            schema_path: Path to model/schema.sql (may be file or symlink)

        Returns:
            (data_path, version) if version can be deduced, (None, None) otherwise

        Examples:
            # schema.sql → schema-1.2.3.sql
            data_path, version = _deduce_data_path(Path("model/schema.sql"))
            # Returns: (Path("model/data-1.2.3.sql"), "1.2.3")

            # schema.sql is regular file (not symlink)
            data_path, version = _deduce_data_path(Path("model/schema.sql"))
            # Returns: (None, None)
        """
        # Check if schema.sql is a symlink
        if not schema_path.is_symlink():
            return None, None

        # Read symlink target (e.g., "schema-1.2.3.sql")
        try:
            target = Path(os.readlink(schema_path))
        except OSError:
            return None, None

        # Extract version from target filename
        match = re.match(r'schema-(\d+\.\d+\.\d+(?:\.post\d+)?)\.sql$', target.name)
        if not match:
            return None, None

        version = match.group(1)

        # Construct data file path
        data_path = schema_path.parent / f"data-{version}.sql"

        return data_path, version

    @classmethod
    def clone_repo(cls,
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
        from half_orm_dev.repo import Config  # Import here to avoid circular imports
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
        repo = cls()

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
