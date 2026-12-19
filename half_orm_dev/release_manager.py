"""
ReleaseManager module for half-orm-dev

Manages release files (releases/*.txt), version calculation, and release
lifecycle (stage → rc → production) for the Git-centric workflow.
"""

import os
import re
import sys
import subprocess

from functools import cached_property
from pathlib import Path
from typing import Optional, Tuple, List, Dict, Literal

import click

from git.exc import GitCommandError
from packaging.version import Version, InvalidVersion
from half_orm_dev.decorators import with_dynamic_branch_lock
from half_orm import utils
from half_orm_dev.release_file import ReleaseFile
from half_orm_dev.errors import ReleaseFileError, ReleaseManagerError, ReleaseVersionError
from half_orm_dev.production import Production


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

    # ── production servers (production.py) ───────────────────────────────

    @cached_property
    def production(self) -> Production:
        "upgrade and rollback of a production database."
        return Production(self._repo, self)

    def update_production(self) -> dict:
        "See Production.update_production()."
        return self.production.update_production()

    def upgrade_production(self, *args, **kwargs) -> dict:
        "See Production.upgrade_production()."
        return self.production.upgrade_production(*args, **kwargs)

    def replace_staging_database(self, *args, **kwargs) -> dict:
        "See Production.replace_staging_database()."
        return self.production.replace_staging_database(*args, **kwargs)

    def rollback_production(self, *args, **kwargs) -> dict:
        "See Production.rollback_production()."
        return self.production.rollback_production(*args, **kwargs)

    def _list_rollback_versions(self) -> list:
        "See Production._list_rollback_versions()."
        return self.production._list_rollback_versions()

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

    @with_dynamic_branch_lock(lambda self, level, force_unstage=False: "ho-prod", sync_hop=False)
    def create_release(self, level: str, force_unstage: bool = False) -> dict:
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
        staged = self._ensure_no_staged_above(version, force_unstage, f"release create {level}")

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
            # 2.1 (#92): the release file goes to ho-state; the release
            # branch is ho-prod as it is.
            from half_orm_dev.unstaging import Unstaging, UnstageError
            release_file.create_empty()
            tx.create(release_branch, prod)
            unstaging = None
            message = f"release create {version}"
            try:
                if staged:
                    # #97: in the same push, the staged patches above
                    # go back to candidates.
                    unstaging = Unstaging(
                        self._repo, tx, staged, f"release create {level} --force-unstage",
                        self._releases_dir)
                    unstaging.apply()
                    message += " --force-unstage"
                self._repo.hop_state.add_to(tx, message)
                tx.publish(end_on=release_branch)
            except UnstageError as e:
                self._repo.hop_state.refresh()
                raise ReleaseManagerError(f"Release {version} not created: {e}") from e
            except GitTransactionError:
                self._repo.hop_state.refresh()
                raise
            except LocalUpdateError:
                if unstaging:
                    click.echo(unstaging.report())
                raise
            if unstaging:
                click.echo(unstaging.report())
            return {'version': version, 'branch': release_branch, 'patches_file': path}
        except LocalUpdateError as e:
            # The release is published: nothing to roll back. .hop/ follows
            # what this clone knows of the origin, so that nothing is published again.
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

    def staged_above(self, version: str) -> Dict[str, List[str]]:
        """
        The releases in preparation above `version` that have staged
        patches, in version order: {version: [patch_id, ...]}.

        A staged patch was validated on top of the releases in preparation
        below it, as they were at its merge. Nothing may then be added
        below it -- neither a new release (release create) nor a patch
        merged into a lower release (patch merge) -- or it would reach
        production under the staged patch without that patch being
        validated again.
        """
        new = Version(version)
        staged = {}
        for other in self.releases_in_preparation():
            if Version(other) > new:
                patches = ReleaseFile(other, self._releases_dir).get_patches(status="staged")
                if patches:
                    staged[other] = patches
        return staged

    @staticmethod
    def staged_above_message(version: str, staged: Dict[str, List[str]]) -> str:
        "The staged patches above `version`, and why they are in the way."
        lines = "\n".join(f"  • {other}: {', '.join(patches)}" for other, patches in staged.items())
        return (
            f"{lines}\n"
            f"They were validated without {version}, which reaches production before them."
        )

    def releases_at_rc_above(self, version: str) -> List[str]:
        """The releases in preparation above `version` that have a release
        candidate, in version order."""
        new = Version(version)
        return [other for other in self.releases_in_preparation()
                if Version(other) > new and self._get_label_files(other, 'rc')]

    def _ensure_no_staged_above(self, version: str, force_unstage: bool,
                                command: str, hotfix: bool = False) -> Dict[str, List[str]]:
        """
        Refuse to open a release below releases that have staged patches
        (#97): `release create` of a lower level, or `release hotfix`.

        Their staged patches were validated without `version`, which would
        reach production before them. With force_unstage they are put back
        to candidates, to be merged again once `version` is in production.

        A release with a release candidate is a production, deployed or not
        (#98): the next productions are its RCs, then itself. No release is
        opened below it, even with force_unstage. A hotfix of production is
        the exception: it goes on the servers of the current production, and
        the release at RC gets its own fix in its next RC (fix forward); its
        staged patches stay as they are.

        Returns:
            The staged patches to put back to candidates ({version: [patch_id]}):
            empty, or allowed by force_unstage.

        Raises:
            ReleaseManagerError: a higher release has a release candidate
                (not for a hotfix), or staged patches.
        """
        at_rc = self.releases_at_rc_above(version)
        if at_rc and not hotfix:
            first = at_rc[0]
            raise ReleaseManagerError(
                f"Release {version} cannot be opened: {first} has a release "
                f"candidate. A release candidate is a production: the next ones "
                f"are the release candidates of {first}, then {first} itself, and "
                f"no release can be opened below it until {first} is in production.")
        staged = {other: patches for other, patches in self.staged_above(version).items()
                  if other not in at_rc}
        if not staged:
            return {}
        reason = (f"Release {version} cannot be opened: a higher release already "
                  f"has staged patches.\n" + self.staged_above_message(version, staged))
        if not force_unstage:
            raise ReleaseManagerError(
                f"{reason}\nTo open it anyway, putting them back to candidates "
                f"(their developers merge them again once {version} is in "
                f"production):\n  half_orm dev {command} --force-unstage")
        return staged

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
        if target == 'prod':
            self._ensure_production_is_last_rc(version, release_file)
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

            deleted_branches = self._promote_publish(
                tag, tag_message, target, release_branch, merged_releases, prod_version)

        except Exception as e:
            self._promote_rollback(
                original_branch, release_branch, temp_branch, _schema_sql, original_schema_link
            )
            if isinstance(e, ReleaseManagerError):
                raise
            raise ReleaseManagerError(f"Failed to promote to {target}: {e}") from e

        # Published: from here, nothing is rolled back.
        return self._promote_finish(
            version, tag, target, release_branch, temp_branch, detached,
            merged_releases, deleted_branches, prod_version)

    def _ensure_production_is_last_rc(self, version: str, release_file: ReleaseFile) -> None:
        """
        A release with a release candidate reaches production as its last
        RC (#98): refused if anything reached it since -- a patch staged
        after the last RC, or a production its last RC does not hold (a
        hotfix, merged into the release by its promotion).

        Raises:
            ReleaseManagerError: run `release promote rc` first.
        """
        rc_files = self._get_label_files(version, 'rc')
        if not rc_files:
            return
        last = rc_files[-1]
        number = int(re.search(r'-rc(\d+)\.txt$', last.name).group(1))
        since = []
        in_rc = set(self.read_release_patches(last.name))
        staged = [p for p in release_file.get_patches(status='staged') if p not in in_rc]
        if staged:
            since.append(f"patches staged since: {', '.join(staged)}")
        production = self._get_production_version()
        tag = f"v{version}-rc{number}"
        git = self._repo.hgit._HGit__git_repo.git
        try:
            git.merge_base('--is-ancestor', f'refs/tags/v{production}', f'refs/tags/{tag}')
        except GitCommandError:
            if self._repo.hgit.tag_exists(f"v{production}") and self._repo.hgit.tag_exists(tag):
                since.append(f"production {production}, which {tag} does not hold")
        if since:
            raise ReleaseManagerError(
                f"{version} cannot be promoted to production: it has a release "
                f"candidate, and reaches production as its last one, {version}-rc{number}. "
                f"Since then it received: {'; '.join(since)}.\n"
                f"Publish a new release candidate first:\n"
                f"  half_orm dev release promote rc")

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

    def _promote_publish(
        self, tag: str, tag_message: str, target: str, release_branch: str,
        merged_releases: list, prod_version: Optional[str]
    ) -> list:
        """
        Publish a promotion in one atomic push (2.1, #94): the branches as
        they were built in this clone, under the lock, and what goes with
        them.

        - rc: the release branch, the tag, ho-state (X.Y.Z-rcN.txt).
        - prod, hotfix: ho-prod, the releases in preparation it was merged
          into, the tag, the branch ho-prod-X.Y.Z the production servers
          follow, ho-state (X.Y.Z.txt, the schema and the data), and the
          deletion of the release branch and of the branches of its patches.

        Returns:
            The branches deleted.

        Raises:
            ReleaseManagerError: the origin refused: nothing was published
                (the caller rolls back this clone).
        """
        from half_orm_dev.git_transaction import GitTransactionError, LocalUpdateError
        hgit = self._repo.hgit
        tx = self._repo.transaction()
        for branch in [release_branch] if target == 'rc' else ['ho-prod', *merged_releases]:
            tx.update(branch, tx.local_sha(branch))

        ended = []
        if prod_version:
            patch_ids = self.read_release_patches(f"{prod_version}.txt")
            # A ho-patch/X left for a promoted patch (brought back by an
            # older half_orm_dev) would be pushed again (#82).
            ended = [release_branch] + [f"{prefix}{patch_id}" for patch_id in patch_ids
                                        for prefix in ('ho-staged/', 'ho-patch/')]
            ended = [b for b in ended if tx.remote_sha(b) or tx.local_sha(b)]

        hgit.create_tag(tag, tag_message)
        try:
            tag_object = hgit._HGit__git_repo.git.rev_parse(f'refs/tags/{tag}')
            tx.create_tag(tag, tag_object)
            if prod_version:
                # The production servers check it out, without any git write
                # access.
                tx.create(f"ho-prod-{prod_version}", tx.local_sha('ho-prod'))
            for branch in ended:
                if tx.remote_sha(branch):
                    tx.delete(branch)
            self._repo.hop_state.add_to(tx, f"release promote {target} {tag[1:]}")
            tx.publish()
        except LocalUpdateError as e:
            # Published: nothing to roll back. .hop/ follows what this clone
            # knows of the origin, so that nothing is published again.
            self._repo.hop_state.refresh()
            click.echo(f"⚠️  Warning: {e}")
        except Exception as e:
            hgit.delete_local_tag(tag)
            if isinstance(e, GitTransactionError):
                raise ReleaseManagerError(f"{tag} was not published: {e}") from e
            raise
        return ended

    def _promote_finish(
        self, version: str, tag: str, target: str, release_branch: str,
        temp_branch: str, detached: list, merged_releases: list,
        deleted_branches: list, prod_version: Optional[str]
    ) -> dict:
        """What follows the publication of a promotion: the leftovers of this
        clone, the old production branches, the tags that allow to revert a
        migration. A failure here only leaves something to clean up."""
        hgit = self._repo.hgit
        for branch in deleted_branches + [temp_branch]:
            try:
                if hgit.branch_exists(branch):
                    hgit.delete_branch(branch, force=True)
            except GitCommandError as e:
                print(f"Warning: Failed to delete {branch}: {e}", file=sys.stderr)

        result = {'version': version, 'tag': tag, 'target': target}
        if target == 'rc':
            result['branch'] = release_branch
            return result

        label = 'hotfix' if target == 'hotfix' else 'production'
        for branch in merged_releases:
            click.echo(f"  ✓ Merged {label} {prod_version} into {branch}")
        prod_branch = f"ho-prod-{prod_version}"
        click.echo(f"  ✓ Created production branch {prod_branch}")
        self._cleanup_old_prod_branches(prod_version)
        self._drop_migration_tags()

        result['deleted_branches'] = deleted_branches
        result['merged_releases'] = list(merged_releases)
        result['prod_branch'] = prod_branch
        if target == 'hotfix':
            result['hotfix_tag'] = tag
            result['branch'] = release_branch
        result['detached_patches'] = detached
        return result

    def _drop_migration_tags(self) -> None:
        """Delete the ho-migration/* tags: revert_migration() is no longer
        possible once a release reached production."""
        hgit = self._repo.hgit
        for tag in list(hgit._HGit__git_repo.tags):
            if not tag.name.startswith('ho-migration/'):
                continue
            for delete in (hgit.delete_local_tag, hgit.delete_remote_tag):
                try:
                    delete(tag.name)
                except GitCommandError:
                    pass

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

            # .hop/: the release files and the schema written there.
            self._repo.hop_state.refresh()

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

    def _reopen_for_hotfix_atomically(self, version: str, prod_tag: str,
                                      release_branch: str,
                                      staged: Dict[str, List[str]]) -> dict:
        """2.1 (#92, #97): one atomic push -- ho-release/X.Y.Z (re)made from
        the production tag, the release file in ho-state and, with
        --force-unstage, the staged patches of the releases above put back
        to candidates. Built off the working tree: nothing changes, here or
        on the origin, until the origin has accepted all of it."""
        from half_orm_dev.git_transaction import GitTransactionError, LocalUpdateError
        from half_orm_dev.hop_state import code_commit_without_hop
        from half_orm_dev.unstaging import Unstaging, UnstageError
        release_file = ReleaseFile(version, self._releases_dir)
        path = os.path.relpath(release_file.file_path, self._repo.base_dir)
        unstaging = None
        try:
            tx = self._repo.transaction()
            # A tag of before 2.1 tracks .hop/, ho-state's worktree now:
            # the branch starts from it, without .hop/.
            start = code_commit_without_hop(
                tx, tx._out('rev-parse', f'{prod_tag}^{{commit}}'),
                f"[HOP] {prod_tag} without .hop/ (ho-state since 2.1)")
            # The branch of an earlier reopening is replaced (lease on what
            # this clone knows of it); none: created.
            tx.update(release_branch, start)
            try:
                release_file.create_empty()
                message = f"release hotfix {version}"
                if staged:
                    unstaging = Unstaging(self._repo, tx, staged,
                                          "release hotfix --force-unstage",
                                          self._releases_dir)
                    unstaging.apply()
                    message += " --force-unstage"
                self._repo.hop_state.add_to(tx, message)
                tx.publish(end_on=release_branch)
            except (UnstageError, GitTransactionError):
                self._repo.hop_state.refresh()
                raise
        except LocalUpdateError as e:
            # Published: nothing to roll back. .hop/ follows what this
            # clone knows of the origin, so that nothing is published again.
            self._repo.hop_state.refresh()
            click.echo(f"⚠️  Warning: {e}")
        except UnstageError as e:
            raise ReleaseManagerError(f"Release {version} not reopened: {e}") from e
        except GitTransactionError as e:
            raise ReleaseManagerError(f"Release {version} not reopened: {e}") from e
        if unstaging:
            click.echo(unstaging.report())
        return {'version': version, 'branch': release_branch, 'patches_file': path}

    @with_dynamic_branch_lock(lambda self, force_unstage=False: "ho-prod")
    def reopen_for_hotfix(self, force_unstage: bool = False) -> dict:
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

            # Below every release in preparation: none may have staged
            # patches (#97), but for a release at RC, whose fix comes in its
            # next RC (#98).
            staged = self._ensure_no_staged_above(
                version, force_unstage, "release hotfix", hotfix=True)

            # 2. Verify production tag exists
            prod_tag = f"v{production}"
            if not self._repo.hgit.tag_exists(prod_tag):
                raise ReleaseManagerError(
                    f"Production tag {prod_tag} does not exist.\n"
                    f"Cannot reopen version {version} for hotfix.\n"
                    f"Available tags: {', '.join(self._repo.hgit.list_tags())}"
                )

            release_branch = f"ho-release/{version}"
            if self._repo.hgit.branch == release_branch:
                raise ReleaseManagerError(
                    f"Cannot reopen: Already on {release_branch}\n"
                    f"Switch to another branch first: git checkout ho-prod"
                )
            return self._reopen_for_hotfix_atomically(
                version, prod_tag, release_branch, staged)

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
