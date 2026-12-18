"""
ReleaseManager module for half-orm-dev

Manages release files (releases/*.txt), version calculation, and release
lifecycle (stage → rc → production) for the Git-centric workflow.
"""

import fnmatch
import os
import re
import sys
import shutil
import subprocess

from pathlib import Path
from typing import Optional, Tuple, List, Dict, Literal
from datetime import datetime, timezone

import click

from git.exc import GitCommandError
from packaging.version import Version, InvalidVersion
from half_orm_dev.decorators import with_dynamic_branch_lock
from half_orm import utils
from half_orm_dev.release_file import ReleaseFile
from half_orm_dev.venv_setup import (
    sync_project_venv, VenvSetupError, DEPENDENCY_FILES, fingerprint_of,
    recorded_fingerprint, has_project_venv, requirements_of,
    backup_venv, restore_venv, install_requirements,
)


class ReleaseManagerError(Exception):
    """Base exception for ReleaseManager operations."""
    pass


class ReleaseVersionError(ReleaseManagerError):
    """Raised when version calculation or parsing fails."""
    pass


class ReleaseFileError(ReleaseManagerError):
    """Raised when release file operations fail."""
    pass


class ReleaseManager:
    """
    Manages release files and version lifecycle.

    Handles creation, validation, and management of releases/*.txt files
    following the Git-centric workflow specifications.

    Release stages:
    - X.Y.Z-stage.txt: Development stage (mutable)
    - X.Y.Z-rc[N].txt: Release candidate (immutable)
    - X.Y.Z.txt: Production release (immutable)
    - X.Y.Z-hotfix[N].txt: Emergency hotfix (immutable)

    Examples:
        # Create new release
        release_mgr = ReleaseManager(repo)
        result = release_mgr.create_release('minor')
        # Creates branch ho-release/1.4.0

        # Find latest version
        version = release_mgr.find_latest_version()
        print(f"Latest: {version}")  # "1.3.5-rc2"

        # Calculate next version
        next_ver = release_mgr.calculate_next_version(version, 'patch')
        print(f"Next: {next_ver}")  # "1.3.6"
    """

    def __init__(self, repo):
        """
        Initialize ReleaseManager.

        Args:
            repo: Repo instance providing access to repository state
        """
        self._repo = repo
        self._base_dir = str(repo.base_dir)
        self._releases_dir = Path(repo.releases_dir)



    def _get_production_version(self) -> str:
        """
        Get production version from model/schema.sql symlink.

        Reads the version from model/schema.sql symlink target filename.
        Validates consistency with database metadata if accessible.

        Returns:
            str: Production version (e.g., "1.3.5")

        Raises:
            ReleaseFileError: If model/ directory or schema.sql missing
            ReleaseFileError: If symlink target has invalid format

        Examples:
            # schema.sql -> schema-1.3.5.sql
            version = mgr._get_production_version()
            # Returns: "1.3.5"
        """
        schema_path = Path(self._base_dir) / ".hop" / "model" / "schema.sql"

        return self._parse_version_from_symlink(schema_path)

    def get_production_version_on_ho_prod(self) -> Optional[str]:
        """
        Production version as recorded on ho-prod.

        _get_production_version() reads model/schema.sql in the working
        tree, i.e. what the *current branch* believes production to be.
        That is what a patch branch was told when it last received a
        .hop/ sync, and it never moves again on a branch that stopped
        receiving them - so `hop check` kept reporting a production
        version several releases behind, unchanged no matter how many
        times it ran, while the pull it had just done had brought ho-prod
        up to date all along.

        Read with `git show` rather than a checkout: no clean working
        tree required, nothing to restore if interrupted.

        Returns:
            Version string (e.g. "1.3.5"), or None when ho-prod carries
            no readable schema symlink (fresh repository, no git)
        """
        if not self._repo.hgit:
            return None

        # Since 2.1 (#92) the state is ho-state, the same for every branch.
        source = ('origin/ho-state:model/schema.sql' if self._repo.state_is_shared
                  else 'ho-prod:.hop/model/schema.sql')
        try:
            target = self._repo.hgit._HGit__git_repo.git.show(source)
        except Exception:  # GitCommandError, no ho-prod, no such path
            return None

        match = re.match(r'^schema-(\d+\.\d+\.\d+(?:\.post\d+)?)\.sql$', target.strip())
        return match.group(1) if match else None

    def get_releases_info_on_ho_prod(self) -> Optional[Dict]:
        """
        Releases in preparation as recorded on ho-prod.

        The counterpart of get_production_version_on_ho_prod() for
        .hop/releases/*.toml: ho-prod holds the reference copy (release
        creation commits it there, and every merge syncs it back), so a
        branch that stopped receiving syncs must not be the one telling
        `hop check` which releases exist.

        Returns:
            {version: {'patches_file', 'candidates', 'staged', 'metadata'}},
            or None when ho-prod cannot be read at all - the caller then
            falls back to the working tree
        """
        if not self._repo.hgit:
            return None

        git = self._repo.hgit._HGit__git_repo.git
        # Since 2.1 (#92) the state is ho-state, the same for every branch.
        ref, prefix = (('origin/ho-state', 'releases/') if self._repo.state_is_shared
                       else ('ho-prod', '.hop/releases/'))

        try:
            listing = git.ls_tree('--name-only', ref, prefix)
        except Exception:  # GitCommandError, no ho-prod
            return None

        releases_info = {}
        for path in listing.splitlines():
            path = path.strip()
            if not path.endswith('-patches.toml'):
                continue

            version = Path(path).name.replace('-patches.toml', '')
            try:
                content = git.show(f'{ref}:{path}')
                releases_info[version] = {
                    'patches_file': path if prefix.startswith('.hop/') else f'.hop/{path}',
                    'candidates': ReleaseFile.parse_patches(content, status='candidate'),
                    'staged': ReleaseFile.parse_patches(content, status='staged'),
                    'metadata': ReleaseFile.parse_metadata(content),
                }
            except Exception:  # unreadable or malformed - skip this one
                continue

        return releases_info

    def _parse_version_from_symlink(self, schema_path: Path) -> str:
        """
        Parse version from model/schema.sql symlink target.

        Extracts version number from symlink target filename following
        the pattern schema-X.Y.Z.sql.

        Args:
            schema_path: Path to model/schema.sql symlink

        Returns:
            str: Version string (e.g., "1.3.5")

        Raises:
            ReleaseFileError: If symlink missing, broken, or invalid format

        Examples:
            # schema.sql -> schema-1.3.5.sql
            version = mgr._parse_version_from_symlink(Path("model/schema.sql"))
            # Returns: "1.3.5"
        """
        # Check model/ directory exists
        model_dir = schema_path.parent
        if not model_dir.exists():
            raise ReleaseFileError(
                f"Model directory not found: {model_dir}\n"
                "Run 'half_orm dev init-project' first."
            )

        # Check schema.sql exists
        if not schema_path.exists():
            raise ReleaseFileError(
                f"Production schema file not found: {schema_path}\n"
                "Run 'half_orm dev init-project' to generate initial schema."
            )

        # Check it's a symlink
        if not schema_path.is_symlink():
            raise ReleaseFileError(
                f"Expected symlink but found regular file: {schema_path}"
            )

        # Get symlink target
        target = Path(os.readlink(schema_path))
        target_name = target.name if hasattr(target, 'name') else str(target)

        # Parse version from target filename: schema-X.Y.Z.sql
        # schema-X.Y.Z.sql, or schema-X.Y.Z.postN.sql after a hotfix (#67)
        pattern = r'^schema-(\d+\.\d+\.\d+(?:\.post\d+)?)\.sql$'
        match = re.match(pattern, target_name)

        if not match:
            raise ReleaseFileError(
                f"Invalid schema symlink target format: {target_name}\n"
                f"Expected: schema-X.Y.Z.sql (e.g., schema-1.3.5.sql)"
            )

        # Extract version from capture group
        version = match.group(1)

        return version

    def _check_and_init_from_database(self) -> bool:
        """
        Check for legacy project and offer to initialize from database.

        For projects migrating from half_orm 0.13.x, this method detects when ALL
        three required elements are missing (releases/, model/, ho-prod branch) and
        offers to initialize them from the existing database metadata.

        Workflow:
        1. Check if releases/, model/, and ho-prod all exist
        2. If ALL THREE are missing, prompt user to initialize from database
        3. Create ho-prod branch from current branch
        4. Read production version from half_orm_meta.view.hop_last_release
        5. Create releases/ and model/ directories
        6. Generate schema and metadata files using Database._generate_schema_sql()
        7. Create releases/X.Y.Z.txt EMPTY (production release)
        8. Commit the initialization

        Returns:
            bool: True if initialization was performed, False if skipped

        Raises:
            ReleaseManagerError: If database not accessible or initialization fails
            ReleaseManagerError: If project is in inconsistent state (only some parts exist)

        Examples:
            # Migrating old project
            if release_mgr._check_and_init_from_database():
                print("Initialized from database")
            else:
                print("Already initialized")
        """
        # Check what exists
        releases_exists = self._releases_dir.exists()
        model_dir = Path(self._repo.model_dir)
        model_exists = model_dir.exists() and (model_dir / "schema.sql").exists()
        ho_prod_exists = self._repo.hgit.branch_exists("ho-prod")

        # If all three exist, no initialization needed
        if releases_exists and model_exists and ho_prod_exists:
            return False

        # If only some exist, the project is in an inconsistent state
        if releases_exists or model_exists or ho_prod_exists:
            missing = []
            if not releases_exists:
                missing.append("releases/")
            if not model_exists:
                missing.append("model/")
            if not ho_prod_exists:
                missing.append("ho-prod branch")

            existing = []
            if releases_exists:
                existing.append("releases/")
            if model_exists:
                existing.append("model/")
            if ho_prod_exists:
                existing.append("ho-prod branch")

            raise ReleaseManagerError(
                f"Project in inconsistent state.\n\n"
                f"Missing: {', '.join(missing)}\n"
                f"Present: {', '.join(existing)}\n\n"
                f"For legacy migration, all three must be missing.\n"
                f"Please either:\n"
                f"  • Complete the setup manually, or\n"
                f"  • Remove existing elements to start fresh initialization"
            )

        # All three missing - offer to initialize from database
        click.echo(f"\n{utils.Color.bold('⚠ Legacy project detected')}")
        click.echo("The releases/ and model/ directories are missing.")
        click.echo("This appears to be a project from half_orm 0.13.x or earlier.")
        click.echo()
        click.echo("I can initialize the workflow from your existing database:")
        click.echo("  • Create ho-prod branch (if needed)")
        click.echo("  • Read production version from half_orm_meta.view.hop_last_release")
        click.echo("  • Create releases/ and model/ directories")
        click.echo("  • Generate schema and metadata files")
        click.echo("  • Create initial production release file")
        click.echo()

        if not click.confirm("Initialize from database?", default=True):
            raise ReleaseManagerError(
                "Cannot proceed without releases/ directory.\n"
                "Run this command again and confirm initialization, or\n"
                "manually create the releases/ directory structure."
            )

        try:
            # Ensure ho-prod branch exists
            click.echo(f"\n{utils.Color.bold('Checking ho-prod branch...')}")
            current_branch = self._repo.hgit.branch
            if not self._repo.hgit.branch_exists("ho-prod"):
                click.echo(f"  Creating ho-prod branch from {current_branch}...")
                try:
                    self._repo.hgit.create_branch("ho-prod", from_branch=current_branch)
                    click.echo(f"  {utils.Color.green('✓ Created ho-prod branch')}")

                    # Push to remote if exists
                    if self._repo.hgit.has_remote():
                        self._repo.hgit.push_branch("ho-prod")
                        click.echo(f"  {utils.Color.green('✓ Pushed ho-prod to origin')}")

                    # Switch to ho-prod
                    self._repo.hgit.checkout("ho-prod")
                except Exception as e:
                    raise ReleaseManagerError(f"Failed to create ho-prod branch: {e}")
            else:
                click.echo(f"  ✓ ho-prod branch already exists")
                # Switch to ho-prod
                if current_branch != "ho-prod":
                    self._repo.hgit.checkout("ho-prod")

            # Read production version from database
            click.echo(f"\n{utils.Color.bold('Reading version from database...')}")
            try:
                version_str = self._repo.database.last_release_s
                click.echo(f"  Production version: {utils.Color.green(version_str)}")
            except Exception as e:
                raise ReleaseManagerError(
                    f"Failed to read version from database.\n"
                    f"Error: {e}\n\n"
                    f"Ensure:\n"
                    f"  • Database is accessible\n"
                    f"  • half_orm_meta schema exists\n"
                    f"  • hop_last_release view is populated"
                )

            # Create directories
            click.echo(f"\n{utils.Color.bold('Creating directories...')}")
            self._releases_dir.mkdir(parents=True, exist_ok=True)
            click.echo(f"  ✓ Created {self._releases_dir}")
            model_dir.mkdir(parents=True, exist_ok=True)
            click.echo(f"  ✓ Created {model_dir}")

            # Generate schema and metadata files using existing method
            click.echo(f"\n{utils.Color.bold('Generating schema files...')}")
            try:
                self._repo.database._generate_schema_sql(version_str, model_dir)
                click.echo(f"  ✓ Generated schema-{version_str}.sql")
                click.echo(f"  ✓ Generated data-{version_str}.sql")
                click.echo(f"  ✓ Created symlink: schema.sql -> schema-{version_str}.sql")
            except Exception as e:
                raise ReleaseManagerError(f"Failed to generate schema files: {e}")

            # Create empty production release file
            click.echo(f"\n{utils.Color.bold('Creating release file...')}")
            release_file = self._releases_dir / f"{version_str}.txt"
            release_file.touch()
            click.echo(f"  ✓ Created {release_file.name} (empty - production release)")

            # Commit initialization
            click.echo(f"\n{utils.Color.bold('Committing initialization...')}")
            self._repo.hgit.add(str(self._releases_dir))
            self._repo.hgit.add(str(model_dir))
            self._repo.hgit.commit(
                "-m",
                f"chore: initialize releases/ and model/ from database (version {version_str})"
            )
            click.echo(f"  {utils.Color.green('✓ Initialization committed')}")

            # Create production tag for this version
            click.echo(f"\n{utils.Color.bold('Creating production tag...')}")
            prod_tag = f"v{version_str}"
            self._repo.hgit.create_tag(prod_tag, f"Production release {version_str} (migrated from database)")
            click.echo(f"  {utils.Color.green(f'✓ Created tag {prod_tag}')}")

            # Push if remote exists
            if self._repo.hgit.has_remote():
                click.echo(f"\n{utils.Color.bold('Pushing to origin...')}")
                self._repo.hgit.push()
                self._repo.hgit.push_tag(prod_tag)
                click.echo(f"  {utils.Color.green('✓ Pushed to origin')}")
                click.echo(f"  {utils.Color.green(f'✓ Pushed tag {prod_tag}')}")

            click.echo(f"\n{utils.Color.green('✓ Successfully initialized from database!')}")
            click.echo()

            return True

        except Exception as e:
            # Clean up on error
            if self._releases_dir.exists() and not any(self._releases_dir.iterdir()):
                self._releases_dir.rmdir()
            if model_dir.exists() and not any(model_dir.iterdir()):
                model_dir.rmdir()
            raise ReleaseManagerError(f"Initialization failed: {e}")

    def find_latest_version(self) -> Optional[Version]:
        """
        Find latest version across all release stages.

        Scans releases/ directory for all .txt files and identifies the
        highest version considering stage priority:
        - Production releases (X.Y.Z.txt) have highest priority
        - RC releases (X.Y.Z-rc[N].txt) have second priority
        - Stage releases (X.Y.Z-stage.txt) have third priority
        - Hotfix releases (X.Y.Z-hotfix[N].txt) have fourth priority

        Returns None if no release files exist (first release).

        Version comparison:
        - Base version compared first (1.4.0 > 1.3.9)
        - Stage priority used for same base (1.3.5.txt > 1.3.5-rc2.txt)
        - RC number compared within RC stage (1.3.5-rc2 > 1.3.5-rc1)

        Returns:
            Optional[Version]: Latest version or None if no releases exist

        Raises:
            ReleaseVersionError: If version parsing fails
            ReleaseFileError: If releases/ directory not found

        Examples:
            # With releases/1.3.4.txt, releases/1.3.5-stage.txt
            version = release_mgr.find_latest_version()
            print(version)  # "1.3.5-stage"

            # With releases/1.3.4.txt, releases/1.3.5-rc2.txt
            version = release_mgr.find_latest_version()
            print(version)  # "1.3.5-rc2"

            # No release files
            version = release_mgr.find_latest_version()
            print(version)  # None
        """
        # Check releases/ directory exists
        if not self._releases_dir.exists():
            raise ReleaseFileError(
                f"Releases directory not found: {self._releases_dir}"
            )

        # Get all .txt files in releases/
        release_files = list(self._releases_dir.glob("*.txt"))

        if not release_files:
            return None

        versions = []
        for f in release_files:
            try:
                versions.append(Version(f.stem))
            except InvalidVersion:
                continue

        if not versions:
            return None

        return max(versions)


    def calculate_next_version(
        self,
        current_version: Optional[Version],
        increment_type: str
    ) -> str:
        """
        Calculate next version based on increment type.

        Computes the next semantic version from current version and
        increment type. Handles first release (0.0.1) when no current
        version exists.

        Increment rules:
        - "major": Increment major, reset minor and patch to 0
        - "minor": Keep major, increment minor, reset patch to 0
        - "patch": Keep major and minor, increment patch

        Examples with current version 1.3.5:
        - major → 2.0.0
        - minor → 1.4.0
        - patch → 1.3.6

        First release (current_version is None):
        - Any increment type → 0.0.1

        Args:
            current_version: Current version or None for first release
            increment_type: "major", "minor", or "patch"

        Returns:
            str: Next version string (e.g., "1.4.0", "2.0.0")

        Raises:
            ReleaseVersionError: If increment_type invalid

        Examples:
            # From 1.3.5 to major
            version = Version(1, 3, 5)
            next_ver = release_mgr.calculate_next_version(version, 'major')
            print(next_ver)  # "2.0.0"

            # From 1.3.5 to minor
            next_ver = release_mgr.calculate_next_version(version, 'minor')
            print(next_ver)  # "1.4.0"

            # From 1.3.5 to patch
            next_ver = release_mgr.calculate_next_version(version, 'patch')
            print(next_ver)  # "1.3.6"

            # First release
            next_ver = release_mgr.calculate_next_version(None, 'minor')
            print(next_ver)  # "0.0.1"
        """
        # Validate increment type
        valid_types = ['major', 'minor', 'patch']
        if not increment_type or increment_type not in valid_types:
            raise ReleaseVersionError(
                f"Invalid increment type: '{increment_type}'. "
                f"Must be one of: {', '.join(valid_types)}"
            )

        # Calculate next version based on increment type
        if increment_type == 'major':
            return f"{current_version.major + 1}.0.0"
        elif increment_type == 'minor':
            return f"{current_version.major}.{current_version.minor + 1}.0"
        elif increment_type == 'patch':
            return f"{current_version.major}.{current_version.minor}.{current_version.micro + 1}"

        # Should never reach here due to validation above
        raise ReleaseVersionError(f"Unexpected increment type: {increment_type}")

    def get_next_release_version(self) -> Optional[str]:
        """
        Détermine LA prochaine release à déployer.

        Returns:
            Version string ou None
        """
        production_str = self._get_production_version()

        for level in ['patch', 'minor', 'major']:
            next_version = self.calculate_next_version(Version(production_str), level)

            # Cherche RC ou patches TOML pour cette version
            rc_pattern = f"{next_version}-rc*.txt"
            patches_file = self._releases_dir / f"{next_version}-patches.toml"

            if list(self._releases_dir.glob(rc_pattern)) or patches_file.exists():
                return next_version

        return None

    def _get_label_files(self, version: str, label: str) -> List[str]:
        """
        Liste tous les fichiers <label> pour une version, triés par numéro.

        RC uses hyphen separator (1.3.6-rc1.txt).
        Post-releases use dot separator (1.3.6.post1.txt).
        """
        sep = '.' if label == 'post' else '-'
        pattern = f"{version}{sep}{label}*.txt"
        label_pattern = re.compile(rf'[.-]{label}(\d+)\.txt$')
        files = list(self._releases_dir.glob(pattern))

        return sorted(files, key=lambda f: int(re.search(label_pattern, f.name).group(1)))

    def read_release_patches(self, filename: str) -> List[str]:
        """
        Lit les patch IDs d'un fichier de release.

        Format: patch_id:merge_commit (one per line)

        Ignore:
        - Lignes vides
        - Commentaires (#)
        - Whitespace
        """
        file_path = self._releases_dir / filename

        if not file_path.exists():
            return []

        patch_ids = []
        with open(file_path, 'r', encoding='utf-8') as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith('#'):
                    patch_id = line.split(':')[0]
                    patch_ids.append(patch_id)

        return patch_ids

    def read_release_patches_with_commits(self, filename: str) -> dict:
        """
        Lit les patch IDs et merge_commits d'un fichier de release.

        Format: patch_id:merge_commit (one per line)

        Returns:
            dict: {patch_id: merge_commit}

        Example:
            # File content:
            # 1-premier:ce96282f
            # 2-second:8e10f11b
            patches = read_release_patches_with_commits("0.1.0-rc1.txt")
            # → {"1-premier": "ce96282f", "2-second": "8e10f11b"}
        """
        file_path = self._releases_dir / filename

        if not file_path.exists():
            return {}

        patches = {}
        with open(file_path, 'r', encoding='utf-8') as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith('#'):
                    patch_id, merge_commit = line.split(':', 1)
                    patches[patch_id] = merge_commit

        return patches

    def _apply_release_patches(self, version: str, hotfix=False) -> None:
        """
        Apply all patches for a release version to the database.

        Restores the database from the production baseline (schema.sql +
        data-X.Y.Z.sql), then applies patches in order:
        1. All RC patches (rc1, rc2, etc.)
        2. Stage patches

        For staged patches with merge_commit recorded, checks out each commit
        before applying the patch to ensure the correct Python code context.

        Args:
            version: Release version (e.g., "0.1.0")
            hotfix: If True, skip RC patches (hotfix workflow)

        Raises:
            ReleaseManagerError: If patch application fails
        """
        self._repo.restore_database_from_schema()

        current_branch = self._repo.hgit.branch
        self._apply_patches_for_version(version, hotfix=hotfix)
        self._repo.hgit.checkout(current_branch)

    def _checkout_code(self, commit: str) -> None:
        """Check out commit (detached), for the Python code of a patch.

        A merge commit of before the migration to 2.1 tracks .hop/, which is
        the worktree of ho-state now (#92): checking it out would write the
        old .hop/ over the state, and leaving it would delete those files.
        Such a commit is checked out without .hop/ (a local commit on top of
        it, never pushed)."""
        if self._repo.state_is_shared:
            from half_orm_dev.hop_state import code_commit_without_hop
            tx = self._repo.transaction()
            commit = code_commit_without_hop(
                tx, tx._out('rev-parse', f'{commit}^{{commit}}'),
                f"[HOP] {commit} without .hop/ (ho-state since 2.1)")
        self._repo.hgit.checkout(commit)

    def _apply_patches_for_version(self, version: str, hotfix=False) -> None:
        """
        Apply the RC and staged patches of a single version to the database.

        Unlike _apply_release_patches(), this does not restore the database
        first and does not return to the original branch, so several
        versions in preparation can be chained on the same baseline
        (patch -> minor -> major).

        Args:
            version: Release version (e.g., "0.1.0")
            hotfix: If True, skip RC patches (hotfix workflow)

        Raises:
            ReleaseManagerError: If patch application fails
        """
        # Collect patches already applied from RC files
        applied_patches = set()

        # Apply all RC patches in order (with merge_commit checkout)
        if not hotfix:
            rc_files = self._get_label_files(version, 'rc')
            for rc_file in rc_files:
                rc_patches = self.read_release_patches_with_commits(rc_file.name)
                for patch_id, merge_commit in rc_patches.items():
                    # A candidate lists the patches of the previous ones too:
                    # each is applied once. (Before 2.1, the checkout of the
                    # merge commit below brought back the .hop/releases/ of
                    # then, without the later candidates, which hid it; since
                    # 2.1, #92, .hop/ is ho-state and stays as it is.)
                    if patch_id in applied_patches:
                        continue
                    if merge_commit:
                        self._checkout_code(merge_commit)
                    self._repo.patch_manager.apply_patch_files(patch_id, self._repo.model)
                    applied_patches.add(patch_id)

        # Apply staged patches from TOML file that are NOT already in RC files
        # (patches added after promote_to_rc)
        release_file = ReleaseFile(version, self._releases_dir)
        if release_file.exists():
            # Development: read from TOML
            stage_patches = release_file.get_patches(status="staged")

            # Apply only patches not already applied from RC
            for patch_id in stage_patches:
                if patch_id in applied_patches:
                    continue  # Already applied from RC file

                # First checkout ho-prod to have a clean base
                self._repo.hgit.checkout('ho-prod')

                merge_commit = release_file.get_merge_commit(patch_id)
                if merge_commit:
                    # Checkout the merge commit to have correct Python code
                    self._checkout_code(merge_commit)
                self._repo.patch_manager.apply_patch_files(patch_id, self._repo.model)
        else:
            # Production: read from hotfix snapshot if it exists
            # This handles the case where we're applying a hotfix release
            hotfix_files = self._get_label_files(version, 'post')  # post10 after post9
            if hotfix_files:
                # Apply the latest hotfix
                stage_patches = self.read_release_patches(hotfix_files[-1].name)
            else:
                # No patches to apply
                stage_patches = []

            # For production snapshots (no TOML), apply patches without checkout
            # (merge_commit info not available in .txt files)
            for patch_id in stage_patches:
                if patch_id not in applied_patches:
                    self._repo.patch_manager.apply_patch_files(patch_id, self._repo.model)

    def releases_in_preparation(self) -> List[str]:
        """
        Versions currently in preparation, in ascending order.

        A release is in preparation as long as its X.Y.Z-patches.toml
        exists (it is deleted when the release is promoted to
        production). Several may be chained at once: patch -> minor ->
        major.

        Returns:
            Ordered list of version strings (e.g., ["0.17.1", "0.18.0"])
        """
        versions = []
        for toml_file in self._releases_dir.glob("*-patches.toml"):
            version_str = toml_file.stem.replace('-patches', '')
            try:
                Version(version_str)
            except Exception:
                continue
            versions.append(version_str)
        return sorted(versions, key=Version)

    def restore_to_release(self, version: str) -> None:
        """
        Restore the database to the state of a release in preparation.

        Starts from the production baseline (schema.sql + data-X.Y.Z.sql)
        and replays the validated patches of every release in preparation
        up to and including `version`, in version order - so restoring a
        minor release chained behind a patch release replays both.

        Args:
            version: Release version in preparation (e.g., "0.18.0")

        Raises:
            ReleaseManagerError: If `version` is not in preparation, or if
                patch application fails
        """
        chain = self._release_chain(version)
        if version not in chain:
            in_prep = ", ".join(self.releases_in_preparation()) or "none"
            raise ReleaseManagerError(
                f"Release {version} is not in preparation "
                f"(no {version}-patches.toml). Releases in preparation: {in_prep}"
            )
        self._repo.restore_database_from_schema()
        current_branch = self._repo.hgit.branch
        for chained_version in chain:
            self._apply_patches_for_version(
                chained_version, hotfix=self._is_reopened_production(chained_version))
        self._repo.hgit.checkout(current_branch)

    def _production_base(self) -> Optional[Version]:
        """X.Y.Z of the production version (X.Y.Z or X.Y.Z.postN), or None."""
        try:
            return Version(Version(self._get_production_version()).base_version)
        except (ReleaseFileError, InvalidVersion):
            return None

    def _is_reopened_production(self, version: str) -> bool:
        """Whether `version` is the production version reopened by `release hotfix`."""
        production = self._production_base()
        return production is not None and Version(version) <= production

    def _release_chain(self, version: str) -> List[str]:
        """
        The releases in preparation replayed, after production, to rebuild
        release `version` (#73): every one up to `version`, in version order
        (patch, then minor, then major).

        The production version reopened by `release hotfix` is not in
        production yet: it is in no other release's chain, and its own
        chain is itself.
        """
        if self._is_reopened_production(version):
            return [version] if version in self.releases_in_preparation() else []
        target = Version(version)
        return [
            v for v in self.releases_in_preparation()
            if Version(v) <= target and not self._is_reopened_production(v)
        ]

    def release_of_patch(self, patch_id: str) -> Optional[str]:
        """The release in preparation whose patches file lists `patch_id`, or None."""
        for version in self.releases_in_preparation():
            if patch_id in ReleaseFile(version, self._releases_dir).get_patches():
                return version
        return None

    def get_release_context_patches(self, version: str) -> List[Tuple[str, str]]:
        """
        The validated patches replayed, after production, to rebuild release
        `version` (#73): for each release of its chain (_release_chain), the
        patches of its candidates (X.Y.Z-rcN.txt) then its staged patches,
        each patch once, in order.

        Returns:
            [(patch_id, release version), ...]
        """
        context = {}
        for chained_version in self._release_chain(version):
            if not self._is_reopened_production(chained_version):
                for rc_file in self._get_label_files(chained_version, 'rc'):
                    for patch_id in self.read_release_patches(rc_file):
                        context.setdefault(patch_id, chained_version)
            release_file = ReleaseFile(chained_version, self._releases_dir)
            if release_file.exists():
                for patch_id in release_file.get_patches(status="staged"):
                    context.setdefault(patch_id, chained_version)
        return list(context.items())

    def _collect_all_version_patches(self, version: str) -> List[str]:
        """
        Collect all patches for a version including hotfixes.

        Returns patches from:
        1. Base release (X.Y.Z.txt)
        2. All hotfixes in order (X.Y.Z-hotfix1.txt, X.Y.Z-hotfix2.txt, ...)

        Args:
            version: Base version string (e.g., "1.2.0")

        Returns:
            List of all patch IDs in application order

        Examples:
            # With 1.2.0.txt containing [a, b] and 1.2.0-hotfix1.txt containing [c]
            patches = mgr._collect_all_version_patches("1.2.0")
            # Returns: ["a", "b", "c"]
        """
        all_patches = []

        # 1. Base release patches
        base_file = f"{version}.txt"
        all_patches.extend(self.read_release_patches(base_file))

        # 2. Hotfix patches in order
        hotfix_files = self._get_label_files(version, 'post')  # post10 after post9
        for hotfix_file in hotfix_files:
            all_patches.extend(self.read_release_patches(hotfix_file.name))

        return all_patches

    def get_all_release_context_patches(self) -> List[str]:
        """
        Get all validated patches for the next release context.

        Sequential application of incremental RCs + staged patches from TOML.
        - rc1: initial patches (e.g., 123, 456, 789)
        - rc2: new patches (e.g., 999)
        - rc3: new patches (e.g., 888, 777)
        - TOML: only "staged" patches (validated via patch merge)

        "candidate" patches are NOT included because they have not passed
        the validation process (tests) that occurs during patch merge.
        Only "staged" patches are guaranteed to have passed tests.

        The current patch is applied separately by apply_patch_complete_workflow.

        Note: A future "release apply" command could allow applying all patches
        (candidates + staged) in a temporary branch for integration testing.

        Returns:
            Ordered list of validated patch IDs (RC + staged)

        Examples:
            # Production: 1.3.5
            # 1.3.6-rc1.txt: 123, 456, 789
            # 1.3.6-rc2.txt: 999
            # 1.3.6-patches.toml: {"234": "candidate", "567": "staged"}

            patches = mgr.get_all_release_context_patches()
            # → ["123", "456", "789", "999", "567"]
            # Note: "234" (candidate) is not included - not yet validated

            # For apply-patch on patch 234:
            # 1. Restore DB (1.3.5)
            # 2. Apply 123, 456, 789 (rc1)
            # 3. Apply 999 (rc2)
            # 4. Apply 567 (staged from TOML)
            # 5. Apply 234 (current patch, applied separately)
        """
        next_version = self.get_next_release_version()

        if not next_version:
            return []

        all_patches = []

        # 1. Apply all RCs in order (incremental)
        rc_files = self._get_label_files(next_version, 'rc')
        for rc_file in rc_files:
            patches = self.read_release_patches(rc_file)
            all_patches.extend(patches)

        # 2. Apply only "staged" patches from TOML
        # "candidate" patches are excluded because they have not yet passed
        # the validation process (tests) that occurs during patch merge
        # Current patch is applied separately by apply_patch_complete_workflow
        release_file = ReleaseFile(next_version, self._releases_dir)
        if release_file.exists():
            staged_patches = release_file.get_patches(status="staged")
            all_patches.extend(staged_patches)

        # Each X.Y.Z-rcN.txt lists every patch staged when it was made, and
        # they stay staged in the TOML: each patch once, in order (#69).
        return list(dict.fromkeys(all_patches))


    def _detect_target_stage_file(self, to_version: Optional[str] = None) -> Tuple[str, str]:
        """
        Detect target patches file (auto-detect or explicit).

        Logic:
        - If to_version provided: validate it exists
        - If no to_version: auto-detect (error if 0 or multiple in development)

        Args:
            to_version: Optional explicit version (e.g., "1.3.6")

        Returns:
            Tuple of (version, filename)
            Example: ("1.3.6", "1.3.6-patches.toml")

        Raises:
            ReleaseManagerError:
                - No development release found (need release create first)
                - Multiple releases without explicit version
                - Specified release doesn't exist

        Examples:
            # Auto-detect (one release exists)
            version, filename = self._detect_target_stage_file()
            # Returns: ("1.3.6", "1.3.6-patches.toml")

            # Explicit version
            version, filename = self._detect_target_stage_file("1.4.0")
            # Returns: ("1.4.0", "1.4.0-patches.toml")

            # Error cases
            # No release: "No development release found. Run 'release create' first."
            # Multiple releases: "Multiple releases found. Use --to-version."
            # Invalid: "Release 1.9.9 not found"
        """
        # Find all TOML patches files (development releases)
        patches_files = list(self._releases_dir.glob("*-patches.toml"))

        # Multiple releases: require explicit version
        if len(patches_files) > 1 and not to_version:
            versions = sorted([f.stem.replace('-patches', '') for f in patches_files])
            err_msg = "\n".join([f"Multiple development releases found: {', '.join(versions)}",
                f"Specify target version:",
                f"  half_orm dev promote-to rc --to-version=<version>"])
            raise ReleaseManagerError(err_msg)

        # If explicit version provided
        if to_version:
            patches_file = self._releases_dir / f"{to_version}-patches.toml"

            if not patches_file.exists():
                raise ReleaseManagerError(
                    f"Development release {to_version} not found.\n"
                    f"Available releases: {[f.stem.replace('-patches', '') for f in patches_files]}"
                )

            return (to_version, f"{to_version}-patches.toml")

        # Auto-detect
        if len(patches_files) == 0:
            raise ReleaseManagerError(
                "No development release found.\n"
                "Run 'half_orm dev release create <level>' first."
            )

        if len(patches_files) > 1:
            versions = [f.stem.replace('-patches', '') for f in patches_files]
            raise ReleaseManagerError(
                f"Multiple development releases found: {versions}\n"
                f"Use --to-version to specify target release."
            )

        # Single patches file
        patches_file = patches_files[0]
        version = patches_file.stem.replace('-patches', '')

        return (version, patches_file.name)

    def _run_validation_tests(self) -> None:
        """
        Run pytest tests on current branch for validation.

        Executes pytest in tests/ directory and checks return code.
        Used to validate patch integration on temporary branch before
        committing to ho-prod.

        Prerequisite: Must be on temp validation branch with patch
        applied and code generated.

        Raises:
            ReleaseManagerError: If tests fail (non-zero exit code)
                Error message includes pytest output for debugging

        Examples:
            # On temp-valid-1.3.6 after applying patches
            try:
                self._run_validation_tests()
                print("✅ All tests passed")
            except ReleaseManagerError as e:
                print(f"❌ Tests failed:\n{e}")
                # Cleanup and exit
        """
        try:
            result = subprocess.run(
                ["pytest", "tests/"],
                cwd=str(self._repo.base_dir),
                capture_output=True,
                text=True
            )

            if result.returncode != 0:
                raise ReleaseManagerError(
                    f"Tests failed for patch integration:\n"
                    f"{result.stdout}\n"
                    f"{result.stderr}"
                )

        except FileNotFoundError:
            raise ReleaseManagerError(
                "pytest not found. Install pytest to run validation tests."
            )
        except subprocess.TimeoutExpired:
            raise ReleaseManagerError(
                "Tests timed out. Check for hanging tests."
            )
        except Exception as e:
            raise ReleaseManagerError(
                f"Failed to run tests: {e}"
            )



    def _apply_patch_change_to_stage_file(
        self,
        stage_file: str,
        patch_id: str
    ) -> None:
        """
        Add patch ID to stage release file (append to end).

        Appends patch_id as new line at end of releases/{stage_file}.
        Creates file if it doesn't exist (should not happen in normal flow).

        Does NOT commit - caller is responsible for staging and committing.

        Args:
            stage_file: Stage filename (e.g., "1.3.6-stage.txt")
            patch_id: Patch identifier to add (e.g., "456-user-auth")

        Raises:
            ReleaseManagerError: If file write fails

        Examples:
            # Add patch to stage file
            self._apply_patch_change_to_stage_file("1.3.6-stage.txt", "456-user-auth")

            # File content before:
            # 123-initial
            # 789-security

            # File content after:
            # 123-initial
            # 789-security
            # 456-user-auth

            # Caller must then:
            # self._repo.hgit.add("releases/1.3.6-stage.txt")
            # self._repo.hgit.commit("-m", "Add 456-user-auth to release")
        """
        stage_path = self._releases_dir / stage_file

        try:
            # Append patch to file (create if doesn't exist)
            with open(stage_path, 'a', encoding='utf-8') as f:
                f.write(f"{patch_id}\n")

        except Exception as e:
            raise ReleaseManagerError(
                f"Failed to update stage file {stage_file}: {e}"
            )

    def _ensure_patch_branch_synced(self, patch_id: str) -> dict:
        """
        Ensure patch branch is synced with ho-prod before integration.

        Automatically syncs patch branch by merging ho-prod INTO the patch branch.
        This ensures the patch branch has all latest changes from ho-prod before
        being integrated back into the release.

        Direction: ho-prod → ho-patch/{patch_id}
                (update patch branch with latest production changes)

        Simple merge strategy: ho-prod is merged INTO the patch branch using
        standard git merge. No fast-forward or rebase needed since full commit
        history is preserved during promote_to (no squash).

        Sync Strategy:
            1. Check if already synced → return immediately
            2. Merge ho-prod into patch branch (standard merge)
            3. If merge conflicts, block for manual resolution

        This simple approach is appropriate because:
        - Full history is preserved at promote_to (no squash)
        - Merge commits in patch branches are acceptable
        - Individual commit history matters for traceability

        Args:
            patch_id: Patch identifier (e.g., "456-user-auth")

        Returns:
            dict: Sync result with keys:
                - 'strategy': Strategy used for sync
                    * "already-synced": No action needed
                    * "fast-forward": Clean fast-forward merge
                    * "rebase": Linear history via rebase
                    * "merge": Safe merge with merge commit
                - 'branch_name': Full branch name (e.g., "ho-patch/456-user-auth")

        Raises:
            ReleaseManagerError: If automatic sync fails due to conflicts
                requiring manual resolution. Error message includes specific
                instructions for manual conflict resolution.

        Examples:
            # Already synced
            result = self._ensure_patch_branch_synced("456-user-auth")
            # Returns: {'strategy': 'already-synced', 'branch_name': 'ho-patch/456-user-auth'}

            # Behind - fast-forward successful
            result = self._ensure_patch_branch_synced("789-security")
            # Returns: {'strategy': 'fast-forward', 'branch_name': 'ho-patch/789-security'}

            # Diverged - rebase successful
            result = self._ensure_patch_branch_synced("234-reports")
            # Returns: {'strategy': 'rebase', 'branch_name': 'ho-patch/234-reports'}

            # Conflicts require manual resolution
            try:
                result = self._ensure_patch_branch_synced("999-bugfix")
            except ReleaseManagerError as e:
                # Error with manual resolution instructions
                pass

        Side Effects:
            - Checks out patch branch temporarily
            - May create commits (merge) or rewrite history (rebase)
            - Pushes changes to remote (may require force push for rebase)
            - Returns to original branch after sync

        Notes:
            - Fast-forward is preferred (cleanest, no extra commits)
            - Rebase is acceptable for ephemeral ho-patch/* branches
            - Merge is fallback when rebase has conflicts
            - Manual resolution required only for unresolvable conflicts
            - Non-blocking: continues workflow after successful sync
        """
        branch_name = f"ho-patch/{patch_id}"

        # 1. Check if already synced
        is_synced, status = self._repo.hgit.is_branch_synced(branch_name)

        if is_synced:
            return {
                'strategy': 'already-synced',
                'branch_name': branch_name
            }

        # 2. Save current branch to return to later
        current_branch = self._repo.hgit.branch

        try:
            # 3. Checkout patch branch
            self._repo.hgit.checkout(branch_name)

            # 4. Merge ho-prod into patch branch (standard merge)
            try:
                self._repo.hgit.merge("ho-prod")

                # 5. Push changes to remote
                self._repo.hgit.push()

                # Success - return merge strategy
                return {
                    'strategy': 'merge',
                    'branch_name': branch_name
                }

            except GitCommandError as e:
                # Merge conflicts - manual resolution required
                raise ReleaseManagerError(
                    f"Branch {branch_name} has conflicts with ho-prod.\n"
                    f"Manual resolution required:\n\n"
                    f"  git checkout {branch_name}\n"
                    f"  git merge ho-prod\n"
                    f"  # Resolve conflicts in your editor\n"
                    f"  git add .\n"
                    f"  git commit\n"
                    f"  git push\n\n"
                    f"Then retry: git checkout ho-patch/{patch_id} && half_orm dev patch merge\n\n"
                    f"Git error: {e}"
                )

        finally:
            # 6. Always return to original branch (best effort)
            try:
                self._repo.hgit.checkout(current_branch)
            except GitCommandError:
                # Best effort - don't fail if checkout back fails
                pass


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
                patches = self.read_release_patches(f"{version}.txt")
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
        patches = self.read_release_patches(release_file)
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
            applied = set(self.read_release_patches(f"{current}.txt"))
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

    # ========================================================================
    # NEW INTEGRATION WORKFLOW WITH RELEASE BRANCHES
    # ========================================================================

    def _calculate_next_version(self, level: str) -> str:
        """
        Calculate the next version number based on increment level.

        Args:
            level: Version increment level ('major', 'minor', or 'patch')

        Returns:
            Next version number (e.g., "0.1.0")

        Raises:
            ReleaseManagerError: If level is invalid

        Examples:
            # Current prod: 0.0.5
            _calculate_next_version("patch")  # → "0.0.6"
            _calculate_next_version("minor")  # → "0.1.0"
            _calculate_next_version("major")  # → "1.0.0"
        """
        # Get current production version
        try:
            current_version = self._get_current_production_version()
        except Exception as e:
            # No production version yet, start at 0.0.0
            current_version = "0.0.0"

        # Parse version
        parts = current_version.split('.')
        if len(parts) != 3:
            raise ReleaseManagerError(f"Invalid version format: {current_version}")

        major, minor, patch = map(int, parts)

        # Increment based on level
        if level == 'major':
            major += 1
            minor = 0
            patch = 0
        elif level == 'minor':
            minor += 1
            patch = 0
        elif level == 'patch':
            patch += 1
        else:
            raise ReleaseManagerError(
                f"Invalid version level: {level}. Must be 'major', 'minor', or 'patch'"
            )

        return f"{major}.{minor}.{patch}"

    def _get_current_production_version(self) -> str:
        """
        Get the current production version from tags.

        Returns:
            Current production version (e.g., "0.0.5")

        Raises:
            ReleaseManagerError: If no production version found
        """
        # Fetch tags from remote to ensure we have the latest
        try:
            self._repo.hgit.fetch_from_origin()
        except GitCommandError as e:
            # If fetch fails, continue with local tags
            print(f"⚠️  Warning: Failed to fetch tags from origin: {e}")

        # Get all production tags (X.Y.Z format, no -rc suffix)
        tags = self._repo.hgit.list_tags()
        version_tags = []

        for tag in tags:
            # Match vX.Y.Z pattern (with v prefix, no -rc suffix)
            if tag.startswith('v') and tag.count('.') == 2 and '-rc' not in tag:
                try:
                    # Remove 'v' prefix and validate
                    version = tag[1:]  # Remove 'v'
                    parts = version.split('.')
                    # Validate it's numeric
                    int(parts[0])
                    int(parts[1])
                    int(parts[2])
                    version_tags.append(version)  # Store without 'v' prefix
                except (ValueError, IndexError):
                    continue

        if not version_tags:
            raise ReleaseManagerError("No production version found")

        # Sort versions and return the latest
        def version_key(v):
            parts = v.split('.')
            return (int(parts[0]), int(parts[1]), int(parts[2]))

        version_tags.sort(key=version_key, reverse=True)
        return version_tags[0]

    @with_dynamic_branch_lock(lambda self, level: "ho-prod", sync_hop=False)
    def create_release(self, level: str) -> dict:
        """
        Create a new release with integration branch.

        Creates a release branch (ho-release/{version}) where patches will be
        merged. This allows patches to see each other's changes and supports
        dependencies between patches.

        Workflow:
        0. Check for legacy project migration (auto-initialize if needed)
        1. Calculate next version based on level (major/minor/patch)
        2. Build, off the working tree, the commit of ho-prod that adds the
           empty release file .hop/releases/{version}-patches.toml, and the
           .hop/ sync commits of the other active branches
        3. Publish them in one atomic push with leases, the release branch
           ho-release/{version} created from the new ho-prod (#87)
        4. Switch to the release branch

        Args:
            level: Version increment level ('major', 'minor', or 'patch')

        Returns:
            dict with keys:
                - version: The new version number
                - branch: The release branch name
                - stage_file: Path to stage file

        Raises:
            ReleaseManagerError: If release creation fails

        Examples:
            result = rel_mgr.create_release("minor")
            # → version: "0.1.0"
            # → branch: "ho-release/0.1.0"
            # → Creates empty 0.1.0-candidates.txt
            # → Creates empty 0.1.0-stage.txt
            # → Switches to ho-release/0.1.0
        """
        # 0. Check for legacy project migration
        self._check_and_init_from_database()

        # Calculate next version
        version = self._calculate_next_version(level)
        release_branch = f"ho-release/{version}"

        # The version only depends on production: a level that already has
        # its release in preparation would get the same version, and
        # create_empty() would wipe that release's patches. Refuse before
        # changing anything.
        self._ensure_release_not_in_preparation(level, version, release_branch)

        # One atomic push (#87): ho-prod with the new release file, the
        # release branch created from it, and the .hop/ of ho-prod on every
        # active branch. Built off the working tree: nothing changes, here
        # or on the origin, until the origin has accepted all of it.
        from half_orm_dev.git_transaction import GitTransactionError, LocalUpdateError
        release_file = ReleaseFile(version, self._releases_dir)
        path = os.path.relpath(release_file.file_path, self._repo.base_dir)
        try:
            tx = self._repo.transaction()
            prod = tx.local_sha('ho-prod')
            if self._repo.state_is_shared:
                # 2.1 (#92): the release file goes to ho-state; the release
                # branch is ho-prod as it is.
                release_file.create_empty()
                tx.create(release_branch, prod)
                try:
                    self._repo.hop_state.add_to(tx, f"release create {version}")
                    tx.publish(end_on=release_branch)
                except GitTransactionError:
                    self._repo.hop_state.refresh()
                    raise
                return {'version': version, 'branch': release_branch, 'patches_file': path}
            new_prod = tx.commit(
                prod, f"[HOP] Create release %{version} branch and patches file",
                {path: tx.blob(ReleaseFile.empty_content())})
            tx.update('ho-prod', new_prod)
            tx.create(release_branch, new_prod)
            self._repo.add_hop_sync(tx, 'ho-prod', new_prod, f"new release {version}")
            tx.publish(end_on=release_branch)
        except LocalUpdateError as e:
            # The release is published: nothing to roll back. .hop/ follows
            # what this clone knows of the origin, so that nothing is published again.
            if self._repo.state_is_shared:
                self._repo.hop_state.refresh()
            click.echo(f"⚠️  Warning: {e}")
        except GitTransactionError as e:
            raise ReleaseManagerError(f"Release {version} not created: {e}") from e

        return {
            'version': version,
            'branch': release_branch,
            'patches_file': path
        }


    def _ensure_release_not_in_preparation(
        self, level: str, version: str, release_branch: str
    ) -> None:
        """
        Refuse to create a release that is already in preparation.

        The next version of a level is computed from the production version
        only, so creating the same level twice gives the same version. The
        release exists if its patches file or its branch (local or on
        origin) does.

        Raises:
            ReleaseManagerError: If release X.Y.Z is already in preparation
        """
        release_file = ReleaseFile(version, self._releases_dir)
        found = []
        if release_file.file_path.exists():
            found.append(f".hop/releases/{version}-patches.toml")
        if self._repo.hgit.branch_exists(release_branch):
            found.append(release_branch)
        if f"origin/{release_branch}" in self._repo.hgit.get_remote_branches():
            found.append(f"origin/{release_branch}")
        if found:
            raise ReleaseManagerError(
                f"Release {version} is already in preparation "
                f"({', '.join(found)}): there is one release per level, and "
                f"the next {level} release is {version} until it is promoted.\n"
                f"Add patches to it: half_orm dev patch create <patch_id> "
                f"--release {version}"
            )

    def _detect_version_to_promote(self, target: str) -> str:
        """
        Detect which version to promote.

        rc, prod: the smallest release in preparation (sequential promotion).
        The production version X.Y.Z, reopened by `release hotfix`, is not
        one of them: only `promote hotfix` promotes it.
        hotfix: that reopened production version.

        Args:
            target: 'rc', 'prod' or 'hotfix'

        Returns:
            Version string (e.g., "0.1.0")

        Raises:
            ReleaseManagerError: If no release found to promote
        """
        try:
            production = Version(self._get_production_version()).base_version
        except (ReleaseFileError, InvalidVersion):
            production = None

        if target == 'hotfix':
            if production and (self._releases_dir / f"{production}-patches.toml").exists():
                return production
            raise ReleaseManagerError(
                "No hotfix in progress. Reopen the production version with: "
                "half_orm dev release hotfix"
            )

        versions = []
        for path in self._releases_dir.glob("*-patches.toml"):
            version_str = path.name[:-len('-patches.toml')]
            try:
                versions.append((Version(version_str), version_str))
            except InvalidVersion:
                continue
        if production:
            versions = [(v, s) for v, s in versions if v > Version(production)]
        if not versions:
            raise ReleaseManagerError(
                "No stage release found. "
                "Create a stage release first with: half_orm dev release create <level>"
            )
        return min(versions)[1]

    def _promote(self, target: Literal['rc', 'prod', 'hotfix']) -> dict:
        """
        Unified promotion method for RC, production and hotfix releases.

        Ensures all active branches are synced, then orchestrates the full
        promotion workflow through focused helper methods. A hotfix is a
        production release (X.Y.Z.postN of the production version X.Y.Z,
        reopened by `release hotfix`): it follows the prod workflow.

        Args:
            target: 'rc', 'prod' or 'hotfix'

        Returns:
            dict with promotion results

        Raises:
            ReleaseManagerError: If promotion fails
        """
        self._repo.check_and_update(silent=False)

        is_prod = target in ('prod', 'hotfix')
        version, release_file, release_branch, temp_branch = self._promote_setup(target, is_prod)
        detached = self._promote_handle_candidates(version, release_file, release_branch, target)
        rc_number, tag, tag_message, commit_msg, prod_version = self._promote_build_tag(
            version, target)

        original_branch = self._repo.hgit.branch
        _schema_sql = Path(self._repo.model_dir) / 'schema.sql'
        original_schema_link = os.readlink(str(_schema_sql)) if _schema_sql.is_symlink() else None

        try:
            self._promote_validate(version, temp_branch, rc_number, target, prod_version)

            merged_releases = []
            if is_prod:
                self._promote_execute_prod(
                    version, prod_version, release_branch, temp_branch, commit_msg, release_file)
                # Before anything is pushed (#72): a conflict rolls back.
                merged_releases = self._merge_prod_into_releases_in_preparation(
                    release_branch, prod_version)
            else:
                self._promote_execute_rc(version, rc_number, release_branch, temp_branch, commit_msg, release_file)

            return self._promote_finalize(
                version, tag, tag_message, target, is_prod, release_branch, detached,
                merged_releases, prod_version
            )

        except Exception as e:
            self._promote_rollback(
                original_branch, release_branch, temp_branch, _schema_sql, original_schema_link
            )
            if isinstance(e, ReleaseManagerError):
                raise
            raise ReleaseManagerError(f"Failed to promote to {target}: {e}") from e

    def _promote_setup(
        self, target: str, is_prod: bool
    ) -> tuple:
        """Detect version, validate release file, compute branch names."""
        version = self._detect_version_to_promote(target)
        release_file = ReleaseFile(version, self._releases_dir)
        if not release_file.exists():
            raise ReleaseManagerError(f"Release {version} not found (no patches file)")
        return version, release_file, f"ho-release/{version}", f"ho-promote/{version}-{target}"

    def _promote_handle_candidates(
        self, version: str, release_file, release_branch: str, target: str
    ) -> list:
        """For prod: detach the candidate patches, once the user agrees.
        For hotfix: refuse them (an urgent fix ships what it was opened for).

        A release goes to production with its staged patches only. Each
        candidate is detached from its own branch (cf. `patch detach` and
        PatchManager.detach_patch): out of the TOML, its directory moved to
        Patches/detached/, its branch kept as ho-detached/<id>.
        `release attach-patch` attaches it to a later release.

        Each detachment is committed and pushed on its own, before the
        promotion: if the promotion fails afterwards, the patches stay
        detached, which is a consistent state.

        Returns:
            The detached patch IDs.

        Raises:
            ReleaseManagerError: If the user declines.
        """
        if target == 'rc':
            return []
        candidates = release_file.get_patches(status="candidate")
        if not candidates:
            return []
        if target == 'hotfix':
            raise ReleaseManagerError(
                f"Cannot promote hotfix: {len(candidates)} candidate patch(es) remain:\n"
                f"  • " + "\n  • ".join(candidates) + "\n\n"
                f"Actions required:\n"
                f"  1. Merge patches: git checkout ho-patch/<patch_id> && half_orm dev patch merge\n"
                f"  2. OR detach them: half_orm dev patch detach <patch_id>"
            )

        self._prompt_candidate_detach(version, candidates)
        # From each patch branch, as `patch detach` does: the patch's
        # directory, with its work, is the one moved to Patches/detached/
        # and propagated to the other active branches.
        for patch_id in candidates:
            self._repo.hgit.checkout(f"ho-patch/{patch_id}")
            # The promotion holds the ho-prod lock already: the unlocked form.
            self._repo.patch_manager._detach_patch(patch_id)
            print(f"  {utils.Color.green('✓')} Detached {patch_id}")
        self._repo.hgit.checkout(release_branch)
        return candidates

    def _promote_build_tag(self, version: str, target: str) -> tuple:
        """Compute tag name, message, commit message and the version going to production.

        Returns:
            (rc_number, tag, tag_message, commit_msg, prod_version): prod_version
            is X.Y.Z for prod, X.Y.Z.postN for a hotfix, None for an RC.
        """
        rc_number = None
        if target == 'prod':
            prod_version = version
            tag_message = f"Production release %{version}"
            commit_msg = f"[HOP] Promote release %{version} to production"
        elif target == 'hotfix':
            post_num = self._get_latest_label_number(version, 'post')
            prod_version = f"{version}.post{post_num}"
            tag_message = f"Hotfix release %{prod_version}"
            commit_msg = f"[HOP] Promote hotfix %{prod_version} to production"
        else:
            rc_number = self._get_latest_label_number(version, 'rc')
            prod_version = None
            tag_message = f"Release Candidate %{version}"
            commit_msg = f"[HOP] Promote release %{version} to RC {rc_number}"
        tag = f"v{prod_version}" if prod_version else f"v{version}-rc{rc_number}"
        return rc_number, tag, tag_message, commit_msg, prod_version

    def _promote_validate(
        self, version: str, temp_branch: str, rc_number, target: str, prod_version
    ) -> None:
        """Create temp branch, apply patches to DB, register version (common to all targets).

        A hotfix replays its own patches only, on the production schema: the
        RCs of X.Y.Z are already in production.
        """
        release_branch = f"ho-release/{version}"
        print(f"  Creating temporary branch {temp_branch}...")
        self._repo.hgit.checkout(release_branch)
        self._repo.hgit.checkout("-b", temp_branch)

        self._apply_release_patches(version, hotfix=(target == 'hotfix'))

        major, minor, patch_num = map(int, version.split('.'))
        if target == 'prod':
            self._repo.database.register_release(major, minor, patch_num)
        elif target == 'hotfix':
            self._repo.database.register_release(
                major, minor, patch_num,
                pre_release='post', pre_release_num=prod_version.rsplit('.post', 1)[1])
        else:
            self._repo.database.register_release(
                major, minor, patch_num, pre_release='rc', pre_release_num=str(rc_number)
            )

    def _promote_execute_prod(
        self, version: str, prod_version: str, release_branch: str, temp_branch: str,
        commit_msg: str, release_file
    ) -> None:
        """
        Prod and hotfix execution: discard temp branch, merge into ho-prod,
        generate schema/snapshot of prod_version (X.Y.Z, or X.Y.Z.postN for
        a hotfix), commit.
        """
        model_dir = Path(self._repo.model_dir)

        print(f"  Validation complete. Discarding {temp_branch}...")
        self._repo.hgit.checkout(release_branch)
        self._repo.hgit.delete_local_branch(temp_branch)

        # Merge release into ho-prod without committing yet.
        # Using --no-commit avoids a modify/delete conflict on the TOML:
        # the TOML was seeded on ho-prod by create_release (making it part
        # of the common ancestor), then updated on both branches differently.
        # By merging first (TOML still present on ho-release), then applying
        # snapshot changes (which delete the TOML), we commit everything as
        # a single merge commit with no conflict.
        self._repo.hgit.checkout("ho-prod")
        try:
            self._repo.hgit.merge(release_branch, no_commit=True)
        except GitCommandError:
            # Conflicts the release branch settles, so we take --theirs:
            # - ho_baseclasses.py is auto-generated and may conflict when the
            #   file was introduced by a half_orm_dev migration AFTER the
            #   release branch was cut (CONFLICT add/add). The release branch
            #   always holds the correct post-patch version.
            # - The release TOML: ho-prod's copy is stale when a sync commit
            #   was refused on it (its hook blocks commits without the lock,
            #   e.g. the sync of `patch detach`), so it may still list
            #   detached patches. The release branch's copy is the truth, the
            #   staged patches are read from it below, and the snapshot
            #   deletes it.
            git_repo = self._repo.hgit._HGit__git_repo
            conflicted = git_repo.git.diff('--name-only', '--diff-filter=U').splitlines()
            auto_generated = {
                f'{self._repo.name}/ho_baseclasses.py',
                f'.hop/releases/{version}-patches.toml',
            }
            unexpected = set(conflicted) - auto_generated
            if unexpected:
                raise ReleaseManagerError(
                    "Merge conflict(s) in non-auto-generated file(s): "
                    + ', '.join(sorted(unexpected))
                )
            if not conflicted:
                raise
            for path in conflicted:
                git_repo.git.checkout('--theirs', path)
                git_repo.git.add(path)
            click.echo(
                f"  ℹ Resolved conflict in {', '.join(conflicted)} "
                f"(took release branch version)"
            )

        # _generate_schema_sql dumps data as well as structure, so any
        # reference/system data the staged patches inserted (idempotent
        # DML, no separate bootstrap step) is captured here automatically.
        self._repo.database._generate_schema_sql(prod_version, model_dir)
        staged_patches = release_file.get_patches(status="staged")
        self._create_prod_snapshot(prod_version, staged_patches, version)

        self._repo.hgit.add(".")
        self._repo.hgit.commit("-m", commit_msg)

    def _promote_execute_rc(
        self, version: str, rc_number: int, release_branch: str,
        temp_branch: str, commit_msg: str, release_file
    ) -> None:
        """RC-specific execution: create RC snapshot, commit, merge into release branch."""
        staged_patches = release_file.get_patches(status="staged")
        self._create_rc_snapshot(version, rc_number, staged_patches, release_file)

        self._repo.hgit.add(".")
        self._repo.hgit.commit("-m", commit_msg)
        self._repo.hgit.checkout(release_branch)
        self._repo.hgit.merge(temp_branch, message=commit_msg)

    def _promote_finalize(
        self, version: str, tag: str, tag_message: str, target: str, is_prod: bool,
        release_branch: str, detached: list, merged_releases: list = None,
        prod_version: str = None
    ) -> dict:
        """Push/sync, tag, cleanup branches, build result."""
        current_branch = self._repo.hgit.branch
        self._repo.hgit.push_branch(current_branch)
        # The releases in preparation, ho-prod merged into them (#72).
        label = 'hotfix' if target == 'hotfix' else 'production'
        for branch in merged_releases or []:
            self._repo.hgit.push_branch(branch)
            click.echo(f"  ✓ Merged {label} {prod_version} into {branch}")
        self._repo.sync_hop_to_active_branches(reason=f"promote {version} to {target}")

        self._repo.hgit.create_tag(tag, tag_message)
        self._repo.hgit.push_tag(tag)

        if not is_prod:
            self._repo.hgit.delete_local_branch(f"ho-promote/{version}-{target}")

        deleted_branches = []
        if is_prod:
            deleted_branches = self._cleanup_release_branch(
                release_branch, self._releases_dir / f"{prod_version}.txt")

        if is_prod:
            # Create immutable production branch and push to remote so production
            # servers can checkout it without any git write access.
            prod_branch = f"ho-prod-{prod_version}"
            self._repo.hgit.create_branch_from_tag(prod_branch, tag)
            self._repo.hgit.push_branch(prod_branch)
            click.echo(f"  ✓ Created production branch {prod_branch}")

            # Remove old ho-prod-* branches beyond retention window.
            self._cleanup_old_prod_branches(prod_version)

        result = {'version': version, 'tag': tag, 'target': target}
        if is_prod:
            result['deleted_branches'] = deleted_branches
            result['merged_releases'] = list(merged_releases or [])
            result['prod_branch'] = f"ho-prod-{prod_version}"
            if target == 'hotfix':
                result['hotfix_tag'] = tag
                result['branch'] = release_branch
            result['detached_patches'] = detached
            # Lock migration revert: delete all ho-migration/* tags so that
            # revert_migration() is no longer possible after going to production.
            for t in list(self._repo.hgit._HGit__git_repo.tags):
                if t.name.startswith('ho-migration/'):
                    self._repo.hgit.delete_local_tag(t.name)
                    try:
                        self._repo.hgit.delete_remote_tag(t.name)
                    except Exception:
                        pass
        else:
            result['branch'] = release_branch
        return result

    def _cleanup_old_prod_branches(self, current_version: str, retention: int = 3) -> list:
        """Remove ho-prod-* branches beyond the retention window.

        Keeps the last `retention` versions (including current_version).
        Called at promote-prod time so production servers get a clean slate
        on the next fetch --prune. The local copies older than the window
        go too: left behind, `check` would report them as stale after
        every promotion (#63).
        """
        def prod_versions(names):
            versions = {}
            for name in names:
                if name.startswith('ho-prod-'):
                    try:
                        versions[name] = Version(name[len('ho-prod-'):])
                    except InvalidVersion:
                        pass
            return versions

        hgit = self._repo.hgit
        remote = prod_versions(rb.replace('origin/', '') for rb in hgit.get_remote_branches())
        if len(remote) < retention:
            return []
        oldest_kept = sorted(remote.values())[-retention]
        local = prod_versions(hgit.get_local_branches(pattern='ho-prod-*'))
        prod_branches = sorted((v, n) for n, v in {**local, **remote}.items() if v < oldest_kept)
        deleted = []
        for _, branch_name in prod_branches:
            try:
                if branch_name in remote:
                    hgit.delete_remote_branch(branch_name)
                if branch_name in local:
                    hgit.delete_branch(branch_name, force=True)
                deleted.append(branch_name)
                click.echo(f"  ✓ Removed old production branch {branch_name}")
            except Exception as e:
                print(f"  ⚠ Failed to delete {branch_name}: {e}", file=sys.stderr)
        return deleted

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

    def _merge_prod_into_releases_in_preparation(self, promoted: str, prod_version: str) -> list:
        """
        Merge ho-prod into the branch of every other release in preparation
        (#72), locally: the caller pushes them after ho-prod.

        A release promoted to production (or a hotfix) is the new starting
        point of the releases in preparation: its code, not only its .hop/,
        must reach their branches. Only half_orm_dev commits on them, so the
        promotion does it, under the lock it holds.

        Args:
            promoted: the branch just promoted (ho-release/X.Y.Z), left out.
            prod_version: the version ho-prod now holds (X.Y.Z or X.Y.Z.postN).

        Returns:
            list of the release branches merged, in version order.

        Raises:
            ReleaseManagerError: a merge conflicts. It is aborted and the
                branch left as it was; the caller rolls back the others and
                ho-prod, so that nothing is pushed.
        """
        hgit = self._repo.hgit
        git_repo = hgit._HGit__git_repo
        branches = [b for b in self._release_branches_in_order() if b != promoted]
        merged = []
        for branch in branches:
            hgit.checkout(branch)
            message = f"[HOP] Merge production %{prod_version} into {branch}"
            try:
                hgit.merge('ho-prod', no_ff=True, message=message)
            except GitCommandError as e:
                left = self._resolve_prod_merge_conflicts()
                if left:
                    try:
                        git_repo.git.merge('--abort')
                    except GitCommandError:
                        pass
                    hgit.checkout('ho-prod')
                    raise ReleaseManagerError(
                        f"ho-prod (production {prod_version}) conflicts with {branch}"
                        f" ({', '.join(left)}).\n"
                        f"Nothing was pushed. Bring {promoted} into {branch} by hand, "
                        f"which raises the same conflict, then promote again:\n"
                        f"  git checkout {branch} && git merge {promoted}\n"
                        f"  # resolve, commit, git push"
                    ) from e
                hgit.commit('-m', message)
            self._regenerate_release_code(branch[len('ho-release/'):], prod_version)
            merged.append(branch)
        hgit.checkout('ho-prod')
        return merged

    # ------------------------------------------------------------------
    # Quick-fix (#78)
    # ------------------------------------------------------------------

    def _is_hop_owned(self, path: str) -> bool:
        """Whether half_orm_dev owns the file: Patches/, .hop/, and the
        files of the package the generator writes whole (ho_baseclasses.py,
        ho_typeddicts.py, the __init__.py files)."""
        package = f"{self._repo.name}/"
        return (
            path.startswith(('Patches/', '.hop/'))
            or path in (f"{package}ho_baseclasses.py", f"{package}ho_typeddicts.py")
            or (path.startswith(package) and path.endswith('/__init__.py'))
        )

    def _check_quick_fix_branch(self, branch: str) -> list:
        """
        What quick_fix requires of the branch: a local branch of the
        developer (not ho-*), based on ho-prod, with commits of its own
        that touch no file of half_orm_dev.

        Returns:
            list of (sha, subject) of the branch's commits, oldest first.

        Raises:
            ReleaseManagerError: the branch does not qualify.
        """
        git_repo = self._repo.hgit._HGit__git_repo
        if branch is None or branch.startswith('ho-'):
            raise ReleaseManagerError(
                f"quick-fix runs from a branch of your own, based on ho-prod, "
                f"not from {branch or 'a detached HEAD'}:\n"
                f"  git switch -c <fix-branch> ho-prod\n"
                f"  # edit, git commit\n"
                f"  half_orm dev quick-fix")
        try:
            git_repo.git.merge_base('--is-ancestor', 'ho-prod', branch)
        except GitCommandError:
            raise ReleaseManagerError(
                f"{branch} is not based on the latest ho-prod. Rebase it first:\n"
                f"  git rebase ho-prod {branch}")
        log = git_repo.git.log('--reverse', '--format=%H %s', f'ho-prod..{branch}')
        commits = [tuple(line.split(' ', 1)) if ' ' in line else (line, '')
                   for line in log.splitlines() if line.strip()]
        if not commits:
            raise ReleaseManagerError(f"{branch} has no commit that ho-prod does not have.")
        changed = git_repo.git.diff('--name-only', f'ho-prod...{branch}').splitlines()
        owned = [p for p in changed if p.strip() and self._is_hop_owned(p)]
        if owned:
            raise ReleaseManagerError(
                "A quick-fix cannot change the files of half_orm_dev "
                "(Patches/, .hop/, generated code):\n"
                + '\n'.join(f"  • {p}" for p in owned) + "\n"
                "A change of the database or of the generated code is a patch "
                "(half_orm dev patch create).")
        return commits

    def quick_fix(self) -> dict:
        """
        Put the commits of the current branch on ho-prod, without a version,
        and merge ho-prod into every release in preparation (#78).

        For what production does not run: documentation, the README, an
        example. Production servers run the frozen ho-prod-X.Y.Z branches,
        so the quick-fix reaches them with the next release; an urgent fix
        of running code is a hotfix.

        The branch is checked before the lock (cheap refusals), then again
        under it, once every ho-* branch is up to date with the origin.

        Returns:
            dict: branch (the fix branch, deleted), commits ((sha, subject)
            put on ho-prod), merged_releases (the ho-release/* branches).

        Raises:
            ReleaseManagerError: the branch does not qualify, or ho-prod
                conflicts with a release in preparation. Nothing is pushed
                and every branch is left as it was.
        """
        try:
            branch = self._repo.hgit.branch
        except TypeError:  # detached HEAD
            branch = None
        self._check_quick_fix_branch(branch)
        return self._quick_fix_locked(branch)

    @with_dynamic_branch_lock(lambda self, branch: "ho-prod")
    def _quick_fix_locked(self, branch: str) -> dict:
        hgit = self._repo.hgit
        git_repo = hgit._HGit__git_repo
        commits = self._check_quick_fix_branch(branch)
        # Only the releases on the origin: a local one left behind by a
        # promotion would be pushed back.
        on_origin = set(hgit.get_remote_branches())
        releases = [b for b in self._release_branches_in_order()
                    if f'origin/{b}' in on_origin]
        before = {b: hgit.get_local_commit_hash(b) for b in ['ho-prod', *releases]}
        short = commits[-1][0][:8]

        try:
            hgit.checkout('ho-prod')
            hgit.merge(branch, ff_only=True)
            for release in releases:
                hgit.checkout(release)
                message = f"[HOP] Merge quick-fix {short} into {release}"
                try:
                    hgit.merge('ho-prod', no_ff=True, message=message)
                except GitCommandError as e:
                    left = self._resolve_prod_merge_conflicts()
                    if left:
                        raise ReleaseManagerError(
                            f"The quick-fix conflicts with {release} ({', '.join(left)}).\n"
                            f"Nothing was pushed. Make {branch} fit {release} "
                            f"(or wait for its promotion), then run quick-fix again."
                        ) from e
                    hgit.commit('-m', message)
            hgit.checkout('ho-prod')
            # All or nothing on the origin.
            hgit._push(['ho-prod', *releases], atomic=True)
        except Exception as e:
            try:
                git_repo.git.merge('--abort')
            except GitCommandError:
                pass
            hgit.checkout(branch)
            for name, sha in before.items():
                git_repo.git.update_ref(f'refs/heads/{name}', sha)
            if isinstance(e, GitCommandError):
                raise ReleaseManagerError(
                    f"quick-fix failed, every branch is left as it was:\n"
                    f"  {(e.stderr or str(e)).strip()}") from e
            raise

        hgit.delete_local_branch(branch)
        return {'branch': branch, 'commits': commits, 'merged_releases': releases}

    def _release_branches_in_order(self) -> list:
        """The local ho-release/X.Y.Z branches, in version order."""
        def version_of(branch):
            try:
                return Version(branch[len('ho-release/'):])
            except InvalidVersion:
                return None

        return sorted(
            (b for b in self._repo.hgit.get_local_branches(pattern='ho-release/*')
             if version_of(b) is not None),
            key=version_of)

    def _resolve_prod_merge_conflicts(self) -> list:
        """
        Settle the conflicts of ho-prod merged into a release branch in the
        files half_orm_dev owns (#72): .hop/ is ho-prod's (the release's own
        files reach it by the .hop/ sync), a file ho-prod deleted is
        deleted; the files the generator writes whole (ho_baseclasses.py,
        ho_typeddicts.py, the __init__.py of the package) take ho-prod's
        side, then are regenerated (_regenerate_release_code).

        Everything else is the developers' code, a relation module included
        (its developer zones): its conflicts are left.

        Returns:
            list of the conflicted files left.
        """
        git_repo = self._repo.hgit._HGit__git_repo
        package = f"{self._repo.name}/"
        whole = {f"{package}ho_baseclasses.py", f"{package}ho_typeddicts.py"}
        conflicted = [
            f for f in git_repo.git.diff('--name-only', '--diff-filter=U').splitlines()
            if f.strip()]
        left = []
        for path in conflicted:
            generated = path.startswith(package) and (
                path in whole or path.endswith('/__init__.py'))
            if not (path.startswith('.hop/') or generated):
                left.append(path)
                continue
            try:
                git_repo.git.cat_file('-e', f'ho-prod:{path}')
                git_repo.git.checkout('--theirs', '--', path)
                git_repo.git.add('--', path)
            except GitCommandError:
                git_repo.git.rm('-q', '--', path)
        return left

    def _regenerate_release_code(self, version: str, prod_version: str) -> None:
        """
        Regenerate the code of the release branch checked out, once ho-prod
        is merged into it (#72): the database rebuilt as `patch apply` does
        (production, then the releases in preparation up to `version`), the
        package generated again, committed if it changed.
        """
        hgit = self._repo.hgit
        git_repo = hgit._HGit__git_repo
        from half_orm_dev import modules
        branch = hgit.branch
        self.restore_to_release(version)
        modules.generate(self._repo)
        hgit.add(self._repo.name)
        # generate() also writes under tests/ (constraints.txt, generated
        # tests): committed with the package.
        modules.stage_generated_tests(git_repo.git, self._repo.base_dir)
        if git_repo.git.diff('--cached', '--name-only').strip():
            hgit.commit('-m', f"[HOP] Regenerate %{version} on production %{prod_version}")
        hgit.checkout(branch)

    def _promote_rollback(
        self, original_branch: str, release_branch: str, temp_branch: str,
        schema_sql: Path, original_schema_link
    ) -> None:
        """Best-effort rollback after a promotion failure."""
        print(f"\n{utils.Color.red('⚠ Promotion failed, rolling back...')}")
        try:
            # Aborts an in-progress --no-commit merge, then resets every
            # snapshot branch (reset --hard) to its captured SHA. Its errors
            # are reported: a silent failure left ho-prod MERGING while this
            # message said the promotion was rolled back.
            rollback = self._repo.hgit.rollback_to_snapshot()
            for branch, message in rollback.get('errors', []):
                print(f"  ⚠ Rollback of {branch} failed: {message}", file=sys.stderr)

            try:
                self._repo.hgit.checkout(original_branch)
            except GitCommandError:
                try:
                    self._repo.hgit.checkout(release_branch)
                except GitCommandError:
                    pass

            # temp_branch was created during promotion — not in the snapshot.
            try:
                self._repo.hgit.delete_local_branch(temp_branch)
                print(f"  Deleted temporary branch {temp_branch}")
            except GitCommandError:
                pass

            # schema.sql symlink is not restored by git reset --hard.
            if original_schema_link is not None:
                try:
                    if schema_sql.is_symlink() and os.readlink(str(schema_sql)) != original_schema_link:
                        schema_sql.unlink()
                        schema_sql.symlink_to(original_schema_link)
                except OSError:
                    pass

        except (GitCommandError, TypeError) as cleanup_error:
            print(f"  Warning: Cleanup failed: {cleanup_error}", file=sys.stderr)

    def _prompt_candidate_detach(self, version: str, candidates: list) -> None:
        """Ask before detaching the candidate patches (cf. _promote_handle_candidates)."""
        print(f"\n{utils.Color.bold('⚠️  Candidate patches detected:')}")
        print(f"  Release {version} has {len(candidates)} candidate patch(es):")
        for patch_id in candidates:
            print(f"    • {patch_id}")
        print()
        print(f"  → Release {version} goes to production with its staged patches only")
        print(f"  → Candidates are detached: their branches are kept, frozen as ho-detached/<id>;")
        print(f"    `half_orm dev release attach-patch <id>` attaches one to a later release")
        print()

        response = input("Detach the candidate patches? [y/N]: ").strip().lower()

        if response not in ('y', 'yes'):
            raise ReleaseManagerError(
                f"Promotion cancelled.\n"
                f"To proceed, either:\n"
                f"  1. Merge candidate patches: git checkout ho-patch/<patch_id> && half_orm dev patch merge\n"
                f"  2. Accept to detach them when prompted"
            )

    def _create_rc_snapshot(
        self, version: str, rc_number: int,
        staged_patches: list, release_file: ReleaseFile
    ) -> None:
        """Create RC snapshot file from staged patches."""
        rc_file = self._releases_dir / f"{version}-rc{rc_number}.txt"
        lines = []
        for patch_id in staged_patches:
            merge_commit = release_file.get_merge_commit(patch_id)
            lines.append(f"{patch_id}:{merge_commit}" if merge_commit else patch_id)
        rc_file.write_text("\n".join(lines) + "\n" if lines else "", encoding='utf-8')

    def _create_prod_snapshot(
        self, prod_version: str, staged_patches: list, version: str
    ) -> None:
        """Write the production snapshot prod_version.txt (X.Y.Z.txt, or
        X.Y.Z.postN.txt for a hotfix) and delete the TOML of version."""
        prod_file = self._releases_dir / f"{prod_version}.txt"
        toml_file = self._releases_dir / f"{version}-patches.toml"

        # Write production snapshot
        prod_file.write_text(
            "\n".join(staged_patches) + "\n" if staged_patches else "",
            encoding='utf-8'
        )

        # Delete TOML patches file
        if toml_file.exists():
            toml_file.unlink()

    def _cleanup_release_branch(self, release_branch: str, snapshot: Optional[Path] = None) -> list:
        """Delete release branch and its ho-staged/* branches after production promotion.

        Args:
            snapshot: the release file listing the patches, X.Y.Z.txt by
                default; X.Y.Z.postN.txt for a hotfix (#68).
        """
        deleted_branches = []

        # Delete the release branch itself
        try:
            self._repo.hgit.delete_branch(release_branch, force=True)
            self._repo.hgit.delete_remote_branch(release_branch)
            deleted_branches.append(release_branch)
        except Exception as e:
            print(f"Warning: Failed to delete release branch {release_branch}: {e}", file=sys.stderr)

        # Delete ho-staged/X branches for all patches that were in this release.
        # At this point the X.Y.Z-patches.toml is already gone (replaced by
        # X.Y.Z.txt during production promotion), so we read the .txt file.
        version = release_branch.replace('ho-release/', '')
        prod_txt = snapshot or Path(self._releases_dir) / f"{version}.txt"
        if prod_txt.exists():
            patch_ids = [
                line.strip()
                for line in prod_txt.read_text(encoding='utf-8').splitlines()
                if line.strip()
            ]
            for patch_id in patch_ids:
                staged_branch = f"ho-staged/{patch_id}"
                try:
                    if self._repo.hgit.branch_exists(staged_branch):
                        self._repo.hgit.delete_local_branch(staged_branch)
                    self._repo.hgit.delete_remote_branch(staged_branch)
                    deleted_branches.append(staged_branch)
                except Exception as e:
                    print(f"Warning: Failed to delete {staged_branch}: {e}", file=sys.stderr)

            # A ho-patch/X left for a promoted patch (brought back by an
            # older half_orm_dev) would be synced and pushed again (#82).
            deleted, errors = self.delete_patch_branches(
                [f"ho-patch/{patch_id}" for patch_id in patch_ids])
            deleted_branches.extend(deleted)
            for branch, error in errors:
                print(f"Warning: Failed to delete {branch}: {error}", file=sys.stderr)

        return deleted_branches

    def delete_patch_branches(self, branches: List[str]) -> Tuple[List[str], List[Tuple[str, str]]]:
        """Delete ho-patch/* branches, locally and on the origin, where they
        exist (#82). For the ho-patch/X of merged patches only: nothing
        else is checked.

        The current branch is not deleted (reported in errors).

        Returns (deleted branches, [(branch, error)]).
        """
        hgit = self._repo.hgit
        git = hgit._HGit__git_repo.git
        current = hgit.branch
        deleted, errors = [], []
        for branch in branches:
            if branch == current:
                errors.append((branch, "current branch: check out another branch first"))
                continue
            try:
                found = False
                if hgit.branch_exists(branch):
                    hgit.delete_branch(branch, force=True)
                    found = True
                if git.ls_remote('--heads', 'origin', f'refs/heads/{branch}').strip():
                    hgit.delete_remote_branch(branch)
                    found = True
                if found:
                    deleted.append(branch)
            except GitCommandError as e:
                errors.append((branch, str(e)))
        return deleted, errors

    def cleanup_orphaned_staged_branches(self) -> list:
        """Delete every ho-staged/* branch whose patch ID is in any .txt release file.

        A ho-staged/* branch is orphaned when its release has been promoted to
        production (the patch ID appears in a X.Y.Z.txt file) but the branch
        was never cleaned up — e.g. due to an interrupted promotion.

        Returns:
            List of deleted branch names.
        """
        releases_dir = Path(self._releases_dir)
        git_repo = self._repo.hgit._HGit__git_repo

        # Collect all patch IDs that are in production (.txt files)
        prod_patch_ids: set = set()
        for txt_file in releases_dir.glob("*.txt"):
            for line in txt_file.read_text(encoding='utf-8').splitlines():
                patch_id = line.strip()
                if patch_id:
                    prod_patch_ids.add(patch_id)

        if not prod_patch_ids:
            return []

        deleted = []
        for branch in list(git_repo.branches):
            if not branch.name.startswith('ho-staged/'):
                continue
            patch_id = branch.name[len('ho-staged/'):]
            if patch_id not in prod_patch_ids:
                continue
            try:
                self._repo.hgit.delete_local_branch(branch.name)
                self._repo.hgit.delete_remote_branch(branch.name)
                deleted.append(branch.name)
            except Exception as e:
                print(
                    f"Warning: Failed to delete orphaned {branch.name}: {e}",
                    file=sys.stderr,
                )

        return deleted

    @with_dynamic_branch_lock(lambda self: "ho-prod")
    def promote_to_rc(self) -> dict:
        """
        Promote a stage release to RC by tagging the release branch.

        Creates an RC tag on the release branch (ho-release/{version}).
        The release branch contains all merged patches.

        Returns:
            dict with keys:
                - version: The version
                - tag: The RC tag name
                - branch: The release branch

        Raises:
            ReleaseManagerError: If promotion fails

        Examples:
            rel_mgr.promote_to_rc()
            # → Creates tag "0.1.0-rcN" on ho-release/0.1.0
            # → Creates 0.1.0-rcN.txt snapshot
        """
        return self._promote('rc')

    @with_dynamic_branch_lock(lambda self: "ho-prod")
    def promote_to_prod(self) -> dict:
        """
        Promote stage release to production.

        Merges the release branch into ho-prod and finalizes:
        1. Detach the candidate patches, once the user agrees (cf.
           _promote_handle_candidates)
        2. Merge ho-release/{version} into ho-prod
        3. Apply all patches (RCs + stage) and generate schema
        4. Create X.Y.Z.txt, delete TOML patches file
        5. Create production tag on ho-prod
        6. Delete release branch (ho-release/{version})

        RC files are preserved for historical tracking.

        Returns:
            dict with keys:
                - version: The version
                - tag: The production tag
                - deleted_branches: List of deleted branches
                - detached_patches: Candidate patches detached before promotion

        Raises:
            ReleaseManagerError: If promotion fails

        Examples:
            rel_mgr.promote_to_prod()
            # → Merges ho-release/0.1.0 into ho-prod
            # → Creates tag "v0.1.0"
            # → Deletes TOML, creates 0.1.0.txt
        """
        return self._promote('prod')

    def _get_latest_label_number(self, version: str, label: str) -> int:
        """
        Determine next <label> number for version.

        Finds all existing <label> files for the version and returns next number.
        If label is rc and no RCs exist, returns 1. If rc1, rc2 exist, returns 3.

        Args:
            version: Version string (e.g., "1.3.5")

        Returns:
            Next <label> number (1, 2, 3, etc.)

        Examples:
            # No existing RCs
            version = "1.3.5"
            rc_num = mgr._get_latest_label_number(version, 'rc')
            # → 1
        """
        files = self._get_label_files(version, label)

        if not files:
            # No RCs exist, this will be rc1
            return 1

        last_file = files[-1].name
        reg_ex = rf'[.-]{label}(\d+)\.txt'
        match = re.search(reg_ex, last_file)
        if match:
            last_num = int(match.group(1))
            return last_num + 1

        raise Exception("Unable to determine next release number")

    @with_dynamic_branch_lock(lambda self: "ho-prod")
    def reopen_for_hotfix(self) -> dict:
        """
        Reopen a production version for hotfix development.

        Recreates the ho-release/X.Y.Z branch from the production tag vX.Y.Z
        and creates empty candidates.txt and stage.txt files to enable
        emergency patches.

        Args:
            version: Production version to reopen (e.g., "1.3.5")
                    If None, uses current production version from model/schema.sql

        Returns:
            dict with:
                - version: Version reopened
                - branch: Branch name created
                - candidates_file: Path to candidates file
                - stage_file: Path to stage file

        Raises:
            ReleaseManagerError: If validation fails or reopening errors occur

        Examples:
            # Reopen current production version
            result = mgr.reopen_for_hotfix()
            # → {'version': '1.3.5', 'branch': 'ho-release/1.3.5', ...}

            # Reopen specific version
            result = mgr.reopen_for_hotfix('1.3.4')
            # → {'version': '1.3.4', 'branch': 'ho-release/1.3.4', ...}

        Workflow:
            1. Detect production version (from model/schema.sql or parameter)
            2. Verify production tag vX.Y.Z exists
            3. Delete existing ho-release/X.Y.Z branch if exists
            4. Create branch from production tag
            5. Create empty X.Y.Z-candidates.txt file
            6. Create empty X.Y.Z-stage.txt file
            7. Commit and push
            8. Switch to branch
        """
        try:
            # Production version from model/schema.sql: X.Y.Z, or
            # X.Y.Z.postN after a hotfix (#67). The branch reopened is
            # ho-release/X.Y.Z, created from the tag of that production.
            production = self._get_production_version()
            version = production.split('.post')[0]

            # Validate version format
            if not re.match(r'^\d+\.\d+\.\d+$', version):
                raise ReleaseManagerError(
                    f"Invalid version format: {version}\n"
                    f"Expected format: X.Y.Z (e.g., 1.3.5)"
                )

            # 2. Verify production tag exists
            prod_tag = f"v{production}"
            if not self._repo.hgit.tag_exists(prod_tag):
                raise ReleaseManagerError(
                    f"Production tag {prod_tag} does not exist.\n"
                    f"Cannot reopen version {version} for hotfix.\n"
                    f"Available tags: {', '.join(self._repo.hgit.list_tags())}"
                )

            # 3. Check if branch already exists
            release_branch = f"ho-release/{version}"
            branch_exists = self._repo.hgit.branch_exists(release_branch)

            if branch_exists:
                # Verify branch is clean before recreating
                current_branch = self._repo.hgit.branch
                if current_branch == release_branch:
                    raise ReleaseManagerError(
                        f"Cannot reopen: Already on {release_branch}\n"
                        f"Switch to another branch first: git checkout ho-prod"
                    )

                # Delete existing branch (local and remote)
                try:
                    self._repo.hgit.delete_branch(release_branch, force=True)
                except Exception as e:
                    raise ReleaseManagerError(
                        f"Failed to delete existing branch {release_branch}: {e}"
                    )

                try:
                    self._repo.hgit.delete_remote_branch(release_branch)
                except GitCommandError:
                    # Remote branch might not exist, ignore error
                    pass

            # 4. Create branch from production tag
            if self._repo.state_is_shared:
                # A tag of before 2.1 tracks .hop/, ho-state's worktree
                # now (#92): the branch starts from it, without .hop/.
                from half_orm_dev.hop_state import code_commit_without_hop
                tx = self._repo.transaction()
                start = code_commit_without_hop(
                    tx, tx._out('rev-parse', f'{prod_tag}^{{commit}}'),
                    f"[HOP] {prod_tag} without .hop/ (ho-state since 2.1)")
                self._repo.hgit._HGit__git_repo.git.branch(release_branch, start)
            else:
                self._repo.hgit.create_branch_from_tag(release_branch, prod_tag)
            self._repo.hgit.push_branch(release_branch, set_upstream=True)
            self._repo.hgit.checkout(release_branch)

            # 5. Create TOML patches file for hotfix development
            release_file = ReleaseFile(version, self._releases_dir)
            release_file.create_empty()

            # Note: HOTFIX marker is no longer needed in TOML format
            # The fact that we're on ho-release/X.Y.Z indicates hotfix development

            # 7. Commit and push (TOML file is in .hop/releases/)
            # This also syncs .hop/ to all active branches automatically
            toml_file = self._releases_dir / f"{version}-patches.toml"
            commit_msg = f"[release] Reopen %{version} for hotfix development"
            self._repo.commit_and_sync_to_active_branches(message=commit_msg)

            return {
                'version': version,
                'branch': release_branch,
                'patches_file': os.path.relpath(toml_file, self._repo.base_dir)
            }

        except ReleaseManagerError:
            raise
        except Exception as e:
            raise ReleaseManagerError(f"Failed to reopen version for hotfix: {e}")

    @with_dynamic_branch_lock(lambda self: "ho-prod")
    def promote_to_hotfix(self) -> dict:
        """
        Promote the hotfix of the production version X.Y.Z, reopened by
        `release hotfix`, to production as X.Y.Z.postN.

        The prod workflow (_promote), with the version X.Y.Z.postN: refuses
        candidate patches, replays the patches of the hotfix on the
        production schema, records X.Y.Z.postN in the database, merges
        ho-release/X.Y.Z into ho-prod, writes X.Y.Z.postN.txt and its schema
        and data (schema.sql points to them), merges ho-prod into the
        releases in preparation (#72), tags vX.Y.Z.postN, creates
        ho-prod-X.Y.Z.postN, and deletes ho-release/X.Y.Z with the
        ho-staged/* branches of the hotfix.

        Returns:
            dict with, besides the prod keys: version (X.Y.Z), hotfix_tag
            (vX.Y.Z.postN), branch (ho-release/X.Y.Z), prod_branch.

        Raises:
            ReleaseManagerError: If validation fails or promotion errors occur
        """
        return self._promote('hotfix')

    def get_all_release_patches_for_testing(self) -> List[str]:
        """
        Get ALL patches for integration testing (candidates + staged).

        Unlike get_all_release_context_patches() which excludes candidates,
        this method returns ALL patches including those not yet validated.
        Used by 'release apply' for complete integration testing.

        Returns:
            Ordered list of ALL patch IDs (RC + candidates + staged)

        Examples:
            # Production: 1.3.5
            # 1.3.6-rc1.txt: 123, 456, 789
            # 1.3.6-patches.toml: {"234": "candidate", "567": "staged"}

            patches = mgr.get_all_release_patches_for_testing()
            # → ["123", "456", "789", "234", "567"]
            # All patches included for complete integration testing
        """
        next_version = self.get_next_release_version()

        if not next_version:
            return []

        all_patches = []

        # 1. Apply all RCs in order (incremental)
        rc_files = self._get_label_files(next_version, 'rc')
        for rc_file in rc_files:
            patches = self.read_release_patches(rc_file)
            all_patches.extend(patches)

        # 2. Apply ALL patches from TOML (candidates + staged)
        # For integration testing, we want to test the complete release
        release_file = ReleaseFile(next_version, self._releases_dir)
        if release_file.exists():
            all_toml_patches = release_file.get_patches()  # No status filter = all
            all_patches.extend(all_toml_patches)

        # Cumulative X.Y.Z-rcN.txt and the TOML: each patch once (#69)
        return list(dict.fromkeys(all_patches))
    def _cleanup_validate_branch(self, original_branch: Optional[str],
                                  validate_branch: Optional[str]) -> None:
        """
        Cleanup temporary validation branch after apply_release.

        Switches back to the original branch and deletes the temporary
        validation branch. Errors are silently ignored for robustness.

        Args:
            original_branch: Branch to switch back to (may be None)
            validate_branch: Temporary branch to delete (may be None)
        """
        try:
            if original_branch:
                self._repo.hgit.checkout(original_branch)
        except GitCommandError:
            pass  # Best effort

        try:
            if validate_branch:
                self._repo.hgit.delete_branch(validate_branch, force=True)
        except GitCommandError:
            pass  # Best effort

    def apply_release(self, run_tests: bool = True) -> dict:
        """
        Apply all patches from current release for integration testing.

        Creates a temporary validation branch (ho-validate/release-X.Y.Z),
        merges candidate patch branches, restores the database, applies ALL
        patches (including candidates), optionally runs tests, then cleans up.
        This simulates a complete release merge without modifying the release branch.

        Unlike 'patch apply' which only applies staged patches,
        'release apply' applies ALL patches (candidates + staged) to
        validate the complete integration.

        Args:
            run_tests: Whether to run pytest after applying patches (default: True)

        Returns:
            Dict containing:
            - version: Release version being tested
            - patches_applied: List of patch IDs applied
            - candidates_merged: List of candidate patch branches merged
            - files_applied: List of SQL/Python files applied
            - tests_passed: Boolean (None if tests not run)
            - test_output: Test output (None if tests not run)
            - status: 'success' or 'failed'
            - error: Error message if failed

        Raises:
            ReleaseManagerError: If no release in development or apply fails

        Workflow:
            1. Detect current development release
            2. Validate we're on release branch
            3. Create temporary validation branch
            4. Merge candidate patch branches (simulate future merges)
            5. Restore database from production schema
            6. Apply ALL patches (RC + staged + candidates)
            7. Generate Python code
            8. Optionally run tests
            9. Cleanup: switch back and delete temp branch
            10. Return results

        Examples:
            # Test current release with tests
            result = release_mgr.apply_release()
            if result['status'] == 'success':
                print(f"Release {result['version']} ready!")

            # Test without running tests
            result = release_mgr.apply_release(run_tests=False)
        """
        import subprocess

        validate_branch = None
        original_branch = None

        try:
            # 1. Detect current development release
            next_version = self.get_next_release_version()
            if not next_version:
                raise ReleaseManagerError(
                    "No development release found.\n"
                    "Create one with: half_orm dev release create <level>"
                )

            # 2. Validate we're on a release branch
            original_branch = self._repo.hgit.branch
            expected_branch = f"ho-release/{next_version}"
            if original_branch != expected_branch:
                raise ReleaseManagerError(
                    f"Must be on release branch {expected_branch}\n"
                    f"Currently on: {original_branch}\n"
                    f"Switch with: git checkout {expected_branch}"
                )

            # 3. Create temporary validation branch
            validate_branch = f"ho-validate/release-{next_version}"

            # Delete existing validation branch if it exists
            try:
                self._repo.hgit.delete_branch(validate_branch, force=True)
            except GitCommandError:
                pass  # Branch doesn't exist, that's fine

            # Create and checkout validation branch
            self._repo.hgit.create_branch(validate_branch)
            self._repo.hgit.checkout(validate_branch)

            # 4. Merge candidate patch branches to simulate future merges
            # Staged patches are already merged on ho-release, only candidates need merging
            release_file = ReleaseFile(next_version, self._releases_dir)
            candidates_merged = []
            if release_file.exists():
                candidate_patches = release_file.get_patches(status="candidate")
                for patch_id in candidate_patches:
                    patch_branch = f"ho-patch/{patch_id}"
                    try:
                        self._repo.hgit.merge(patch_branch)
                        candidates_merged.append(patch_id)
                    except Exception as e:
                        raise ReleaseManagerError(
                            f"Failed to merge candidate branch {patch_branch}: {e}\n"
                            f"Fix merge conflicts on the patch branch first."
                        )

            # 5. Restore database from production schema
            self._repo.restore_database_from_schema()

            # 6. Get and apply ALL patches (RC + staged + candidates)
            all_patches = self.get_all_release_patches_for_testing()
            all_applied_files = []

            for patch_id in all_patches:
                files = self._repo.patch_manager.apply_patch_files(
                    patch_id, self._repo.model
                )
                all_applied_files.extend(files)

            # 7. Generate Python code
            from half_orm_dev import modules
            modules.generate(self._repo)

            # 8. Optionally run tests
            tests_passed = None
            test_output = None

            if run_tests:
                try:
                    result = subprocess.run(
                        ['pytest', '-v'],
                        cwd=self._repo.base_dir,
                        capture_output=True,
                        text=True,
                        timeout=600  # 10 minute timeout
                    )
                    tests_passed = result.returncode == 0
                    test_output = result.stdout + result.stderr
                except subprocess.TimeoutExpired:
                    tests_passed = False
                    test_output = "Tests timed out after 10 minutes"
                except FileNotFoundError:
                    tests_passed = None
                    test_output = "pytest not found - tests skipped"

            # 9. Cleanup: switch back to original branch and delete temp branch
            self._repo.hgit.checkout(original_branch)
            try:
                self._repo.hgit.delete_branch(validate_branch, force=True)
            except GitCommandError:
                pass  # Best effort cleanup

            # 10. Return results
            return {
                'version': next_version,
                'patches_applied': all_patches,
                'candidates_merged': candidates_merged,
                'files_applied': all_applied_files,
                'tests_passed': tests_passed,
                'test_output': test_output,
                'status': 'success' if tests_passed is not False else 'failed',
                'error': None
            }

        except ReleaseManagerError:
            # Cleanup on error
            self._cleanup_validate_branch(original_branch, validate_branch)
            raise
        except Exception as e:
            # Cleanup on error
            self._cleanup_validate_branch(original_branch, validate_branch)

            # Restore DB to clean state on failure
            try:
                self._repo.restore_database_from_schema()
            except Exception as db_error:
                print(f"⚠️  Warning: Failed to restore database during cleanup: {db_error}", file=sys.stderr)

            raise ReleaseManagerError(f"Release apply failed: {e}")
