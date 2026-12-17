"""
Migration Manager for half_orm_dev

Manages migrations for half_orm_dev itself (not database schema migrations).
Similar to PatchManager but for tool migrations (directory structure changes,
configuration updates, etc.).

Directory structure:
    half_orm_dev/migrations/
    ├── log                    # List of applied migrations (version format)
    └── major/                 # Major version
        └── minor/             # Minor version
            └── patch/         # Patch version (stable migrations here)
                ├── 00_migration_name.py
                ├── 01_another_migration.py
                └── a20/       # Pre-release migrations (4th level, PEP 440)
                    └── 01_migration_name.py

Each migration file must define:
    - migrate(repo): Execute the migration
    - get_description(): Return migration description
"""

import os
import re
import subprocess
import sys
import importlib.util
from configparser import ConfigParser
from packaging import version
import click
from pathlib import Path
from typing import List, Dict, Optional, Tuple
from half_orm import utils
from half_orm_dev.decorators import with_dynamic_branch_lock

# Where half-orm documents what a major release requires of the code.
HALF_ORM_BREAKING_CHANGES_URL = (
    'https://half-orm.github.io/half-orm/latest/breaking-changes/#breaking-{major}-0-0')


class MigrationManagerError(Exception):
    """Base exception for MigrationManager operations."""

class MigrationManager:
    """
    Manages half_orm_dev migrations (tool migrations, not DB schema).

    Handles:
    - Detecting which migrations need to run
    - Executing migrations sequentially
    - Tracking applied migrations in migrations/log
    - Creating Git commits for migrations
    - Updating hop_version in .hop/config
    """

    def __init__(self, repo):
        """
        Initialize MigrationManager.

        Args:
            repo: Repo instance
        """
        self._repo = repo

        # Path to migrations directory (in half_orm_dev package)
        self._migrations_root = Path(__file__).parent / 'migrations'

    def _version_to_path(self, version_str: str) -> Path:
        """
        Convert a version string to its migration directory path.

        For stable versions (e.g., "0.17.5") returns major/minor/patch/.
        For pre-release versions (e.g., "1.0.0a20") returns major/minor/patch/pre/
        where pre is the pre-release segment (e.g., "a20").

        Args:
            version_str: PEP 440 version string

        Returns:
            Path to migration directory
        """
        v = version.parse(version_str)
        major, minor, patch = v.release[:3]
        base = self._migrations_root / str(major) / str(minor) / str(patch)
        if v.pre:
            pre_str = ''.join(str(p) for p in v.pre)
            return base / pre_str
        return base

    def get_pending_migrations(self, current_version: str, target_version: str) -> List[Tuple[str, Path]]:
        """
        Get list of migrations that need to be applied.

        Compares current version (from .hop/config) with target version (from hop_version())
        and returns all migrations in between, sorted by PEP 440 version order.

        Directory structure:
            migrations/major/minor/patch/         ← stable version scripts
            migrations/major/minor/patch/a20/     ← pre-release scripts (4th level)

        Args:
            current_version: Current version from .hop/config (e.g., "0.17.0" or "1.0.0-a19")
            target_version: Target version from hop_version() (e.g., "0.17.1" or "1.0.0-a20")

        Returns:
            List of (version_str, migration_dir_path) tuples in PEP 440 order
        """
        current = version.parse(current_version)
        target = version.parse(target_version)

        candidates = []

        for major_dir in sorted(self._migrations_root.iterdir(), key=lambda p: int(p.name) if p.name.isdigit() else -1):
            if not major_dir.is_dir() or not major_dir.name.isdigit():
                continue
            major = int(major_dir.name)

            for minor_dir in sorted(major_dir.iterdir(), key=lambda p: int(p.name) if p.name.isdigit() else -1):
                if not minor_dir.is_dir() or not minor_dir.name.isdigit():
                    continue
                minor = int(minor_dir.name)

                for patch_dir in sorted(minor_dir.iterdir(), key=lambda p: int(p.name) if p.name.isdigit() else -1):
                    if not patch_dir.is_dir() or not patch_dir.name.isdigit():
                        continue
                    patch = int(patch_dir.name)
                    base_version_str = f"{major}.{minor}.{patch}"

                    # 4th level: pre-release subdirectories (e.g., a20/, b1/, rc2/)
                    for pre_dir in sorted(patch_dir.iterdir()):
                        if not pre_dir.is_dir() or not re.match(r'^[a-z]+\d+$', pre_dir.name):
                            continue
                        pre_version_str = f"{base_version_str}{pre_dir.name}"
                        try:
                            v = version.parse(pre_version_str)
                        except Exception:
                            continue
                        if current < v <= target and list(pre_dir.glob('*.py')):
                            candidates.append((pre_version_str, pre_dir))

                    # Stable version scripts at patch level
                    stable_files = list(patch_dir.glob('*.py'))
                    if stable_files:
                        try:
                            v = version.parse(base_version_str)
                        except Exception:
                            continue
                        if current < v <= target:
                            candidates.append((base_version_str, patch_dir))

        # Sort by PEP 440 version (pre-releases sort before their stable counterpart)
        candidates.sort(key=lambda x: version.parse(x[0]))
        return candidates

    def _load_migration_module(self, migration_file: Path):
        """
        Dynamically load a migration Python file as a module.

        Args:
            migration_file: Path to migration .py file

        Returns:
            Loaded module
        """
        spec = importlib.util.spec_from_file_location(
            migration_file.stem,
            migration_file
        )
        if spec is None or spec.loader is None:
            raise MigrationManagerError(
                f"Could not load migration file: {migration_file}"
            )

        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)

        return module

    def apply_migration(self, version_str: str, migration_dir: Path) -> Dict:
        """
        Apply a single migration.

        Args:
            version_str: Version string (e.g., "0.17.1")
            migration_dir: Path to migration directory

        Returns:
            Dict with migration results including:
            - version: Version string
            - applied_files: List of applied file names
            - sync_files: List of files to sync to active branches
            - moved_paths: List of (old, new) directories the scripts
              renamed here, to rename on each active branch with its own
              content (a script declares them in its result)
            - errors: List of error messages
        """
        result = {
            'version': version_str,
            'applied_files': [],
            'sync_files': [],
            'moved_paths': [],
            'errors': []
        }

        # Get all .py files in migration directory (sorted)
        migration_files = sorted(migration_dir.glob('*.py'))

        if not migration_files:
            raise MigrationManagerError(
                f"No migration files found in {migration_dir}"
            )

        # Execute each migration file
        for migration_file in migration_files:
            try:
                # Load migration module
                module = self._load_migration_module(migration_file)

                # Validate module has required functions
                if not hasattr(module, 'migrate'):
                    raise MigrationManagerError(
                        f"Migration {migration_file.name} missing migrate() function"
                    )

                # Execute migration.
                # The repo is guaranteed clean before migration starts, so the
                # git index is empty here.  Everything staged by this script is
                # exclusively a migration-induced change.
                migration_result = module.migrate(self._repo)

                result['applied_files'].append(migration_file.name)

                # Auto-detect files staged by the script (via hgit.add()).
                # Since the index was empty before migration, git diff --cached
                # returns exactly the files this script modified.
                git_repo = self._repo.hgit._HGit__git_repo
                auto_staged = set(
                    git_repo.git.diff('--cached', '--name-only').splitlines()
                )

                # Merge with sync_files explicitly declared by the script.
                declared = (
                    list(migration_result.get('sync_files', []))
                    if isinstance(migration_result, dict) else []
                )
                all_sync = list(dict.fromkeys(declared + list(auto_staged)))
                if all_sync:
                    result['sync_files'].extend(all_sync)
                if isinstance(migration_result, dict):
                    result['moved_paths'].extend(
                        tuple(pair) for pair in migration_result.get('moved_paths', []))

            except Exception as e:
                error_msg = f"Error in {migration_file.name}: {e}"
                result['errors'].append(error_msg)
                raise MigrationManagerError(error_msg) from e

        # Deduplicate across all scripts (git diff --cached is cumulative)
        result['sync_files'] = list(dict.fromkeys(result['sync_files']))
        return result

    def run_migrations(self, target_version: str, create_commit: bool = True) -> Dict:
        """
        Run all pending migrations from the current repo version up to target_version.

        Must be called via Repo.run_migrations_if_needed() (enforced by guard).
        Must be called while on the ho-prod branch.

        Args:
            target_version: Target version string (e.g., "1.0.0-a26")
            create_commit: Whether to create a Git commit after migration

        Returns:
            Dict with keys:
                - target_version: str
                - migrations_applied: List of per-migration result dicts
                - commit_created: bool
                - commit_message: str (only when commit_created is True)
                - sync_result: dict from commit_and_sync_to_active_branches
                - errors: List of non-fatal warning strings
        """
        if not getattr(self._repo, '_migration_running', False):
            raise MigrationManagerError(
                "run_migrations() must be called via Repo.run_migrations_if_needed()."
            )

        result = {
            'target_version': target_version,
            'migrations_applied': [],
            'errors': [],
            'commit_created': False,
            'notified_branches': []
        }

        current_version = self._repo.config.hop_version

        comparison = self._repo.compare_versions(current_version, target_version)
        if comparison >= 0:
            return result

        pending = self.get_pending_migrations(current_version, target_version)

        try:
            for version_str, migration_dir in pending:
                migration_result = self.apply_migration(version_str, migration_dir)
                result['migrations_applied'].append(migration_result)

            # hop_version setter calls write() internally — one write only
            self._repo.config.hop_version = target_version

            self._update_pyproject_dependency_version(target_version)
        except Exception:
            self._repo.hgit.rollback_to_snapshot()
            raise

        all_sync_files = ['pyproject.toml']
        for migration in result['migrations_applied']:
            all_sync_files.extend(migration.get('sync_files', []))
        moved_paths = []
        for migration in result['migrations_applied']:
            moved_paths.extend(migration.get('moved_paths', []))
        # A moved directory is moved on each branch with its own content:
        # copying this branch's would overwrite it.
        all_sync_files = [
            f for f in dict.fromkeys(all_sync_files)
            if not any(f == d or f.startswith(f"{d}/")
                       for pair in moved_paths for d in pair)
        ]

        if create_commit and self._repo.hgit:
            commit_msg = self._create_migration_commit_message(
                current_version, target_version, result['migrations_applied']
            )

            sync_result = self._repo.commit_and_sync_to_active_branches(
                message=commit_msg,
                reason=f"migration {current_version} → {target_version}",
                files=all_sync_files,
                moved_paths=moved_paths or None
            )

            result['commit_created'] = True
            result['commit_message'] = commit_msg
            result['sync_result'] = sync_result

            try:
                self._create_migration_tag(current_version, target_version, sync_result)
            except Exception as e:
                result['errors'].append(f"Migration tag creation failed: {e}")

            try:
                failures = self._regenerate_modules_after_migration(
                    current_version, target_version)
            except Exception as e:
                failures = [f"Module regeneration after migration failed: {e}"]
            result['errors'].extend(failures)
            result['regeneration_failures'] = failures

            if not self._repo.production:
                self._report_after_migration(current_version, target_version)

        return result

    def _report_after_migration(self, current_version: str, target_version: str) -> None:
        """
        After the modules are regenerated and committed, on ho-prod: show the
        undefined names of the code, then run the tests. For information only
        (#77): the migration is done, `patch merge` refuses undefined names
        and failing tests.
        """
        from half_orm_dev import undefined_names
        base_dir = self._repo.base_dir
        try:
            found = undefined_names.check_repository(base_dir)
        except Exception as e:  # pylint: disable=broad-except
            print(f"  ⚠  Could not check the code for undefined names: {e}", file=sys.stderr)
            found = []
        if found:
            print()
            for line in undefined_names.report(
                    found, 'Undefined names in the code after the migration '
                    '(certain to fail at run time):'):
                print(line)
            notes = self.get_breaking_changes(current_version, target_version)
            if notes:
                versions = ', '.join(note['version'] for note in notes)
                print(f"  The breaking changes of half-orm-dev {versions} say what changed "
                      f"(half_orm_dev/migrations/hop/BREAKING_CHANGES-<version>.md).")
            print("  `patch merge` refuses them: fix them in the next patch.")

        tests_dir = Path(base_dir) / 'tests'
        if not tests_dir.is_dir():
            return
        try:
            self._repo.restore_database_from_schema()
            run = subprocess.run(
                ['pytest', '-q', '--tb=line', '-p', 'no:cacheprovider'],
                cwd=base_dir, capture_output=True, text=True)
        except FileNotFoundError:
            return
        except Exception as e:  # pylint: disable=broad-except
            print(f"  ⚠  Could not run the tests after the migration: {e}", file=sys.stderr)
            return
        summary = (run.stdout.strip().splitlines() or [''])[-1]
        if run.returncode in (0, 5):
            print(f"  ✓ Tests after the migration: {summary}")
        else:
            print(f"  ⚠ Tests after the migration fail (for information): {summary}")
            for line in run.stdout.strip().splitlines()[-15:-1]:
                print(f"    {line}")

    @with_dynamic_branch_lock(lambda self, *args, **kwargs: 'ho-prod')
    def revert_migration(self) -> None:
        """
        Revert the most recently tagged migration.

        Acquires a lock on ho-prod (via decorator), finds the ho-migration/*
        tag with the highest version, and runs `git revert --no-edit` on each
        affected branch (active branches first, then ho-prod).  The tag is
        deleted (local + remote) after a successful revert.

        Raises:
            MigrationManagerError: if no migration tag exists (never migrated,
                or already locked by a production promotion).
        """
        git_repo = self._repo.hgit._HGit__git_repo

        migration_tags = sorted(
            [t for t in git_repo.tags if t.name.startswith('ho-migration/')],
            key=lambda t: version.parse(t.name[len('ho-migration/'):]),
            reverse=True,
        )
        if not migration_tags:
            raise MigrationManagerError(
                "No migration tag found — revert is not possible "
                "(migration was never run, or already locked by a "
                "production promotion)."
            )
        tag = migration_tags[0]

        # Parse annotation: "Migration from X to Y\nho-prod:<sha>\nbranch:<sha>…"
        shas: Dict = {}
        for line in tag.tag.message.splitlines()[1:]:
            if ':' in line:
                branch, sha = line.split(':', 1)
                shas[branch.strip()] = sha.strip()

        if 'ho-prod' not in shas:
            raise MigrationManagerError(
                f"Migration tag {tag.name} is malformed (missing ho-prod SHA)."
            )

        # Revert sync commits on active branches first
        for branch, sha in shas.items():
            if branch == 'ho-prod':
                continue
            git_repo.git.checkout(branch)
            git_repo.git.revert(sha, '--no-edit')
            self._repo.hgit.push_branch(branch)

        # Revert migration commit on ho-prod last
        git_repo.git.checkout('ho-prod')
        git_repo.git.revert(shas['ho-prod'], '--no-edit')
        self._repo.hgit.push_branch('ho-prod')

        # Remove tag (local + remote)
        self._repo.hgit.delete_local_tag(tag.name)
        try:
            self._repo.hgit.delete_remote_tag(tag.name)
        except Exception:
            pass  # remote tag may already be gone

    def _ensure_active_branches_synced(self) -> None:
        """Verify all active branches are in sync with origin before migration.

        Branches that are behind are fast-forwarded automatically (no local commits
        at risk).  Branches that are ahead or diverged block the migration — the
        developer must push or resolve before proceeding.

        Raises:
            MigrationManagerError: if any active branch is ahead or diverged.
        """
        repo = self._repo
        git_repo = repo.hgit._HGit__git_repo
        current_branch = git_repo.active_branch.name

        try:
            branches_status = repo.hgit.get_active_branches_status()
        except Exception as e:
            # This check exists specifically to block migration when branches
            # are out of sync - failing to even determine their status must
            # block too, not silently let the migration through.
            raise MigrationManagerError(
                f"Cannot verify active branches are in sync with origin: {e}"
            ) from e

        prod_info = branches_status.get('prod_branch')
        prod_branches = [prod_info['name']] if prod_info else []
        patch_branches = [b['name'] for b in branches_status.get('patch_branches', [])]
        release_branches = [b['name'] for b in branches_status.get('release_branches', [])]
        # ho-staged/* branches are frozen after merge — excluded from sync checks
        active_branches = prod_branches + release_branches + patch_branches

        blocked = []
        for branch in active_branches:
            try:
                synced, status = repo.hgit.is_branch_synced(branch)
                if synced:
                    continue
                if status == 'behind':
                    # Fast-forward: no local commits at risk
                    repo.hgit.checkout(branch)
                    git_repo.git.merge('--ff-only', f'origin/{branch}')
                elif status in ('ahead', 'diverged'):
                    blocked.append((branch, status))
            except Exception:
                pass  # branch may not exist locally, skip

        # Return to original branch
        try:
            repo.hgit.checkout(current_branch)
        except Exception:
            pass

        if blocked:
            ahead = [(b, s) for b, s in blocked if s == 'ahead']
            diverged = [(b, s) for b, s in blocked if s == 'diverged']
            parts = []
            if ahead:
                branch_list = ', '.join(b for b, _ in ahead)
                parts.append(
                    f"  Branches ahead of origin (unpushed commits) — push first:\n"
                    + '\n'.join(f"    git push origin {b}" for b, _ in ahead)
                )
            if diverged:
                parts.append(
                    f"  Branches diverged from origin (local and remote have diverged) "
                    f"— rebase or merge to resolve:\n"
                    + '\n'.join(f"    {b}" for b, _ in diverged)
                )
            raise MigrationManagerError(
                f"Migration blocked: active branches are not in sync with origin.\n"
                + '\n'.join(parts)
            )

    def _regenerate_modules_after_migration(
        self, from_version: str, to_version: str
    ) -> List[str]:
        """Regenerate the project modules after a migration on all active branches.

        Returns:
            One message per branch where the modules were not regenerated
            (or not pushed), with the full error. The caller reports them;
            [] when all went well. (A tests/conftest.py or a generated test
            changed by hand no longer makes generate() refuse: it writes the
            .honew next to it, and says so, #95.)

        ho-prod is regenerated against the production schema (schema.sql),
        a release branch against it plus the validated patches of its
        context (before, the modules of its staged patches were deleted).
        A patch branch carries relations of its own patch: modules are not
        regenerated on ho-patch/* at all - the developer re-runs
        `hop patch apply` there.

        Stale local branches (no longer on remote) are skipped to avoid pre-commit
        hook failures.
        """
        if self._repo.production:
            raise MigrationManagerError(
                "PRODUCTION SAFETY: _regenerate_modules_after_migration() is forbidden "
                "on a production server.\nModule regeneration (which includes database "
                "restoration) must never run in production."
            )
        from half_orm_dev import modules as _modules

        repo = self._repo
        git_repo = repo.hgit._HGit__git_repo
        package_name = repo.name
        package_dir = str(Path(repo.base_dir) / package_name)

        commit_msg = (
            f"[HOP] Regenerate modules (migration {from_version} → {to_version})"
        )

        # Collect active branches, filtering out stale ones (no remote counterpart)
        try:
            branches_status = repo.hgit.get_active_branches_status()
        except Exception as e:
            # Falling back to {} means only ho-prod gets regenerated below -
            # any active release/patch branch silently misses its module
            # regeneration for this migration. Surface it rather than
            # leaving branches quietly out of sync.
            print(
                f"  ⚠  Could not list active branches: {e}\n"
                f"  Only ho-prod will be regenerated - release/patch branches "
                f"may be left out of sync with this migration.",
                file=sys.stderr
            )
            branches_status = {}

        patch_branches = [
            b['name'] for b in branches_status.get('patch_branches', [])
            if b.get('exists_on_remote', True)
        ]
        release_branches = [
            b['name'] for b in branches_status.get('release_branches', [])
            if b.get('exists_on_remote', True)
        ]
        # ho-patch/* branches receive .hop/ and pyproject.toml updates but skip
        # module regeneration: their schema may include tables not yet in
        # production, so generate() would delete modules for those new tables.
        # The developer re-runs `hop patch apply` to regenerate with the correct schema.
        all_branches = ['ho-prod'] + release_branches + patch_branches

        failures = []
        for branch in all_branches:
            try:
                repo.hgit.checkout(branch)

                # The DB as the branch needs it, so that generate()
                # introspects a known set of relations: production, plus
                # the release context on a release branch. A patch branch
                # is not regenerated: the developer re-runs `hop patch
                # apply` there.
                repo.restore_database_from_schema()
                if branch in release_branches:
                    # A release branch has the modules of its staged patches:
                    # its context is replayed first, as `patch apply` does,
                    # or generate() would delete them.
                    self._replay_release_context(branch.split('/', 1)[1])

                if not branch in patch_branches:
                    _modules.generate(repo)
                repo.hgit.add(package_dir)
                # generate() also writes under tests/ (constraints.txt,
                # generated tests): committed with the package.
                _modules.stage_generated_tests(git_repo.git, repo.base_dir)
                if not git_repo.git.diff('--cached', '--name-only').strip():
                    continue
                repo.hgit.commit('-m', commit_msg)
                try:
                    repo.hgit.push_branch(branch)
                except Exception as push_err:
                    failures.append(
                        f"Modules regenerated on {branch} but not pushed: {push_err}\n"
                        f"  git push origin {branch}")
            except Exception as e:
                # Nothing half done on this branch: what generate() wrote
                # is left out, the next branch starts clean.
                try:
                    git_repo.git.reset('--hard', 'HEAD')
                except Exception:
                    pass
                failures.append(f"Modules not regenerated on {branch}:\n{e}")

        repo.hgit.checkout('ho-prod')
        return failures

    def _replay_release_context(self, version: str) -> None:
        """Apply, on the production schema, the validated patches of release
        version and of the releases before it (#73), from Patches/staged/ of
        the branch checked out."""
        repo = self._repo
        context = repo.release_manager.get_release_context_patches(version)
        patch_manager = repo.patch_manager
        # Since 2.1 (#93), the staged patches of an earlier release are on
        # its branch only.
        patch_manager._staged_sources = patch_manager._staged_from_release_branches(context)
        try:
            for patch_id, _ in context:
                patch_manager.apply_patch_files(patch_id, repo.model, status="staged")
        finally:
            patch_manager._release_staged_sources()

    def _create_migration_commit_message(
        self,
        from_version: str,
        to_version: str,
        migrations: List[Dict]
    ) -> str:
        """
        Create commit message for migration.

        Args:
            from_version: Starting version
            to_version: Target version
            migrations: List of migration result dicts (can be empty)

        Returns:
            Commit message string
        """
        lines = [
            f"[HOP] Migration from {from_version} to {to_version}"
        ]

        if migrations:
            lines.append("")
            lines.append("Applied migrations:")
            for migration in migrations:
                version = migration['version']
                files = migration['applied_files']
                lines.append(f"  - {version}: {', '.join(files)}")
        else:
            lines.append("")
            lines.append("No migration scripts needed (version update only)")

        return '\n'.join(lines)

    def _create_migration_tag(
        self, from_version: str, to_version: str, sync_result: Dict
    ) -> None:
        """
        Create annotated tag ho-migration/{to_version} encoding commit SHAs.

        The annotation stores the ho-prod commit SHA and the SHA of each sync
        commit on active branches, enabling revert_migration() to undo the
        migration precisely.

        If the tag already exists (e.g. a previous failed migration left it),
        it is deleted first.
        """
        tag_name = f"ho-migration/{to_version}"

        # Remove stale tag if present
        if self._repo.hgit.tag_exists(tag_name):
            self._repo.hgit.delete_local_tag(tag_name)
            try:
                self._repo.hgit.delete_remote_tag(tag_name)
            except Exception:
                pass  # remote tag may not exist

        ho_prod_sha = self._repo.hgit._HGit__git_repo.head.commit.hexsha
        branch_commits = (
            sync_result.get('sync_result', {}).get('branch_commits', {})
        )

        lines = [f"Migration from {from_version} to {to_version}"]
        lines.append(f"ho-prod:{ho_prod_sha}")
        for branch, sha in branch_commits.items():
            lines.append(f"{branch}:{sha}")

        self._repo.hgit.create_tag(tag_name, message='\n'.join(lines))
        self._repo.hgit.push_tag(tag_name)

    def _update_pyproject_dependency_version(self, target_version: str) -> None:
        """
        Update half_orm_dev version in pyproject.toml.

        This ensures the project's dependency on half_orm_dev always matches
        the current tool version after each migration.

        Handles both == and >= version specifiers.

        Args:
            target_version: New version to set for half_orm_dev dependency
        """
        import re

        pyproject_path = Path(self._repo.base_dir) / "pyproject.toml"

        if not pyproject_path.exists():
            return

        try:
            content = pyproject_path.read_text()

            # Only update if half_orm_dev dependency exists (== or >=)
            if 'half_orm_dev==' not in content and 'half_orm_dev>=' not in content:
                return

            # Update the version (handles both == and >=)
            new_content = re.sub(
                r'half_orm_dev[>=]=[\d.a-zA-Z-]+',
                f'half_orm_dev=={target_version}',
                content
            )

            if new_content != content:
                pyproject_path.write_text(new_content)
                if self._repo.hgit:
                    self._repo.hgit.add(str(pyproject_path))
                print(f"  Updated pyproject.toml: half_orm_dev=={target_version}")

        except Exception as e:
            # Non-critical - don't fail migration
            print(f"  Warning: Could not update pyproject.toml: {e}")

    def check_migration_needed(self, current_tool_version: str) -> bool:
        """
        Check if migration is needed.

        Compares current tool version with hop_version in .hop/config.
        Properly handles pre-release versions (alpha, beta, rc).

        Args:
            current_tool_version: Current half_orm_dev version (e.g., "0.17.2-a5")

        Returns:
            True if migration/update is needed
        """
        config_version = self._repo.config.hop_version

        # If no hop_version is configured, no migration needed
        if not config_version:
            return False

        try:
            # Use Repo's centralized comparison method
            # Returns: 1 if current > config, 0 if equal, -1 if current < config
            comparison = self._repo.compare_versions(current_tool_version, config_version)

            # Migration needed if current version is higher
            # This now properly compares: 0.17.2a5 > 0.17.2a3 → returns 1 ✓
            return comparison > 0

        except Exception as e:
            # If version parsing fails, log warning and don't block
            import warnings
            warnings.warn(
                f"Could not parse versions for migration check: "
                f"current={current_tool_version}, config={config_version}. "
                f"Error: {e}",
                UserWarning
            )
            return False

    def get_breaking_changes(self, current_version: str, target_version: str) -> List[Dict]:
        """
        Collect half_orm_dev's breaking-changes notes for ]current, target].

        These describe what the migration about to run does to the
        repository -- the .hop/ layout, a command, the generated code -- and
        are shown in full before it runs. half-orm's own notes are not
        collected: see half_orm_major_change().

        Files live in migrations/hop/ as BREAKING_CHANGES-X.Y.Z.md.

        Args:
            current_version: Current hop version (exclusive lower bound)
            target_version:  Target hop version (inclusive upper bound)

        Returns:
            List of dicts ordered by version, each with keys:
                - component: 'hop'
                - version:   version string from filename
                - content:   file content
        """
        results = []
        try:
            current = version.parse(current_version)
            target = version.parse(target_version)
            # Use base versions (major.minor.micro, no pre/post/dev) for range
            # bounds so that a file named '1.0.0' is included when migrating to
            # '1.0.0-a1' (whose base version is also '1.0.0').
            current_base = version.parse(current.base_version)
            target_base = version.parse(target.base_version)
        except Exception:
            return results

        bc_dir = self._migrations_root / 'hop'
        if not bc_dir.is_dir():
            return results
        for bc_file in sorted(bc_dir.glob('BREAKING_CHANGES-*.md')):
            # filename: BREAKING_CHANGES-X.Y.Z.md  (hyphens in pre-release OK)
            raw = bc_file.stem[len('BREAKING_CHANGES-'):]  # e.g. '1.0.0' or '1.0.0-rc1'
            try:
                file_version = version.parse(raw)
            except Exception:
                continue
            # A note for a pre-release (2.0.0-a7) is compared with the full
            # versions: between two alphas the base versions are equal, and
            # it would never be shown.
            if file_version.is_prerelease:
                in_range = current < file_version <= target
            else:
                in_range = current_base < file_version <= target_base
            if in_range:
                results.append({
                    'component': 'hop',
                    'version': raw,
                    'content': bc_file.read_text(encoding='utf-8'),
                })

        results.sort(key=lambda r: version.parse(r['version']))
        return results

    @staticmethod
    def half_orm_major_change(current_version: str, target_version: str) -> Optional[Tuple[int, int]]:
        """
        The half-orm major versions a migration moves between, if it does.

        half-orm follows Semantic Versioning: only a major release requires
        changes to the application's code, and its notes are on half-orm's
        documentation, where a developer -- the one running this, on a
        machine with a browser -- is pointed. half_orm_dev's major version
        is half-orm's (its CLI loads nothing else), so a change of
        half_orm_dev's major version is a change of half-orm's.

        Args:
            current_version: Current hop version
            target_version:  Target hop version

        Returns:
            ``(from_major, to_major)``, or None when the major version does
            not move forward or a version cannot be read.
        """
        try:
            current = version.parse(current_version).major
            target = version.parse(target_version).major
        except Exception:
            return None
        return (current, target) if target > current else None
