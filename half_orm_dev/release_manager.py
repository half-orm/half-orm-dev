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
from typing import Optional, Tuple, List, Dict

import click

from git.exc import GitCommandError
from packaging.version import Version
from half_orm_dev.decorators import with_dynamic_branch_lock
from half_orm import utils
from half_orm_dev.release_file import ReleaseFile
from half_orm_dev.errors import ReleaseFileError, ReleaseManagerError, ReleaseVersionError
from half_orm_dev.prod_merge import ProdMerge
from half_orm_dev.production import Production
from half_orm_dev.promotion import Promotion
from half_orm_dev.release_context import ReleaseContext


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

    # ── release files and replay of the patches (release_context.py) ─────

    @cached_property
    def context(self) -> ReleaseContext:
        "The releases as recorded in .hop/, and the replay of their patches."
        return ReleaseContext(self._repo)

    def _get_production_version(self) -> str:
        "See ReleaseContext._get_production_version()."
        return self.context._get_production_version()

    def get_production_version_on_ho_prod(self) -> Optional[str]:
        "See ReleaseContext.get_production_version_on_ho_prod()."
        return self.context.get_production_version_on_ho_prod()

    def get_releases_info_on_ho_prod(self) -> Optional[Dict]:
        "See ReleaseContext.get_releases_info_on_ho_prod()."
        return self.context.get_releases_info_on_ho_prod()

    def _get_label_files(self, version: str, label: str) -> List[Path]:
        "See ReleaseContext._get_label_files()."
        return self.context._get_label_files(version, label)

    def read_release_patches(self, filename: str) -> List[str]:
        "See ReleaseContext.read_release_patches()."
        return self.context.read_release_patches(filename)

    def releases_in_preparation(self) -> List[str]:
        "See ReleaseContext.releases_in_preparation()."
        return self.context.releases_in_preparation()

    def restore_to_release(self, version: str) -> None:
        "See ReleaseContext.restore_to_release()."
        self.context.restore_to_release(version)

    def release_of_patch(self, patch_id: str) -> Optional[str]:
        "See ReleaseContext.release_of_patch()."
        return self.context.release_of_patch(patch_id)

    def get_release_context_patches(self, version: str) -> List[Tuple[str, str]]:
        "See ReleaseContext.get_release_context_patches()."
        return self.context.get_release_context_patches(version)

    # ── production servers (production.py) ───────────────────────────────

    @cached_property
    def production(self) -> Production:
        "upgrade and rollback of a production database."
        return Production(self._repo, self.context)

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

    # ── promotion (promotion.py), quick-fix (prod_merge.py) ──────────────

    @cached_property
    def promotion(self) -> Promotion:
        "Promotion of a release: candidate, production, hotfix."
        return Promotion(self._repo, self.context, self.prod_merge)

    @cached_property
    def prod_merge(self) -> ProdMerge:
        "ho-prod merged into the releases in preparation; quick-fix."
        return ProdMerge(self._repo, self.context)

    def promote_to_rc(self) -> dict:
        "See Promotion.promote_to_rc()."
        return self.promotion.promote_to_rc()

    def promote_to_prod(self) -> dict:
        "See Promotion.promote_to_prod()."
        return self.promotion.promote_to_prod()

    def promote_to_hotfix(self) -> dict:
        "See Promotion.promote_to_hotfix()."
        return self.promotion.promote_to_hotfix()

    def quick_fix(self) -> dict:
        "See ProdMerge.quick_fix()."
        return self.prod_merge.quick_fix()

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
