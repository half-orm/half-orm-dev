"""
The production side: upgrade, rollback, and the staging server.

On a production server nothing is written on the origin: the releases are
fetched, the database is backed up, each release is applied with its
patches, and ho-prod-X.Y.Z is checked out with its virtual environment.
"""

import re
import shutil

from pathlib import Path
from typing import List, Optional

import click

from packaging.version import Version, InvalidVersion
from half_orm_dev.errors import ReleaseManagerError
from half_orm_dev.venv_setup import (
    sync_project_venv, VenvSetupError, DEPENDENCY_FILES, fingerprint_of,
    recorded_fingerprint, has_project_venv, requirements_of,
    backup_venv, restore_venv, install_requirements,
)


class Production:
    """Upgrade and rollback of a production database."""

    def __init__(self, repo, releases):
        """
        Args:
            repo: the Repo.
            releases: reads the patches of a release (read_release_patches).
        """
        self._repo = repo
        self._releases = releases
        self._releases_dir = Path(repo.releases_dir)

    def update_production(self) -> dict:
        """
        Fetch tags and list available releases for production upgrade (read-only).

        Workflow:
            1. Fetch all refs from origin (git fetch --prune)
            2. Read current production version from database (hop_last_release)
            3. List available release tags (v1.3.6, v1.3.6-rc1, v1.4.0)
            4. Calculate sequential upgrade path
            5. Return structured results for CLI display

        Returns:
            dict: Update information with structure:
                {
                    'current_version': str,  # e.g., "1.3.5"
                    'available_releases': List[dict],  # List of available tags
                    'upgrade_path': List[str],  # Sequential path
                    'has_updates': bool  # True if updates available
                }

                Each item in 'available_releases':
                {
                    'tag': str,  # e.g., "v1.3.6"
                    'version': str,  # e.g., "1.3.6"
                    'type': str,  # 'production', 'rc', or 'hotfix'
                    'patches': List[str]  # Patch IDs in release
                }

        Raises:
            ReleaseManagerError: If cannot fetch tags or read database version

        Examples:
            # List available production releases
            result = mgr.update_production()
            print(f"Current: {result['current_version']}")
            for rel in result['available_releases']:
                print(f"  → {rel['version']} ({len(rel['patches'])} patches)")

            # Include RC releases
            result = mgr.update_production()
            # → Shows v1.3.6-rc1, v1.3.6, v1.4.0
        """
        allow_rc = self._repo.allow_rc

        # 1. Sync with remote then read available release tags
        try:
            self._repo.hgit.fetch_from_origin()
            # Setup production branches (create local tracking for new ho-prod-X.Y.Z branches)
            self._repo.hgit.setup_production_branches()
            # The release files and schemas: .hop/ brought to origin/ho-state (#92).
            if self._repo.state_is_shared:
                self._repo.hop_state.refresh()
        except Exception as e:
            raise ReleaseManagerError(f"Failed to fetch from origin: {e}")
        if self._repo.state_is_shared:
            # An origin the project has left has no new release (#101).
            self._repo.origin_sync.check_not_moved()
        available_tags = self._get_available_release_tags(allow_rc=allow_rc)

        # 2. Read current production version from database
        try:
            current_version = self._repo.database.last_release_s
        except Exception as e:
            raise ReleaseManagerError(
                f"Cannot read current production version from database: {e}"
            )


        # 3. Build list of available releases with details
        available_releases = []

        for tag in available_tags:
            # Extract version from tag (remove 'v' prefix)
            version = tag[1:]

            # Determine release type
            if '-rc' in version:
                release_type = 'rc'
            elif '.post' in version:
                release_type = 'hotfix'
            else:
                release_type = 'production'

            # Extract base version for file lookup (remove suffix)
            base_version = version.split('-')[0]

            # Read patches from release file.
            # The file may not exist in the current checkout (production server
            # is at an older tag), so fall back to reading from the git tag.
            release_file = self._releases_dir / f"{version}.txt"
            patches = []

            if release_file.exists():
                content = release_file.read_text().strip()
            else:
                content = self._repo.hgit.read_file_at_ref(
                    tag, f'.hop/releases/{version}.txt'
                )

            if content.strip():
                # X.Y.Z-rcN.txt lines are patch_id:merge_commit
                patches = [line.strip().split(':')[0] for line in content.split('\n') if line.strip()]

            # Only include releases newer than current version
            if Version(version) > Version(current_version):
                available_releases.append({
                    'tag': tag,
                    'version': version,
                    'type': release_type,
                    'patches': patches
                })

        # 4. Calculate upgrade path (implemented in Artefact 3B)
        upgrade_path = []
        if available_releases:
            # Production servers go to the last production version (a
            # hotfix included); a staging server to the last release,
            # candidates included (#69).
            production_versions = [
                rel['version'] for rel in available_releases
                if allow_rc or rel['type'] != 'rc'
            ]

            if production_versions:
                # Use last production version as target
                target_version = production_versions[-1]
                upgrade_path = self._calculate_upgrade_path(
                    current_version, target_version, available_tags=available_tags
                )

        # 5. Return results
        return {
            'current_version': current_version,
            'available_releases': available_releases,
            'upgrade_path': upgrade_path,
            'has_updates': len(available_releases) > 0
        }

    def _get_available_release_tags(self, allow_rc: bool = False) -> List[str]:
        """
        Get available release tags from local Git repository.

        Filters local tags for release tags (v*.*.*).
        Excludes RC tags unless allow_rc=True.
        Caller is responsible for fetching from origin before calling this.

        Args:
            allow_rc: If True, include RC tags (v1.3.6-rc1)

        Returns:
            List[str]: Sorted list of tag names (e.g., ["v1.3.6", "v1.4.0"])

        Raises:
            ReleaseManagerError: If fetch fails

        Examples:
            # Production only
            tags = mgr._get_available_release_tags()
            # → ["v1.3.6", "v1.4.0"]

            # Include RC
            tags = mgr._get_available_release_tags(allow_rc=True)
            # → ["v1.3.6-rc1", "v1.3.6", "v1.4.0"]
        """
        # Get all tags from repository
        try:
            all_tags = self._repo.hgit._HGit__git_repo.tags
        except Exception as e:
            raise ReleaseManagerError(f"Failed to read tags from repository: {e}")

        # Filter for release tags: v1.3.5, v1.3.5-rc1, v1.3.5.post1
        release_pattern = re.compile(r'^v\d+\.\d+\.\d+(-rc\d+|\.post\d+)?$')
        release_tags = []

        for tag in all_tags:
            tag_name = tag.name
            if release_pattern.match(tag_name):
                if '-rc' in tag_name and not allow_rc:
                    continue
                release_tags.append(tag_name)

        # Sort using packaging.version (PEP 440 ordering)
        release_tags.sort(key=lambda t: Version(t[1:]))

        return release_tags

    def _calculate_upgrade_path(
        self,
        current: str,
        target: str,
        available_tags: Optional[List[str]] = None,
    ) -> List[str]:
        """
        Calculate sequential upgrade path between two versions.

        Determines all intermediate versions needed to upgrade from
        current to target version. Versions must be applied sequentially.

        Args:
            current: Current production version (e.g., "1.3.5")
            target: Target version (e.g., "1.4.0")

        Returns:
            List[str]: Ordered list of versions to apply

        Examples:
            # Direct upgrade
            path = mgr._calculate_upgrade_path("1.3.5", "1.3.6")
            # → ["1.3.6"]

            # Multi-step upgrade
            path = mgr._calculate_upgrade_path("1.3.5", "1.4.0")
            # → ["1.3.6", "1.4.0"]

            # No upgrades needed
            path = mgr._calculate_upgrade_path("1.4.0", "1.4.0")
            # → []
        """
        current_version = Version(current)
        target_version = Version(target)

        if current == target:
            return []

        if available_tags is None:
            available_tags = self._get_available_release_tags(allow_rc=False)

        available_versions = []
        for tag in available_tags:
            version_str = tag[1:] if tag.startswith('v') else tag
            try:
                available_versions.append((version_str, Version(version_str)))
            except InvalidVersion:
                continue

        available_versions.sort(key=lambda x: x[1])

        path = []
        for version_str, version in available_versions:
            if current_version < version <= target_version:
                path.append(version_str)

        return path

    def upgrade_production(
        self,
        to_version: Optional[str] = None,
        dry_run: bool = False,
        force_backup: bool = False,
        skip_backup: bool = False,
        update_info: Optional[dict] = None,
    ) -> dict:
        """
        Upgrade production database to target version.

        Applies releases sequentially to production database. This is the
        production-safe upgrade workflow that NEVER destroys the database,
        working incrementally on existing data.

        CRITICAL: This method works on EXISTING production database.
        It does NOT use restore_database_from_schema() which would destroy data.

        Workflow:
            1. Fetch available releases via update_production()
            2. Validate production environment (ho-prod branch, clean repo)
            3. Calculate upgrade path (all or to specific version)
            4. CREATE BACKUP (last action before any destructive operation)
            5. Apply each release sequentially on existing database
            6. Update database version after each release

        Args:
            to_version: Stop at specific version (e.g., "1.3.6")
                    If None, apply all available releases
            dry_run: Simulate without modifying database or creating backup
            force_backup: Overwrite existing backup file without confirmation
            skip_backup: Skip backup creation (DANGEROUS - for testing only)

        Returns:
            dict: Upgrade result with detailed information

            Structure:
                'status': 'success' or 'dry_run'
                'dry_run': bool
                'backup_created': Path or None (if dry_run or skip_backup)
                'current_version': str (version before upgrade)
                'target_version': str or None (explicit target or None for "all")
                'releases_applied': List[str] (versions applied)
                'patches_applied': Dict[str, List[str]] (patches per release)
                'final_version': str (version after upgrade)

        Raises:
            ReleaseManagerError: For validation failures or application errors

        Examples:
            # Upgrade to latest (all available releases)
            result = mgr.upgrade_production()
            # Current: 1.3.5
            # Applies: 1.3.6 → 1.3.7 → 1.4.0
            # Result: {
            #   'status': 'success',
            #   'backup_created': Path('backups/1.3.5.sql'),
            #   'current_version': '1.3.5',
            #   'target_version': None,
            #   'releases_applied': ['1.3.6', '1.3.7', '1.4.0'],
            #   'patches_applied': {
            #       '1.3.6': ['456-auth', '789-security'],
            #       '1.3.7': ['999-bugfix'],
            #       '1.4.0': ['111-feature']
            #   },
            #   'final_version': '1.4.0'
            # }

            # Upgrade to specific version
            result = mgr.upgrade_production(to_version="1.3.7")
            # Current: 1.3.5
            # Applies: 1.3.6 → 1.3.7 (stops here)
            # Result: {
            #   'status': 'success',
            #   'target_version': '1.3.7',
            #   'releases_applied': ['1.3.6', '1.3.7'],
            #   'final_version': '1.3.7'
            # }

            # Dry run (no changes)
            result = mgr.upgrade_production(dry_run=True)
            # Result: {
            #   'status': 'dry_run',
            #   'dry_run': True,
            #   'backup_would_be_created': 'backups/1.3.5.sql',
            #   'releases_would_apply': ['1.3.6', '1.3.7'],
            #   'patches_would_apply': {...}
            # }

            # Already up to date
            result = mgr.upgrade_production()
            # Result: {
            #   'status': 'success',
            #   'current_version': '1.4.0',
            #   'releases_applied': [],
            #   'message': 'Production already at latest version'
            # }
        """
        assert self._repo.production
        # Get current version
        current_version = self._repo.database.last_release_s

        # === 1. Get available releases (before any destructive operation) ===
        if update_info is None:
            update_info = self.update_production()

        # Check if already up to date — exit before creating any snapshot/backup
        if not update_info['has_updates']:
            return {
                'status': 'success',
                'dry_run': False,
                'backup_created': None,
                'snapshot_used': None,
                'current_version': current_version,
                'target_version': to_version,
                'releases_applied': [],
                'patches_applied': {},
                'final_version': current_version,
                'message': 'Production already at latest version'
            }

        # === 2. Validate environment ===
        self._validate_production_upgrade()

        # === 3. Calculate upgrade path ===
        if to_version:
            # Upgrade to specific version
            full_path = update_info['upgrade_path']

            # Validate target version exists
            if to_version not in full_path:
                raise ReleaseManagerError(
                    f"Target version {to_version} not in upgrade path. "
                    f"Available versions: {', '.join(full_path)}"
                )

            # Truncate path to target
            upgrade_path = []
            for version in full_path:
                upgrade_path.append(version)
                if version == to_version:
                    break
        else:
            # Upgrade to latest (all releases)
            upgrade_path = update_info['upgrade_path']

        # Before anything is written -- snapshot, backup, or the dry run's
        # report: a release is applied by the half_orm_dev it was made with.
        self._check_tool_version_for_releases(upgrade_path)

        # === DRY RUN - Stop here and return simulation ===
        if dry_run:
            # Build patches_would_apply dict
            patches_would_apply = {}
            for version in upgrade_path:
                patches = self._releases.read_release_patches(f"{version}.txt")
                patches_would_apply[version] = patches

            return {
                'status': 'dry_run',
                'dry_run': True,
                'backup_would_be_created': f'backups/{current_version}.sql',
                'current_version': current_version,
                'target_version': to_version,
                'releases_would_apply': upgrade_path,
                'patches_would_apply': patches_would_apply,
                'final_version': upgrade_path[-1] if upgrade_path else current_version
            }

        # === 3b. Project dependencies, before anything else is touched ===
        venv_backup = self._prepare_project_venv(current_version, upgrade_path)

        # === 4. SNAPSHOT OR BACKUP (last step before any destructive operation) ===
        # Preferred: instant snapshot via CREATE DATABASE ... TEMPLATE (requires CREATEDB).
        # Fallback: full pg_dump.
        # Connections are terminated before the snapshot — this is intentional:
        # we want no application traffic during the schema migration anyway.
        snapshot_name, backup_path = (None, None) if skip_backup else \
            self._save_database(current_version, force_backup)

        # === 5. Apply releases ===
        # The database may predate the updates of half_orm_meta, e.g. the
        # hotfixes recorded with pre_release = 'post' (#68).
        self._repo.database.update_half_orm_meta()
        git_repo = self._repo.hgit._HGit__git_repo
        patches_applied = {}
        try:
            for version in upgrade_path:
                # Checkout immutable ho-prod-X.Y.Z branch (created at promote time).
                # Fetch explicitly: production servers cloned with --single-branch only
                # track ho-prod, so fetch_from_origin() won't fetch ho-prod-X.Y.Z.
                prod_branch = f"ho-prod-{version}"
                try:
                    git_repo.git.fetch(
                        'origin',
                        f'{prod_branch}:refs/remotes/origin/{prod_branch}'
                    )
                except Exception:
                    pass  # already present locally or will fail at checkout below
                local_heads = {h.name: h for h in git_repo.heads}
                if prod_branch in local_heads:
                    local_heads[prod_branch].checkout()
                elif '-rc' in version:
                    # A candidate (staging server, #69) has no ho-prod-*
                    # branch on the origin: a local one, at its tag, which
                    # `rollback` checks out as for any release.
                    git_repo.git.checkout('-b', prod_branch, f'v{version}')
                else:
                    git_repo.git.checkout('-b', prod_branch, f'origin/{prod_branch}')

                applied_patches = self._apply_release_to_production(version)
                patches_applied[version] = applied_patches
        except Exception as e:
            db_name = self._repo.database.name
            if snapshot_name:
                restore_hint = (
                    f"Restore snapshot: dropdb {db_name} && "
                    f"createdb -T {snapshot_name} {db_name}"
                )
            else:
                restore_hint = f"Restore dump: psql -d {db_name} -f {backup_path}"
            steps = [
                restore_hint,
                f"git checkout ho-prod-{current_version}",
            ]
            if venv_backup:
                relative = venv_backup.relative_to(self._repo.base_dir)
                steps.append(f"Restore .venv: rm -rf .venv && mv {relative} .venv")
            steps += [
                "Verify: SELECT * FROM half_orm_meta.hop_release ORDER BY id DESC LIMIT 1;",
                "Fix the failing patch and retry upgrade",
            ]
            raise ReleaseManagerError(
                f"Failed to apply release {version}: {e}\n\n"
                f"ROLLBACK INSTRUCTIONS:\n"
                + "\n".join(f"{i}. {step}" for i, step in enumerate(steps, 1))
            ) from e

        # Prune local ho-prod-* branches whose remote counterpart was deleted at promote time
        self._repo.hgit.prune_local_branches(pattern="ho-prod-*", exclude_current=True)
        self._prune_venv_backups()

        # Keep snapshot for rollback — suggest archival dump for long-term storage
        if snapshot_name:
            click.echo(
                f"\n💡 Snapshot {snapshot_name} kept for rollback.\n"
                f"   For long-term archival: pg_dump {self._repo.database.name} "
                f"> backup-{current_version}.sql"
            )

        # === 6. Build success result ===
        final_version = upgrade_path[-1] if upgrade_path else current_version

        return {
            'status': 'success',
            'dry_run': False,
            'backup_created': backup_path,
            'snapshot_used': snapshot_name,
            'current_version': current_version,
            'target_version': to_version,
            'releases_applied': upgrade_path,
            'patches_applied': patches_applied,
            'final_version': final_version
        }


    def _create_production_backup(
        self,
        current_version: str,
        force: bool = False
    ) -> Path:
        """
        Create production database backup before upgrade.

        Creates backups/{version}.sql using pg_dump with full database dump
        (schema + data + metadata). This is the rollback point if upgrade fails.

        Args:
            current_version: Current database version (e.g., "1.3.5")
            force: Overwrite existing backup without confirmation

        Returns:
            Path: Backup file path (e.g., Path("backups/1.3.5.sql"))

        Raises:
            ReleaseManagerError: If backup creation fails or user declines overwrite

        Examples:
            # Create new backup
            path = mgr._create_production_backup("1.3.5")
            # → Creates backups/1.3.5.sql
            # → Returns Path('backups/1.3.5.sql')

            # Backup exists, user confirms overwrite
            path = mgr._create_production_backup("1.3.5", force=False)
            # → Prompt: "Backup exists. Overwrite? [y/N]"
            # → User enters 'y'
            # → Overwrites backups/1.3.5.sql

            # Backup exists, force=True
            path = mgr._create_production_backup("1.3.5", force=True)
            # → Overwrites without prompt

            # Backup exists, user declines
            path = mgr._create_production_backup("1.3.5", force=False)
            # → User enters 'n'
            # → Raises: "Backup exists and user declined overwrite"
        """
        # Create backups directory if doesn't exist
        backups_dir = Path(self._repo.base_dir) / ".hop" / "backups"
        backups_dir.mkdir(exist_ok=True)

        # Build backup filename
        backup_file = backups_dir / f"{current_version}.sql"

        # Check if backup already exists
        if backup_file.exists() and not force:
            # Prompt user for confirmation
            response = input(
                f"Backup {backup_file} already exists. "
                f"Overwrite? [y/N]: "
            ).strip().lower()

            if response != 'y':
                raise ReleaseManagerError(
                    f"Backup {backup_file} already exists. "
                    f"Use --force to overwrite or remove the file manually."
                )

        # Create backup using pg_dump with explicit connection parameters
        try:
            params = self._repo.database._get_connection_params()
            cmd_args = ['pg_dump']
            if params.get('host'):
                cmd_args += ['-h', params['host']]
                if params.get('port'):
                    cmd_args += ['-p', str(params['port'])]
            if params.get('user'):
                cmd_args += ['-U', params['user']]
            cmd_args += [self._repo.database.name, '-f', str(backup_file)]
            self._repo.database.execute_pg_command(*cmd_args)
        except Exception as e:
            raise ReleaseManagerError(
                f"Failed to create backup {backup_file}: {e}"
            ) from e

        return backup_file


    def _read_release_file(self, version: str, path: str) -> Optional[str]:
        """A file of release `version`, read from its ho-prod-X.Y.Z branch
        without checking it out (fetched by _release_hop_version).

        Raises:
            KeyError: The branch cannot be read
        Returns:
            The file's text, or None when the release has no such file.
        """
        git_repo = self._repo.hgit._HGit__git_repo
        branch = f"ho-prod-{version}"
        # A release candidate has no ho-prod-* branch: its tag (#69)
        for ref in (f'origin/{branch}', branch, f'v{version}'):
            try:
                git_repo.git.rev_parse('--verify', '--quiet', f'{ref}^{{commit}}')
            except Exception:
                continue
            try:
                return git_repo.git.show(f'{ref}:{path}')
            except Exception:
                return None
        raise KeyError(branch)

    def _prune_venv_backups(self) -> None:
        """Remove the copies of .venv whose release can no longer be rolled
        back to: .hop/backups/venv-X.Y.Z goes with branch ho-prod-X.Y.Z."""
        backups_dir = Path(self._repo.base_dir) / '.hop' / 'backups'
        if not backups_dir.is_dir():
            return
        branches = {head.name for head in self._repo.hgit._HGit__git_repo.heads}
        for backup in backups_dir.glob('venv-*'):
            version = backup.name[len('venv-'):]
            if backup.is_dir() and f'ho-prod-{version}' not in branches:
                shutil.rmtree(backup)

    def _prepare_project_venv(
        self, current_version: str, upgrade_path: List[str]
    ) -> Optional[Path]:
        """
        Install the target release's dependencies into .venv before the
        database is touched, after copying .venv aside.

        Nothing is done without .venv, or when no release of the path
        changes the dependencies. Otherwise .venv is copied to
        .hop/backups/venv-<current version> -- releases applied before a
        failing patch may still change it (each one is synced as it is
        checked out), and the rollback instructions put the copy back --,
        then the target's requirements are installed. If that fails, .venv
        is restored at once and the upgrade stops: nothing has changed.
        The copy is removed with branch ho-prod-<current version>
        (_prune_venv_backups).

        Returns:
            The copy of .venv, or None when none was needed.

        Raises:
            ReleaseManagerError: The dependencies cannot be installed
        """
        base_dir = Path(self._repo.base_dir)
        if not upgrade_path or not has_project_venv(base_dir):
            return None

        def contents(version):
            return {name: self._read_release_file(version, name)
                    for name in DEPENDENCY_FILES}

        try:
            releases = {version: contents(version) for version in upgrade_path}
        except KeyError as e:
            raise ReleaseManagerError(f"Cannot read branch {e.args[0]}") from e

        installed = recorded_fingerprint(base_dir)
        if all(fingerprint_of(c) == installed for c in releases.values()):
            return None

        target = upgrade_path[-1]
        backup = backup_venv(
            base_dir, base_dir / '.hop' / 'backups' / f'venv-{current_version}')
        try:
            install_requirements(base_dir, requirements_of(
                releases[target], lambda path: self._read_release_file(target, path)))
        except VenvSetupError as e:
            restore_venv(base_dir, backup)
            raise ReleaseManagerError(
                f"The dependencies of release {target} cannot be installed; "
                f".venv was restored, nothing was changed: {e}"
            ) from e
        click.echo(f"  ✓ Dependencies of release {target} installed "
                   f"(.venv saved in {backup.relative_to(base_dir)})")
        return backup

    def _release_hop_version(self, version: str) -> Optional[str]:
        """The half_orm_dev version release `version` was made with.

        Read from the .hop/config of its ho-prod-X.Y.Z branch, without
        checking it out. The branch is fetched first: a production server
        cloned with --single-branch only tracks ho-prod.

        Returns:
            The hop_version, or None when the branch or its configuration
            cannot be read.
        """
        from configparser import ConfigParser, Error as ConfigParserError
        git_repo = self._repo.hgit._HGit__git_repo
        branch = f"ho-prod-{version}"
        try:
            git_repo.git.fetch('origin', f'{branch}:refs/remotes/origin/{branch}')
        except Exception:
            pass  # offline, or only known locally: read what is there
        # Since 2.1 (#92), the configuration is in ho-state: the one of the
        # commit that recorded the release (its releases/X.Y.Z.txt).
        # Before, in .hop/config of ho-prod-X.Y.Z; a release candidate has
        # no ho-prod-* branch: its tag (#69).
        sources = []
        if self._repo.state_is_shared:
            try:
                added = git_repo.git.log(
                    '--diff-filter=A', '--format=%H', '-1', 'origin/ho-state',
                    '--', f'releases/{version}.txt').strip()
            except Exception:
                added = ''
            if added:
                sources.append(f'{added}:config')
        sources += [f'{ref}:.hop/config' for ref in (f'origin/{branch}', branch, f'v{version}')]
        for source in sources:
            try:
                text = git_repo.git.show(source)
            except Exception:
                continue
            parser = ConfigParser()
            try:
                parser.read_string(text)
                return parser['halfORM'].get('hop_version', '').strip() or None
            except (ConfigParserError, KeyError):
                return None
        return None

    def _check_tool_version_for_releases(self, upgrade_path: List[str]) -> None:
        """Refuse to apply a release made with another half_orm_dev.

        A release is prepared, migrated and tested on a development machine
        with one version of half_orm_dev, recorded in its .hop/config. On a
        production server it is applied by that version and no other: an
        older one does not know what the release's repository looks like, a
        newer one has not been tested with it -- and with half_orm_dev comes
        the half-orm it depends on.

        The installed version used to be compared only with the release
        already in production, at startup; the releases about to be applied
        were never checked.

        Raises:
            ReleaseManagerError: if a release of the path was made with
                another version, saying how far the installed one can go and
                what to install for the rest. Nothing has been applied.
        """
        from half_orm_dev.utils import hop_version
        installed = hop_version()

        def same(a, b):
            try:
                return Version(a) == Version(b)
            except InvalidVersion:
                return a == b

        required = {version: self._release_hop_version(version) for version in upgrade_path}
        applicable = []
        for version in upgrade_path:
            if required[version] is None or not same(required[version], installed):
                break
            applicable.append(version)
        if len(applicable) == len(upgrade_path):
            return

        blocking = upgrade_path[len(applicable)]
        needed = required[blocking]
        lines = [
            "This upgrade needs another version of half_orm_dev.",
            f"  Installed: {installed}",
        ]
        if needed is None:
            lines.append(
                f"  Release {blocking}: no half_orm_dev version could be read for it "
                f"(ho-state, or ho-prod-{blocking}:.hop/config)")
            lines.append("  Check that the branch exists on origin and is reachable.")
        else:
            lines.append(f"  Release {blocking} was made with half_orm_dev {needed}")
            if applicable:
                lines += [
                    "",
                    f"The installed version can apply up to {applicable[-1]}. Run, in order:",
                    f"  half_orm dev upgrade --to-release {applicable[-1]}",
                    f"  pip install half-orm-dev=={needed}",
                    "  half_orm dev upgrade",
                ]
            else:
                lines += [
                    "",
                    "Install it, then run the upgrade again:",
                    f"  pip install half-orm-dev=={needed}",
                    "  half_orm dev upgrade",
                ]
        lines += ["", "Nothing was applied."]
        raise ReleaseManagerError('\n'.join(lines))

    def _validate_production_upgrade(self) -> None:
        """
        Validate production environment before upgrade.

        Checks:
        1. Current branch is ho-prod (production branch)
        2. Repository is clean (no uncommitted changes)

        Raises:
            ReleaseManagerError: If validation fails

        Examples:
            # Valid state
            # Branch: ho-prod
            # Status: clean
            mgr._validate_production_upgrade()
            # → Returns without error

            # Wrong branch
            # Branch: ho-patch/456-test
            mgr._validate_production_upgrade()
            # → Raises: "Must be on ho-prod branch"

            # Uncommitted changes
            # Branch: ho-prod
            # Status: modified files
            mgr._validate_production_upgrade()
            # → Raises: "Repository has uncommitted changes"
        """
        # Check branch: must be on a production branch (ho-prod, ho-prod-X.Y.Z, or ho-current)
        current_branch = self._repo.hgit.branch
        valid = (
            current_branch == "ho-prod"
            or current_branch == "ho-current"
            or current_branch.startswith("ho-prod-")
        )
        if not valid:
            raise ReleaseManagerError(
                f"Must be on a production branch (ho-prod, ho-prod-X.Y.Z, or ho-current) "
                f"for production upgrade.\n"
                f"Current branch: {current_branch}"
            )

        # Check repo is clean
        if not self._repo.hgit.repos_is_clean():
            raise ReleaseManagerError(
                "Repository has uncommitted changes. "
                "Commit or stash changes before upgrading production."
            )


    def _save_database(self, current_version: str, force_backup: bool = False) -> tuple:
        """Save the database before it is changed: an instant snapshot
        (CREATE DATABASE ... TEMPLATE) with CREATEDB, which `rollback`
        uses, otherwise a pg_dump in .hop/backups.

        Returns:
            (snapshot_name, backup_path), one of them None.
        """
        snapshot_name = None
        backup_path = None
        db = self._repo.database
        version_slug = current_version.replace('.', '_').replace('-', '_')
        snap_name = f"{db.name}_hop_snap_{version_slug}"

        if db.has_createdb_privilege():
            existing = db.list_snapshots()
            if snap_name in existing and not force_backup:
                raise ReleaseManagerError(
                    f"Snapshot '{snap_name}' already exists — a previous upgrade "
                    f"attempt may have failed mid-way.\n\n"
                    f"OPTIONS:\n"
                    f"  • Retry and overwrite the snapshot:\n"
                    f"      half_orm dev upgrade --force\n"
                    f"  • Roll back to the snapshot first, then retry:\n"
                    f"      dropdb {db.name} && createdb -T {snap_name} {db.name}\n"
                    f"      half_orm dev upgrade --force\n"
                    f"  • Drop the snapshot and retry (no rollback possible):\n"
                    f"      dropdb {snap_name}\n"
                    f"      half_orm dev upgrade"
                )
            if force_backup:
                db.drop_snapshot(snap_name)
            db.terminate_active_connections()
            db.create_snapshot(snap_name)
            snapshot_name = snap_name
            # Our psycopg connection was terminated above — reconnect.
            db._Database__model.reconnect(reload=True)
        else:
            backup_path = self._create_production_backup(
                current_version,
                force=force_backup
            )
        return snapshot_name, backup_path

    def replace_staging_database(
        self, dump_path, force_backup: bool = False, skip_backup: bool = False
    ) -> dict:
        """`upgrade --from-dump` on a staging server (#69): save the staging
        database, then replace it with a dump of production, at the version
        of production, ready to be upgraded.

        The staging server never connects to production: the dump is made
        there (pg_dump, plain SQL) and copied.

        Returns:
            dict with snapshot_used, backup_created, previous_version and
            version (the version of the dump).

        Raises:
            ReleaseManagerError: On a production server (it never replaces
                its database), or if the dump cannot be loaded (the
                database is then unchanged).
        """
        if not self._repo.staging:
            raise ReleaseManagerError(
                "--from-dump is for staging servers only (clone --staging): "
                "a production server never replaces its database."
            )
        dump_path = Path(dump_path)
        if not dump_path.is_file():
            raise ReleaseManagerError(f"Dump not found: {dump_path}")
        self._validate_production_upgrade()
        previous_version = self._repo.database.last_release_s
        snapshot_name, backup_path = (None, None) if skip_backup else \
            self._save_database(previous_version, force_backup)
        try:
            self._repo._replace_database_contents([dump_path])
        except Exception as e:
            raise ReleaseManagerError(f"Cannot load {dump_path}: {e}") from e
        return {
            'snapshot_used': snapshot_name,
            'backup_created': backup_path,
            'previous_version': previous_version,
            'version': self._repo.database.last_release_s,
        }

    def _apply_release_to_production(self, version: str) -> List[str]:
        """
        Apply single release to existing production database.

        Reads patches from releases/{version}.txt and applies them sequentially
        to the existing database using PatchManager.apply_patch_files().
        Updates database version after successful application.

        CRITICAL: Works on EXISTING database. Does NOT restore/recreate.

        Args:
            version: Release version (e.g., "1.3.6")

        Returns:
            List[str]: Patch IDs applied (e.g., ["456-auth", "789-security"])

        Raises:
            ReleaseManagerError: If patch application fails

        Examples:
            # Apply release with multiple patches
            # releases/1.3.6.txt contains: 456-auth, 789-security
            patches = mgr._apply_release_to_production("1.3.6")
            # → Applies 456-auth to existing DB
            # → Applies 789-security to existing DB
            # → Updates DB version to 1.3.6
            # → Returns ["456-auth", "789-security"]

            # Apply release with no patches (empty release)
            # releases/1.3.6.txt is empty
            patches = mgr._apply_release_to_production("1.3.6")
            # → Updates DB version to 1.3.6
            # → Returns []

            # Patch application fails
            # 789-security has SQL error
            patches = mgr._apply_release_to_production("1.3.6")
            # → Applies 456-auth successfully
            # → 789-security fails
            # → Raises exception with error details
        """
        # Read patches from release file
        release_file = f"{version}.txt"
        patches = self._releases.read_release_patches(release_file)
        # On a staging server at a candidate of the same release, the
        # database has the patches of that candidate already: each
        # candidate, and the release, extends the previous one (#69).
        current = self._repo.database.last_release_s
        try:
            same_release = Version(current).base_version == Version(version).base_version
            at_candidate = Version(current).pre is not None
        except InvalidVersion:
            same_release = at_candidate = False
        if same_release and at_candidate:
            applied = set(self._releases.read_release_patches(f"{current}.txt"))
            patches = [patch_id for patch_id in patches if patch_id not in applied]

        # The release may change the application's dependencies, even
        # without any patch to apply.
        try:
            sync_project_venv(Path(self._repo.base_dir))
        except VenvSetupError as e:
            raise ReleaseManagerError(
                f"Failed to install the dependencies of release {version}: {e}"
            ) from e

        # Apply each patch sequentially
        for patch_id in patches:
            try:
                self._repo.patch_manager.apply_patch_files(
                    patch_id,
                    self._repo.model
                )
            except Exception as e:
                raise ReleaseManagerError(
                    f"Failed to apply patch {patch_id} from release {version}: {e}"
                ) from e

        # Update database version: X.Y.Z, X.Y.Z.postN for a hotfix (#68),
        # X.Y.Z-rcN for a candidate on a staging server (#69)
        match = re.match(r'^(\d+)\.(\d+)\.(\d+)(?:\.post(\d+)|-rc(\d+))?$', version)
        if not match:
            raise ReleaseManagerError(
                f"Invalid version format: {version}. Expected X.Y.Z, X.Y.Z.postN or X.Y.Z-rcN"
            )

        major, minor, patch = map(int, match.groups()[:3])
        if match.group(4):
            self._repo.database.register_release(
                major, minor, patch, pre_release='post', pre_release_num=match.group(4))
        elif match.group(5):
            self._repo.database.register_release(
                major, minor, patch, pre_release='rc', pre_release_num=match.group(5))
        else:
            self._repo.database.register_release(major, minor, patch)

        return patches

    # =========================================================================
    # ROLLBACK
    # =========================================================================

    def _slug_to_version(self, slug: str) -> Optional[str]:
        """Convert a snapshot slug back to a version string.

        Slug is version with '.' → '_' and '-' → '_'.
        First three underscore-separated numeric parts become X.Y.Z;
        any trailing parts are rejoined with '-'.
        """
        parts = slug.split('_')
        if len(parts) < 3:
            return None
        try:
            int(parts[0]); int(parts[1]); int(parts[2])
        except ValueError:
            return None
        base = '.'.join(parts[:3])
        # A hotfix X.Y.Z.postN, whose production branch is ho-prod-X.Y.Z.postN (#68)
        if len(parts) == 4 and re.fullmatch(r'post\d+', parts[3]):
            return f"{base}.{parts[3]}"
        return base + '-' + '_'.join(parts[3:]) if len(parts) > 3 else base

    def _list_rollback_versions(self) -> list:
        """Return available rollback versions (sorted descending) based on snapshots."""
        db = self._repo.database
        prefix = f"{db.name}_hop_snap_"
        snap_names = db.list_snapshots()
        versions = []
        for snap in snap_names:
            if snap.startswith(prefix):
                version = self._slug_to_version(snap[len(prefix):])
                if version:
                    try:
                        Version(version)
                        versions.append(version)
                    except InvalidVersion:
                        pass
        versions.sort(key=lambda v: Version(v), reverse=True)
        return versions

    def rollback_production(self, to_version: str = None) -> dict:
        """Rollback production database to a previous version.

        Restores the database from the corresponding snapshot and checks out
        the immutable ho-prod-X.Y.Z branch.

        Args:
            to_version: Target version (default: latest available previous version)

        Returns:
            dict with from_version, to_version, snapshot, branch

        Raises:
            ReleaseManagerError: If no snapshot available or branch missing
        """
        self._validate_production_upgrade()

        current_version = self._repo.database.last_release_s
        available = self._list_rollback_versions()

        if not available:
            raise ReleaseManagerError("No snapshots available for rollback.")

        if to_version is None:
            try:
                current_v = Version(current_version)
                candidates = [v for v in available if Version(v) < current_v]
                if not candidates:
                    raise ReleaseManagerError(
                        f"No previous version available for {current_version}."
                    )
                to_version = max(candidates, key=lambda v: Version(v))
            except InvalidVersion as e:
                raise ReleaseManagerError(f"Cannot parse version: {e}") from e

        if to_version not in available:
            raise ReleaseManagerError(
                f"No snapshot available for version {to_version}.\n"
                f"Available: {', '.join(available)}"
            )

        db = self._repo.database
        version_slug = to_version.replace('.', '_').replace('-', '_')
        snap_name = f"{db.name}_hop_snap_{version_slug}"
        prod_branch = f"ho-prod-{to_version}"

        # Fetch so ho-prod-X.Y.Z is visible if not already local
        git_repo = self._repo.hgit._HGit__git_repo
        try:
            git_repo.remotes.origin.fetch(prune=True)
        except Exception as e:
            raise ReleaseManagerError(f"Failed to fetch from origin: {e}") from e

        # Restore database
        db.terminate_active_connections()
        db.restore_from_snapshot(snap_name)
        db._Database__model.reconnect(reload=True)

        # Checkout ho-prod-X.Y.Z
        local_heads = {h.name: h for h in git_repo.heads}
        if prod_branch in local_heads:
            local_heads[prod_branch].checkout()
        else:
            git_repo.git.checkout('-b', prod_branch, f'origin/{prod_branch}')

        return {
            'from_version': current_version,
            'to_version': to_version,
            'snapshot': snap_name,
            'branch': prod_branch,
        }
