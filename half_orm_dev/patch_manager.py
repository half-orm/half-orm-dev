"""
PatchManager module for half-orm-dev

Manages Patches/patch-name/ directory structure, SQL/Python files,
and README.md generation for the patch-centric workflow.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import time
from pathlib import Path
from typing import List, Dict, Optional, Tuple
from dataclasses import dataclass
import click
from git.exc import GitCommandError
from packaging.version import Version, InvalidVersion

from half_orm import utils
from half_orm_dev import constraints, modules, undefined_names
from half_orm_dev.release_file import ReleaseFile, ReleaseFileError
from half_orm_dev.venv_setup import sync_project_venv, VenvSetupError
from half_orm_dev.file_executor import (
    execute_sql_file, execute_sql_file_psql, execute_python_file,
    FileExecutionError
)
from .patch_validator import PatchValidator
from .decorators import with_dynamic_branch_lock


#: Branch of a patch in development (candidate of a release).
PATCH_BRANCH_PREFIX = "ho-patch/"
# A merged patch: its branch, kept until the release reaches production.
STAGED_BRANCH_PREFIX = "ho-staged/"
#: Branch of a detached patch: frozen, left out of the .hop/
#: sync, renamed back to ho-patch/ when the patch is attached again.
DETACHED_BRANCH_PREFIX = "ho-detached/"
#: Directory of the detached patches, under Patches/.
DETACHED_DIR = "detached"
#: Its name before 2.0.0a7 (#66). The migration renames it on ho-prod and
#: the active branches; a ho-detached/ branch, frozen, still has it.
# compat(2.0.0a7, #66): branches frozen before 2.0.0a7 have Patches/orphaned/.
LEGACY_DETACHED_DIR = "orphaned"


class PatchManagerError(Exception):
    """Base exception for PatchManager operations."""
    pass


class PatchStructureError(PatchManagerError):
    """Raised when patch directory structure is invalid."""
    pass


# What every patch README says after its title: the model is tested first.
PATCH_README_MODEL_TESTS = """
## Tests of the model

The constraints this patch adds or changes (`UNIQUE`, `CHECK`, foreign
keys, `EXCLUDE`, `NOT NULL`) are tested with it, without business code:
a row that breaks one is refused, by that constraint. Write them in
`tests/<schema>/<table>/test_<schema>_<table>_model.py`, next to the
generated test, with `half_orm.testing.rejected` and the `tx` fixture.
`patch apply` writes the constraints of each table in
`tests/<schema>/<table>/constraints.txt`, and lists those no test names.
"""


def patch_readme(patch_id: str, description: Optional[str] = None) -> str:
    """The README.md of a new patch: its title, its description if any, and
    the reminder to test the model."""
    content = f"# Patch {patch_id}\n"
    if description:
        content += f"\n{description}\n"
    return content + PATCH_README_MODEL_TESTS


@dataclass
class PatchFile:
    """Information about a file within a patch directory."""
    name: str
    path: Path
    extension: str
    is_sql: bool
    is_python: bool
    is_psql: bool
    exists: bool


@dataclass
class PatchStructure:
    """Complete structure information for a patch directory."""
    patch_id: str
    directory_path: Path
    readme_path: Path
    files: List[PatchFile]
    is_valid: bool
    validation_errors: List[str]


class PatchManager:
    """
    Manages patch directory structure and file operations.

    Handles creation, validation, and management of Patches/patch-name/
    directories following the patch-centric workflow specifications.

    Examples:
        # Create new patch directory
        patch_mgr = PatchManager(repo)
        patch_mgr.create_patch_directory("456-user-authentication")

        # Validate existing patch
        structure = patch_mgr.get_patch_structure("456-user-authentication")
        if not structure.is_valid:
            print(f"Validation errors: {structure.validation_errors}")

        # Apply patch files in order
        patch_mgr.apply_patch_files("456-user-authentication")
    """

    def __init__(self, repo):
        """
        Initialize PatchManager manager.

        Args:
            repo: Repository instance providing base_dir and configuration

        Raises:
            PatchManagerError: If repository is invalid
        """
        # Validate repository is not None
        if repo is None:
            raise PatchManagerError("Repository cannot be None")

        # Validate repository has required attributes
        required_attrs = ['base_dir', 'devel', 'name']
        for attr in required_attrs:
            if not hasattr(repo, attr):
                raise PatchManagerError(f"Repository is invalid: missing '{attr}' attribute")

        # Validate base directory exists and is a directory
        if repo.base_dir is None:
            raise PatchManagerError("Repository is invalid: base_dir cannot be None")

        base_path = Path(repo.base_dir)
        if not base_path.exists():
            raise PatchManagerError(f"Base directory does not exist: {repo.base_dir}")

        if not base_path.is_dir():
            raise PatchManagerError(f"Base directory is not a directory: {repo.base_dir}")

        # Store repository reference and paths
        self._repo = repo
        self._base_dir = str(repo.base_dir)
        self._schema_patches_dir = base_path / "Patches"
        self._releases_dir = Path(repo.releases_dir)

        # Store repository name
        self._repo_name = repo.name

        # Ensure Patches directory exists
        try:
            schema_exists = self._schema_patches_dir.exists()
        except PermissionError:
            raise PatchManagerError(f"Permission denied: cannot access Patches directory")

        if not schema_exists:
            try:
                self._schema_patches_dir.mkdir(parents=True, exist_ok=True)
            except PermissionError:
                raise PatchManagerError(f"Permission denied: cannot create Patches directory")
            except OSError as e:
                raise PatchManagerError(f"Failed to create Patches directory: {e}")

        # Validate Patches is a directory
        try:
            if not self._schema_patches_dir.is_dir():
                raise PatchManagerError(f"Patches exists but is not a directory: {self._schema_patches_dir}")
        except PermissionError:
            raise PatchManagerError(f"Permission denied: cannot access Patches directory")

        # Initialize PatchValidator
        self._validator = PatchValidator()

        # Cache for patch status map (lazy loaded)
        self._patch_status_map: Optional[Dict[str, Dict]] = None

    def create_patch_directory(self, patch_id: str) -> Path:
        """
        Create complete patch directory structure.

        Creates Patches/patch-name/ directory with minimal README.md template
        following the patch-centric workflow specifications.

        Args:
            patch_id: Patch identifier (validated and normalized)

        Returns:
            Path to created patch directory

        Raises:
            PatchManagerError: If directory creation fails
            PatchStructureError: If patch directory already exists

        Examples:
            # Create with numeric ID
            path = patch_mgr.create_patch_directory("456")
            # Creates: Patches/456/ with README.md

            # Create with full ID
            path = patch_mgr.create_patch_directory("456-user-auth")
            # Creates: Patches/456-user-auth/ with README.md
        """
        # Validate patch ID format
        try:
            patch_info = self._validator.validate_patch_id(patch_id)
        except Exception as e:
            raise PatchManagerError(f"Invalid patch ID: {e}")

        # Get patch directory path
        patch_path = self.get_patch_directory_path(patch_info.normalized_id)

        # Check if directory already exists (handle permission errors)
        try:
            path_exists = patch_path.exists()
        except PermissionError:
            raise PatchManagerError(f"Permission denied: cannot access patch directory {patch_info.normalized_id}")

        if path_exists:
            raise PatchStructureError(f"Patch directory already exists: {patch_info.normalized_id}")

        # Create the patch directory
        try:
            patch_path.mkdir(parents=True, exist_ok=False)
        except PermissionError:
            raise PatchManagerError(f"Permission denied: cannot create patch directory {patch_info.normalized_id}")
        except OSError as e:
            raise PatchManagerError(f"Failed to create patch directory {patch_info.normalized_id}: {e}")

        # Create minimal README.md template
        try:
            readme_content = patch_readme(patch_info.normalized_id)
            readme_path = patch_path / "README.md"
            readme_path.write_text(readme_content, encoding='utf-8')
        except Exception as e:
            # If README creation fails, clean up the directory
            try:
                shutil.rmtree(patch_path)
            except OSError:
                pass  # Best effort cleanup
            raise PatchManagerError(f"Failed to create README.md for patch {patch_info.normalized_id}: {e}")

        return patch_path

    def get_patch_structure(self, patch_id: str, status: Optional[str] = None) -> PatchStructure:
        """
        Analyze and validate patch directory structure.

        Examines Patches/patch-name/ directory and returns complete
        structure information including file validation and ordering.

        Args:
            patch_id: Patch identifier to analyze
            status: Optional status ("candidate", "staged", "detached")
                    pinning which directory to read, instead of letting
                    the filesystem decide

        Returns:
            PatchStructure with complete analysis results

        Examples:
            structure = patch_mgr.get_patch_structure("456-user-auth")

            if structure.is_valid:
                print(f"Patch has {len(structure.files)} files")
                for file in structure.files:
                    print(f"  {file.order:02d}_{file.name}")
            else:
                print(f"Errors: {structure.validation_errors}")
        """
        # Get patch directory path
        patch_path = self.get_patch_directory_path(patch_id, status)
        readme_path = patch_path / "README.md"

        # Use validate_patch_structure for basic validation
        is_valid, validation_errors = self.validate_patch_structure(patch_id, status)

        # If basic validation fails, return structure with errors
        if not is_valid:
            return PatchStructure(
                patch_id=patch_id,
                directory_path=patch_path,
                readme_path=readme_path,
                files=[],
                is_valid=False,
                validation_errors=validation_errors
            )

        # Analyze files in the patch directory
        patch_files = []

        try:
            # Get all files in lexicographic order (excluding README.md)
            all_items = sorted(patch_path.iterdir(), key=lambda x: x.name.lower())
            executable_files = [item for item in all_items if item.is_file() and item.name != "README.md"]

            for item in executable_files:
                # Create PatchFile object
                extension = item.suffix.lower().lstrip('.')
                is_sql = extension == 'sql'
                is_python = extension in ['py', 'python']
                is_psql = extension == 'psql'

                patch_file = PatchFile(
                    name=item.name,
                    path=item,
                    extension=extension,
                    is_sql=is_sql,
                    is_python=is_python,
                    is_psql=is_psql,
                    exists=True
                )

                patch_files.append(patch_file)

        except PermissionError:
            # If we can't read directory contents, mark as invalid
            validation_errors.append(f"Permission denied: cannot read patch directory contents")
            is_valid = False

        # Create and return PatchStructure
        return PatchStructure(
            patch_id=patch_id,
            directory_path=patch_path,
            readme_path=readme_path,
            files=patch_files,
            is_valid=is_valid,
            validation_errors=validation_errors
        )

    def validate_patch_structure(
        self, patch_id: str, status: Optional[str] = None
    ) -> Tuple[bool, List[str]]:
        """
        Validate patch directory structure and contents.

        Performs minimal validation following KISS principle:
        - Directory exists and accessible

        Developers have full flexibility for patch content and structure.

        Args:
            patch_id: Patch identifier to validate
            status: Optional status ("candidate", "staged", "detached")
                    pinning which directory to check

        Returns:
            Tuple of (is_valid, list_of_errors)

        Examples:
            is_valid, errors = patch_mgr.validate_patch_structure("456-user-auth")

            if not is_valid:
                for error in errors:
                    print(f"Validation error: {error}")
        """
        errors = []

        # Get patch directory path
        patch_path = self.get_patch_directory_path(patch_id, status)

        # Minimal validation: directory exists and is accessible
        try:
            if not patch_path.exists():
                errors.append(f"Patch directory does not exist: {patch_id}")
            elif not patch_path.is_dir():
                errors.append(f"Path is not a directory: {patch_path}")
        except PermissionError:
            errors.append(f"Permission denied: cannot access patch directory {patch_id}")

        # Return validation results
        is_valid = len(errors) == 0
        return is_valid, errors

    def _commit_and_sync_merge(self, patch_id: str, version: str, message: str) -> None:
        """patch merge, before 2.1: the move to Patches/staged/ committed on
        the release branch and synced, with .hop/, to every active branch;
        all pushed at the end, or every branch reset."""
        original_branch = self._repo.hgit.branch
        modified_branches = []
        original_shas = {}

        try:
            # 7a. Save SHA of all active branches for potential rollback
            branches_status = self._repo.hgit.get_active_branches_status()
            all_branches = ['ho-prod']
            all_branches.extend([b['name'] for b in branches_status.get('release_branches', [])])
            all_branches.extend([b['name'] for b in branches_status.get('patch_branches', [])])

            for branch in all_branches:
                if self._repo.hgit.branch_exists(branch):
                    try:
                        sha = self._repo.hgit._HGit__git_repo.git.rev_parse(branch)
                        original_shas[branch] = sha
                    except Exception:
                        pass

            # 7b. Commit and sync locally (no push yet)

            # Propagate the patch directory along with the release file
            # that references it. Rebuilding the release context replays
            # every staged patch, so a branch told "this patch is staged"
            # needs the files to replay - and needs the stale candidate
            # copy gone, since it predates whatever the patch became when
            # it was merged.
            self._repo.commit_and_sync_to_active_branches(
                message=message,
                files=[f"Patches/staged/{patch_id}"],
                removed_files=[f"Patches/{patch_id}"],
                defer_push=True,
                modified_branches=modified_branches
            )

            # 7c. COMMIT POINT: Push all modified branches atomically
            for branch in modified_branches:
                self._repo.push_synced_branch(branch)

        except Exception as e:
            # ROLLBACK: Reset all branches to original state
            click.echo(f"⚠️  Transaction failed, rolling back...")
            for branch, original_sha in original_shas.items():
                try:
                    self._repo.hgit.checkout(branch)
                    self._repo.hgit._HGit__git_repo.git.reset('--hard', original_sha)
                except Exception as rollback_error:
                    click.echo(f"  Warning: Failed to rollback {branch}: {rollback_error}")

            # Return to original branch
            try:
                self._repo.hgit.checkout(original_branch)
            except Exception:
                pass

            raise PatchManagerError(f"Failed to commit/push changes (rolled back): {e}") from e

    def _publish_merge(self, patch_id: str, version: str, release_branch: str,
                       release_head: str, patch_branch_name: str, message: str) -> None:
        """patch merge, since 2.1 (#93): the move to Patches/staged/
        committed on the release branch, published with the release file
        (ho-state) and the patch branch, renamed ho-staged/<id> with the
        commits not pushed yet (#94), in one atomic push. Nothing goes to the
        other branches: patch apply reads the merged patches on the release
        branch.

        Refused (someone pushed meanwhile): the release branch is reset to
        release_head, .hop/ to origin/ho-state, and the patch branch
        checked out again; nothing was published.
        """
        from half_orm_dev.git_transaction import GitTransactionError, LocalUpdateError
        git = self._repo.hgit._HGit__git_repo.git
        git.add('--all', '--', f"Patches/staged/{patch_id}")
        git.rm('-r', '-q', '--cached', '--ignore-unmatch', '--', f"Patches/{patch_id}")
        self._repo.hgit.commit('-m', message)
        tx = self._repo.transaction()
        try:
            tx.update(release_branch, git.rev_parse('HEAD'))
            # What was merged and validated is the local branch. update(), not
            # create(): a ho-staged/<id> left by an earlier merge is replaced
            # (merge_patch checked that it holds nothing of its own).
            tx.update(f"{STAGED_BRANCH_PREFIX}{patch_id}", tx.local_sha(patch_branch_name))
            if tx.remote_sha(patch_branch_name):
                tx.delete(patch_branch_name)
            self._repo.hop_state.add_to(tx, message.split('\n', 1)[0].replace('[HOP] ', ''))
            tx.publish(end_on=release_branch)
            if self._repo.hgit.branch_exists(patch_branch_name):
                # Gone from the origin already: only the local one was left.
                self._repo.hgit.delete_local_branch(patch_branch_name)
        except LocalUpdateError as e:
            # The merge is published: nothing to roll back. .hop/ follows
            # what this clone knows of the origin, so that nothing is published again.
            self._repo.hop_state.refresh()
            click.echo(f"⚠️  Warning: {e}")
        except GitTransactionError as e:
            git.reset('--hard', release_head)
            self._repo.hop_state.refresh()
            try:
                self._repo.hgit.checkout(patch_branch_name)
            except GitCommandError:
                pass
            raise PatchManagerError(
                f"Failed to publish the merge of {patch_id} (nothing was published, "
                f"{release_branch} is unchanged): {e}") from e

    def apply_patch_complete_workflow(
        self, patch_id: str, from_dump: Optional[Path] = None
    ) -> dict:
        """
        Apply patch with full release context.

        Workflow:
        1. Restore DB from production baseline (schema.sql + data-X.Y.Z.sql)
        2. Apply all staged patches of the release context in order
        3. Apply current patch
        4. Generate Python code

        If from_dump is provided:
        1. Restore DB from dump file (data already present)
        2. Apply only the current patch
        3. Generate Python code

        Args:
            patch_id: Patch identifier
            from_dump: Optional path to pg_dump SQL file to restore from
                      instead of schema.sql. Useful for testing with prod data.

        Examples:
            apply_patch_complete_workflow("999")
            # Execution:
            # 1. Restore DB from schema.sql (prod)
            # 2. Apply all staged patches
            # 3. Apply 999
            # 4. Generate code

            # With dump file:
            apply_patch_complete_workflow("999", from_dump=Path("prod_dump.sql"))
            # Execution:
            # 1. Restore DB from prod_dump.sql
            # 2. Apply 999
            # 3. Generate code
        """

        try:
            applied_release_files = []
            applied_current_files = []
            patch_was_in_release = False
            used_dump = False
            release_version = None

            # If from_dump is provided, use simplified workflow
            if from_dump:
                # Restore from dump file (data already present)
                self._repo.restore_database_from_dump(from_dump)
                used_dump = True

                # Apply only the current patch
                files = self.apply_patch_files(patch_id, self._repo.model)
                applied_current_files = files

            else:
                # Standard workflow: rebuild from the production baseline,
                # then replay the release context on top of it.
                self._repo.restore_database_from_schema()

                # The release context of the patch's own release: the
                # releases in preparation up to it, each patch once (#73).
                release_manager = self._repo.release_manager
                release_version = (release_manager.release_of_patch(patch_id)
                                   or release_manager.get_next_release_version())
                context = (release_manager.get_release_context_patches(release_version)
                           if release_version else [])
                release_patches = [patch for patch, _ in context]

                # On a patch branch, the merged patches are read on their
                # release branch (#93): patch merge copies nothing to the
                # patch branches any more.
                self._staged_sources = self._staged_from_release_branches(context)
                try:
                    for patch, version in context:
                        self._check_staged_patch_available(patch, version)

                    # Read them from Patches/staged/ explicitly: a branch cut
                    # while one of them was still a candidate may keep an
                    # outdated copy at Patches/{id}, which the
                    # filesystem-first resolution would prefer.
                    for patch in release_patches:
                        if patch == patch_id:
                            patch_was_in_release = True
                        files = self.apply_patch_files(patch, self._repo.model, status="staged")
                        applied_release_files.extend(files)
                finally:
                    self._release_staged_sources()

                # If current patch not in release (candidate), apply it now
                if not patch_was_in_release:
                    files = self.apply_patch_files(patch_id, self._repo.model)
                    applied_current_files = files

            # Generate Python code
            # Track generated files
            package_dir = Path(self._base_dir) / self._repo_name
            files_before = set()
            if package_dir.exists():
                files_before = set(package_dir.rglob('*.py'))

            modules.generate(self._repo)

            files_after = set()
            if package_dir.exists():
                files_after = set(package_dir.rglob('*.py'))

            generated_files = [str(f.relative_to(self._base_dir)) for f in files_after]

            release_branch = None
            if not from_dump and release_version:
                release_branch = f"ho-release/{release_version}"

            # Return success
            return {
                'constraints_warning': self.constraints_warning(release_branch),
                'undefined_names': undefined_names.report(
                    undefined_names.check_repository(self._base_dir)),
                'patch_id': patch_id,
                'applied_release_files': applied_release_files,
                'applied_current_files': applied_current_files,
                'patch_was_in_release': patch_was_in_release,
                'generated_files': generated_files,
                'used_dump': used_dump,
                'from_dump': str(from_dump) if from_dump else None,
                'status': 'success',
                'error': None
            }

        except PatchManagerError:
            self._repo.restore_database_from_schema()
            raise

        except Exception as e:
            self._repo.restore_database_from_schema()
            raise PatchManagerError(
                f"Apply patch workflow failed for {patch_id}: {e}"
            ) from e

    def apply_patch_files(
        self, patch_id: str, database_model, status: Optional[str] = None
    ) -> List[str]:
        """
        Apply all patch files in correct order.

        Executes SQL files and Python scripts from patch directory in
        lexicographic order. Integrates with halfORM modules.py for
        code generation after schema changes.

        Args:
            patch_id: Patch identifier to apply
            database_model: halfORM Model instance for SQL execution
            status: Optional status ("candidate", "staged", "detached")
                    pinning which directory to apply from

        Returns:
            List of applied filenames in execution order

        Raises:
            PatchManagerError: If patch application fails

        Examples:
            applied_files = patch_mgr.apply_patch_files("456-user-auth", repo.model)

            # Returns: ["01_create_users.sql", "02_add_indexes.sql", "03_permissions.py"]
            # After execution:
            # - Schema changes applied to database
            # - halfORM code regenerated via modules.py integration
            # - Business logic stubs created if needed
        """
        applied_files = []

        # Get patch structure
        structure = self.get_patch_structure(patch_id, status)

        # Validate patch is valid
        if not structure.is_valid:
            error_msg = "; ".join(structure.validation_errors)
            raise PatchManagerError(f"Cannot apply invalid patch {patch_id}: {error_msg}")

        # The project's .venv gets the dependencies of the code being
        # applied before any script runs, and runs its Python scripts.
        try:
            venv_python = sync_project_venv(Path(self._base_dir))
        except VenvSetupError as e:
            raise PatchManagerError(str(e)) from e

        # Apply files in lexicographic order
        for patch_file in structure.files:
            if patch_file.is_sql:
                click.echo(f"  • {patch_file.name}")
                try:
                    execute_sql_file(patch_file.path, database_model)
                except FileExecutionError as e:
                    raise PatchManagerError(str(e)) from e
                applied_files.append(patch_file.name)
            elif patch_file.is_psql:
                click.echo(f"  • {patch_file.name} (psql)")
                try:
                    execute_sql_file_psql(patch_file.path, self._repo.database, self._repo.database_name)
                except FileExecutionError as e:
                    raise PatchManagerError(str(e)) from e
                applied_files.append(patch_file.name)
            elif patch_file.is_python:
                click.echo(f"  • {patch_file.name}")
                try:
                    # The script runs from the patch directory: the root
                    # goes on its PYTHONPATH so it can import the project's
                    # package, as bootstrap scripts already can.
                    output = execute_python_file(
                        patch_file.path, project_root=Path(self._base_dir),
                        python=venv_python)
                    if output:
                        print(f"Python output from {patch_file.name}: {output}")
                except FileExecutionError as e:
                    raise PatchManagerError(str(e)) from e
                applied_files.append(patch_file.name)
            # Other file types are ignored (not executed)

        return applied_files

    # ========================================================================
    # PATCH STATUS MAP (cache for directory resolution)
    # ========================================================================

    def get_patch_status_map(self) -> Dict[str, Dict]:
        """
        Get cached patch status map, building it if needed.

        Returns:
            Dict mapping patch_id to status info:
            {
                "123-auth": {"status": "staged", "version": "0.1.0", "merge_commit": "abc123"},
                "456-feature": {"status": "candidate", "version": "0.2.0"},
                "789-delayed": {"status": "detached"}
            }
        """
        if self._patch_status_map is None:
            self._patch_status_map = self._build_patch_status_map()
        return self._patch_status_map

    def _add_patch_to_status_cache(self, patch_id: str, status: str, version: str) -> None:
        """Add a patch to the status cache without rebuilding."""
        if self._patch_status_map is None:
            self._patch_status_map = self._build_patch_status_map()
        self._patch_status_map[patch_id] = {"status": status, "version": version}

    def _update_patch_status_cache(self, patch_id: str, status: str, merge_commit: Optional[str] = None) -> None:
        """Update a patch's status in the cache without rebuilding."""
        if self._patch_status_map is None:
            self._patch_status_map = self._build_patch_status_map()
        if patch_id in self._patch_status_map:
            self._patch_status_map[patch_id]["status"] = status
            if merge_commit:
                self._patch_status_map[patch_id]["merge_commit"] = merge_commit

    def _build_patch_status_map(self) -> Dict[str, Dict]:
        """
        Build complete map of all patches and their status.

        Reads from:
        - TOML files: development releases with candidate/staged status
        - TXT files: production releases (all staged)
        - Filesystem: patches not in any file are detached

        Returns:
            Dict mapping patch_id to status info
        """
        patch_map = {}

        # 1. TOML files (development releases)
        for toml_file in self._releases_dir.glob("*-patches.toml"):
            version = toml_file.stem.replace('-patches', '')
            try:
                release_file = ReleaseFile(version, self._releases_dir)
                for patch_id in release_file.get_patches():
                    patch_map[patch_id] = {
                        "status": release_file.get_patch_status(patch_id),
                        "version": version,
                        "merge_commit": release_file.get_merge_commit(patch_id)
                    }
            except ReleaseFileError:
                # Skip invalid files
                continue

        # 2. TXT files (production releases)
        for txt_file in self._releases_dir.glob("*.txt"):
            if '-patches' in txt_file.stem:
                continue  # Skip TOML companion files
            version = txt_file.stem
            content = txt_file.read_text()
            for line in content.strip().split('\n'):
                patch_id = line.strip()
                if patch_id and not patch_id.startswith('#'):
                    if patch_id not in patch_map:
                        patch_map[patch_id] = {"status": "staged", "version": version}

        # 3. Scan subdirectories for staged/detached patches on filesystem
        # NOTE: Patches at root (Patches/) are considered "candidate" by default
        # and don't need to be in the cache. Only staged/ and detached/ are scanned.
        subdir_status = {
            self._schema_patches_dir / "staged": "staged",
            self._schema_patches_dir / DETACHED_DIR: "detached"
        }
        for subdir, status in subdir_status.items():
            try:
                if not subdir.exists():
                    continue
                for patch_dir in subdir.iterdir():
                    if patch_dir.is_dir() and patch_dir.name[0].isdigit():
                        if patch_dir.name not in patch_map:
                            patch_map[patch_dir.name] = {"status": status}
            except (PermissionError, OSError):
                continue

        return patch_map

    def get_patch_directory_path(self, patch_id: str, status: Optional[str] = None) -> Path:
        """
        Get path to patch directory based on status.

        Returns Path object for patch directory. Location depends on status:
        - candidate: Patches/{patch_id}/
        - staged: Patches/staged/{patch_id}/
        - detached: Patches/detached/{patch_id}/

        Args:
            patch_id: Patch identifier
            status: Optional status override ("candidate", "staged", "detached").
                    If None, uses status from cache.

        Returns:
            Path object for patch directory

        Examples:
            # Get current path (from cache)
            path = patch_mgr.get_patch_directory_path("456-user-auth")

            # Get path for specific status
            new_path = patch_mgr.get_patch_directory_path("456-user-auth", "staged")
        """
        normalized_patch_id = patch_id.strip() if patch_id else ""

        # If status is explicitly provided, return the expected path directly
        # (used for moving patches to new locations)
        if status is not None:
            if status == "staged":
                # Read on its release branch, while patch apply replays the
                # release context from a patch branch (#93).
                source = getattr(self, '_staged_sources', {}).get(normalized_patch_id)
                if source is not None:
                    return source
                return self._schema_patches_dir / "staged" / normalized_patch_id
            elif status == "detached":
                return self._schema_patches_dir / DETACHED_DIR / normalized_patch_id
            else:  # candidate
                return self._schema_patches_dir / normalized_patch_id

        # No status provided: check actual filesystem first
        # This handles git checkouts to older commits where patches may be
        # in different locations than the current status map indicates
        candidate_path = self._schema_patches_dir / normalized_patch_id
        staged_path = self._schema_patches_dir / "staged" / normalized_patch_id
        detached_path = self._schema_patches_dir / DETACHED_DIR / normalized_patch_id

        # Helper to safely check if path exists (handles PermissionError)
        def _path_exists(path: Path) -> bool:
            try:
                return path.exists()
            except PermissionError:
                return False

        # Return the first existing path
        if _path_exists(candidate_path):
            return candidate_path
        if _path_exists(staged_path):
            return staged_path
        if _path_exists(detached_path):
            return detached_path

        # No existing path found: fall back to cache-based resolution
        status_map = self.get_patch_status_map()
        cached_status = status_map.get(normalized_patch_id, {}).get("status", "candidate")

        if cached_status == "staged":
            return staged_path
        elif cached_status == "detached":
            return detached_path
        else:
            return candidate_path

    def _fetch_from_remote(self) -> None:
        """
        Fetch all references from remote before patch creation.

        Updates local knowledge of remote state including:
        - Remote branches (ho-prod, ho-patch/*)
        - Remote tags (ho-patch/{number} reservation tags)
        - All other remote references

        This ensures patch creation is based on the latest remote state and
        prevents conflicts with recently created patches by other developers.

        Called early in create_patch() workflow to synchronize with remote
        before checking patch number availability.

        Raises:
            PatchManagerError: If fetch fails (network, auth, etc.)

        Examples:
            self._fetch_from_remote()
            # Local git now has up-to-date view of remote
            # Can accurately check tag/branch availability
        """
        try:
            self._repo.hgit.fetch_from_origin()
        except Exception as e:
            raise PatchManagerError(
                f"Failed to fetch from remote: {e}\n"
                f"Cannot synchronize with remote repository.\n"
                f"Check network connection and remote access."
            )

    def _create_local_tag(self, patch_id: str, description: Optional[str] = None) -> None:
        """
        Create local git tag without pushing to remote.

        Creates tag ho-patch/{number} pointing to current HEAD (which should be
        the commit containing the Patches/ directory). Tag is created locally only;
        push happens separately as the atomic reservation operation.

        Args:
            patch_id: Patch identifier (e.g., "456-user-auth")
            description: Optional description for tag message

        Raises:
            PatchManagerError: If tag creation fails

        Examples:
            self._create_local_tag("456-user-auth")
            # Creates local tag: ho-patch/456 with message "Patch 456 reserved"

            self._create_local_tag("456-user-auth", "Add user authentication")
            # Creates local tag: ho-patch/456 with message "Patch 456: Add user authentication"
        """
        # Extract patch number
        patch_number = patch_id.split('-')[0]
        tag_name = f"ho-patch/{patch_number}"

        # Create tag message
        if description:
            tag_message = f"Patch {patch_number}: {description}"
        else:
            tag_message = f"Patch {patch_number} reserved"

        try:
            # Create tag locally (no push)
            self._repo.hgit.create_tag(tag_name, tag_message)
        except Exception as e:
            raise PatchManagerError(
                f"Failed to create local tag {tag_name}: {e}"
            )

    def _push_tag_to_reserve_number(self, patch_id: str) -> None:
        """
        Push tag to remote for atomic global reservation.

        This is the point of no return in the patch creation workflow. Once the
        tag is successfully pushed, the patch number is reserved globally and
        cannot be rolled back. This must happen BEFORE pushing the branch to
        prevent race conditions between developers.

        Tag-first strategy prevents race conditions:
        - Developer A pushes tag ho-patch/456 → reservation complete
        - Developer B fetches tags, sees 456 reserved → cannot create
        - Developer A pushes branch → content available

        vs. branch-first (problematic):
        - Developer A pushes branch → visible but not reserved
        - Developer B checks (no tag yet) → appears available
        - Developer B creates patch → conflict when pushing tag

        Args:
            patch_id: Patch identifier (e.g., "456-user-auth")

        Raises:
            PatchManagerError: If tag push fails

        Examples:
            self._push_tag_to_reserve_number("456-user-auth")
            # Pushes tag ho-patch/456 to remote
            # After this succeeds, patch number is globally reserved
        """
        # Extract patch number
        patch_number = patch_id.split('-')[0]
        tag_name = f"ho-patch/{patch_number}"

        try:
            # Push tag to reserve globally (ATOMIC OPERATION)
            self._repo.hgit.push_tag(tag_name)
        except Exception as e:
            raise PatchManagerError(
                f"Failed to push reservation tag {tag_name}: {e}\n"
                f"Patch number reservation failed."
            )

    def _push_branch_to_remote(self, branch_name: str, retry_count: int = 3) -> None:
        """
        Push branch to remote with automatic retry on failure.

        Attempts to push branch to remote with exponential backoff retry strategy.
        If tag was already pushed successfully, branch push failure is not critical
        as the patch number is already reserved. Retries help handle transient
        network issues.

        Retry strategy:
        - Attempt 1: immediate
        - Attempt 2: 1 second delay
        - Attempt 3: 2 seconds delay
        - Attempt 4: 4 seconds delay (if retry_count allows)

        Args:
            branch_name: Full branch name (e.g., "ho-patch/456-user-auth")
            retry_count: Number of retry attempts (default: 3)

        Raises:
            PatchManagerError: If all retry attempts fail

        Examples:
            self._push_branch_to_remote("ho-patch/456-user-auth")
            # Tries to push branch, retries up to 3 times with backoff

            self._push_branch_to_remote("ho-patch/456-user-auth", retry_count=5)
            # Custom retry count for unreliable networks
        """
        last_error = None

        for attempt in range(retry_count):
            try:
                # Attempt to push branch
                self._repo.hgit.push_branch(branch_name, set_upstream=True)
                return  # Success!

            except Exception as e:
                last_error = e

                # If not last attempt, wait before retry
                if attempt < retry_count - 1:
                    delay = 2 ** attempt  # Exponential backoff: 1, 2, 4 seconds
                    time.sleep(delay)

        # All retries failed
        raise PatchManagerError(
            f"Failed to push branch {branch_name} after {retry_count} attempts: {last_error}\n"
            "Check network connection and remote access permissions."
        )

    def _update_readme_with_description(
        self,
        patch_dir: Path,
        patch_id: str,
        description: str
    ) -> None:
        """
        Update README.md in patch directory with description.

        Helper method to update the README.md file with user-provided description.
        Separated from main workflow for clarity and testability.

        Args:
            patch_dir: Path to patch directory
            patch_id: Patch identifier for README header
            description: Description text to add

        Raises:
            PatchManagerError: If README update fails

        Examples:
            patch_dir = Path("Patches/456-user-auth")
            self._update_readme_with_description(
                patch_dir,
                "456-user-auth",
                "Add user authentication system"
            )
            # Updates README.md with description
        """
        try:
            readme_path = patch_dir / "README.md"
            readme_content = patch_readme(patch_id, description)
            readme_path.write_text(readme_content, encoding='utf-8')

        except Exception as e:
            raise PatchManagerError(
                f"Failed to update README for patch {patch_id}: {e}"
            )


    def _rollback_patch_creation(
        self,
        initial_branch: str,
        branch_name: str,
        patch_id: str,
        patch_dir: Optional[Path] = None,
        commit_created: bool = False  # DEFAULT: False pour rétrocompatibilité
    ) -> None:
        """
        Rollback patch creation to initial state on failure.

        Performs complete cleanup of all local changes made during patch creation
        when an error occurs BEFORE the tag is pushed to remote. This ensures a
        clean repository state for retry.

        UPDATED FOR NEW WORKFLOW (v0.17.2+): Patches/ directories are now created
        on patch branches only, not on ho-release. The rollback must handle:
        - Commit on ho-release (only patches file metadata)
        - Potential commit on patch branch (Patches/ directory)
        - Potential branch not yet created

        Rollback operations (best-effort, continues on individual failures):
        1. Try to checkout patch branch if exists and remove Patches/ directory
        2. Return to initial branch (ho-release)
        3. Reset commit if it was created (git reset --hard HEAD~1)
        4. Delete patch branch if it was created
        5. Delete patch tag (local)

        Note: This method is only called when tag push has NOT succeeded yet.
        Once tag is pushed, rollback is not performed as the patch number is
        already globally reserved.

        Args:
            initial_branch: Branch to return to (usually "ho-release/X.Y.Z")
            branch_name: Patch branch name (e.g., "ho-patch/456-user-auth")
            patch_id: Patch identifier for tag/directory cleanup
            patch_dir: Path to patch directory if it was created (may be on branch)
            commit_created: Whether commit was created on ho-release (metadata)

        Examples:
            # NEW WORKFLOW (v0.17.2+): Rollback with metadata commit on ho-release
            self._rollback_patch_creation(
                "ho-release/0.17.0",
                "ho-patch/456-user-auth",
                "456-user-auth",
                Path("Patches/456-user-auth"),  # Created on branch
                commit_created=True  # Metadata commit on ho-release
            )
            # Cleans patch branch, reverts metadata commit on ho-release
        """
        # Best-effort cleanup - continue even if individual operations fail

        # Track which branch we're currently on for cleanup
        current_branch = None
        try:
            current_branch = self._repo.hgit.branch
        except TypeError:
            # active_branch raises TypeError when HEAD is detached
            pass

        # 1. If patch directory exists, delete it (wherever it is)
        # In new workflow, it may be on patch branch or not created yet
        if patch_dir and patch_dir.exists():
            try:
                shutil.rmtree(patch_dir)
            except OSError:
                # Directory deletion may fail (permissions, etc.) - continue
                pass

        # 2. Ensure we're on initial branch (ho-release)
        try:
            self._repo.hgit.checkout(initial_branch)
        except GitCommandError:
            # Continue cleanup even if checkout fails
            pass

        # 3. Reset commit if it was created on ho-release (metadata commit)
        if commit_created:
            try:
                # Hard reset to remove the commit
                # Using git reset --hard HEAD~1
                self._repo.hgit._HGit__git_repo.git.reset('--hard', 'HEAD~1')
            except GitCommandError:
                # Continue cleanup even if reset fails
                pass

        # 4. Delete patch branch (may not exist if failure before branch creation)
        try:
            self._repo.hgit.delete_local_branch(branch_name)
        except GitCommandError:
            # Branch may not exist yet or deletion may fail - continue
            pass

        # 5. Delete local tag
        patch_number = patch_id.split('-')[0]
        tag_name = f"ho-patch/{patch_number}"
        try:
            self._repo.hgit.delete_local_tag(tag_name)
        except GitCommandError:
            # Tag may not exist yet or deletion may fail - continue
            pass

    def select_release_for_new_patch(
        self,
        patch_id: str,
        release: Optional[str] = None,
        new_release: Optional[str] = None,
        interactive: bool = False,
    ) -> str:
        """
        Choose the release a new patch goes into and check out its branch (#60).

        On ho-release/X.Y.Z without option, nothing changes: X.Y.Z. Otherwise:
        - `release`: that release in progress;
        - `new_release` (patch, minor or major): a release created for it;
        - interactively: the release of the current patch branch is offered
          first; otherwise the releases in progress are listed, or the
          creation of one is offered when there is none.

        Like a locked command, it first refuses after an interrupted
        operation ('hop recover') and syncs ho-prod. The patch number is
        checked next, before anything is created.

        Returns:
            The version of the release, whose branch is now checked out.

        Raises:
            PatchManagerError: number taken, unknown release, no choice
                possible without a terminal, or choice declined.
        """
        if release and new_release:
            raise PatchManagerError("--release and --new-release are mutually exclusive.")
        self._repo.sync_and_validate_ho_prod()
        try:
            normalized_id = self._validator.validate_patch_id(patch_id).normalized_id
        except Exception as e:
            raise PatchManagerError(f"Invalid patch ID: {e}")
        self._validate_repo_clean()
        self._validate_has_remote()
        self._check_patch_id_available(normalized_id)

        current_branch = self._repo.hgit.branch
        if release is None and new_release is None and current_branch.startswith("ho-release/"):
            return current_branch[len("ho-release/"):]

        release_mgr = self._repo.release_manager
        if new_release:
            return self._create_release_for_patch(new_release)

        in_progress = release_mgr.releases_in_preparation()
        if release is None:
            if not interactive:
                raise PatchManagerError(
                    "Not on a release branch: choose the release of the patch with\n"
                    "  --release X.Y.Z (a release in progress"
                    + (f": {', '.join(in_progress)}" if in_progress else ", there is none")
                    + ")\n  --new-release patch|minor|major (a new release)"
                )
            release = self._ask_release(current_branch, in_progress)
            if release in ('patch', 'minor', 'major'):
                return self._create_release_for_patch(release)

        if release not in in_progress:
            raise PatchManagerError(
                f"Release {release} is not in progress. "
                + (f"Releases in progress: {', '.join(in_progress)}."
                   if in_progress else "No release in progress: use --new-release.")
            )
        self._fetch_from_remote()
        self._repo.hgit.checkout(f"ho-release/{release}")
        return release

    def _create_release_for_patch(self, level: str) -> str:
        """Create a release of `level`; its branch is checked out."""
        from half_orm_dev.release_manager import ReleaseManagerError
        try:
            result = self._repo.release_manager.create_release(level)
        except ReleaseManagerError as e:
            raise PatchManagerError(f"Release creation failed: {e}")
        click.echo(f"✓ Created release {utils.Color.bold(result['version'])} "
                   f"(branch {result['branch']})")
        return result['version']

    def _ask_release(self, current_branch: str, in_progress: List[str]) -> str:
        """
        Ask which release the new patch goes into.

        Returns a version in progress, or a level (patch, minor, major)
        for a release to create.
        """
        if not in_progress:
            if not click.confirm("No release in progress. Create one?", default=True):
                raise PatchManagerError("Patch creation cancelled: no release.")
            return click.prompt(
                "Release level",
                type=click.Choice(['patch', 'minor', 'major']),
                default='patch',
            )

        if current_branch.startswith("ho-patch/"):
            other_id = current_branch[len("ho-patch/"):]
            info = self.get_patch_status_map().get(other_id, {})
            version = info.get('version')
            if info.get('status') in ('candidate', 'staged') and version in in_progress:
                if click.confirm(
                    f"Create the patch in release {version} (that of {other_id})?",
                    default=True,
                ):
                    return version

        if len(in_progress) == 1:
            if click.confirm(f"Create the patch in release {in_progress[0]}?", default=True):
                return in_progress[0]
            raise PatchManagerError("Patch creation cancelled: no release chosen.")

        click.echo("Releases in progress:")
        for i, version in enumerate(in_progress, 1):
            click.echo(f"  {i}. {version}")
        choice = click.prompt(
            "Release of the patch", type=click.IntRange(1, len(in_progress))
        )
        return in_progress[choice - 1]

    @with_dynamic_branch_lock(lambda self, patch_id, description=None, before=None: "ho-prod")
    def create_patch(self, patch_id: str, description: Optional[str] = None, before: Optional[str] = None) -> dict:
        """
        Create new patch with atomic tag-first reservation strategy.

        UPDATED WORKFLOW (v0.17.2+): Patches/ directories are now isolated to patch branches!

        Orchestrates the full patch creation workflow with transactional guarantees:
        1. Validates we're on ho-release/X.Y.Z branch
        2. Validates repository is clean
        3. Validates git remote is configured
        4. Validates and normalizes patch ID format
        5. **ACQUIRES DISTRIBUTED LOCK on ho-release/X.Y.Z** (30min timeout)
        6. Fetches all references from remote (branches + tags) - with lock
        7. Validates ho-release is synced with origin
        8. Checks patch number available via tag lookup (with up-to-date state)
        9. **Adds PATCH_ID to X.Y.Z-patches.toml** (metadata only)
        10. Commits metadata on ho-release/X.Y.Z "[HOP] Add patch #{patch_id} to %X.Y.Z candidates"
        11. Creates local tag ho-patch/{number} (points to metadata commit on ho-release)
        12. **Pushes tag to reserve number globally** ← POINT OF NO RETURN
        13. Pushes ho-release branch
        14. Syncs release files to ho-prod (non-critical)
        15. Creates ho-patch/PATCH_ID branch from current commit
        16. **Creates Patches/PATCH_ID/ directory ON PATCH BRANCH** (isolation!)
        17. Commits Patches/ directory on ho-patch/PATCH_ID "[HOP] Create patch directory for {patch_id}"
        18. Pushes branch to remote (with retry)
        19. **RELEASES LOCK** (always, even on error)

        Key improvement: Patches/ directories are now isolated to their patch branches,
        preventing pollution of ho-release with all patch directories.

        Transactional guarantees:
        - Failure before step 12 (tag push): Complete rollback to initial state
        - Success at step 12 (tag push): Patch reserved, no rollback even if branch push fails
        - Tag-first strategy prevents race conditions between developers
        - Remote fetch + sync validation ensures up-to-date base

        Race condition prevention:
        Tag pushed BEFORE branch ensures atomic reservation:
        - Dev A: Push tag → reservation complete
        - Dev B: Fetch tags → sees reservation → cannot create
        vs. branch-first approach allows conflicts

        Args:
            patch_id: Patch identifier (e.g., "456-user-auth")
            description: Optional description for README and commit message
            before: Optional patch ID to insert before in application order

        Returns:
            dict: Creation result with keys:
                - patch_id: Normalized patch identifier
                - branch_name: Created branch name
                - patch_dir: Path to patch directory (on patch branch)
                - on_branch: Current branch after checkout
                - version: Release version (e.g., "0.17.0")

        Raises:
            PatchManagerError: If validation fails or creation errors occur

        Examples:
            # On branch ho-release/0.17.0:
            result = patch_mgr.create_patch("456-user-auth")
            # Creates metadata on ho-release, Patches/ on ho-patch/456-user-auth

            result = patch_mgr.create_patch("456", "Add authentication")
            # With description for README and commits
        """
        # Step 1-3: Validate context
        release_branch = self._validate_on_ho_release()
        release_version = release_branch.replace("ho-release/", "")
        self._validate_repo_clean()
        self._validate_has_remote()

        # Step 4: Validate and normalize patch ID
        try:
            patch_info = self._validator.validate_patch_id(patch_id)
            normalized_id = patch_info.normalized_id
        except Exception as e:
            raise PatchManagerError(f"Invalid patch ID: {e}")
        lock_tag = None
        # Save initial state for rollback
        initial_branch = self._repo.hgit.branch  # Should be ho-release/X.Y.Z
        patch_dir = None
        commit_created = False
        tag_pushed = False
        modifications_started = False  # Track if we started making changes
        branch_name = f"ho-patch/{normalized_id}"
        try:
            # Step 6: Fetch all references from remote (branches + tags) - with lock held
            self._fetch_from_remote()

            # Step 6.5: Validate ho-release/X.Y.Z is synced with origin
            self._validate_branch_synced_with_origin(release_branch)

            # Step 7: Check patch number available (via tag, with up-to-date state)
            self._check_patch_id_available(normalized_id)

            if self._repo.state_is_shared:
                # 2.1 (#94): one atomic push, nothing to roll back.
                return self._create_patch_atomically(
                    normalized_id, release_branch, release_version, description, before)

            # === LOCAL OPERATIONS ON HO-RELEASE (rollback on failure) ===
            modifications_started = True  # From here, rollback is needed on failure

            # Step 8: Add patch to candidates.txt (only metadata on ho-release)
            self._add_patch_to_candidates(normalized_id, release_version, before=before)

            # Step 9: Commit patches file ON HO-RELEASE (without Patches/ directory)
            # Build commit message
            msg = f"[HOP] Add patch #{normalized_id} to %{release_version} candidates"
            if description:
                msg += f"\n\n{description}"

            # Commit using unified commit and sync (TOML file is in .hop/releases/)
            self._repo.commit_and_sync_to_active_branches(message=msg)
            commit_created = True  # Track that commit was made

            # Step 10: Create local tag (points to commit on ho-release without Patches/)
            self._create_local_tag(normalized_id, description)

            # === REMOTE OPERATIONS (point of no return) ===

            # Step 11: Push tag FIRST → ATOMIC RESERVATION
            self._push_tag_to_reserve_number(normalized_id)
            tag_pushed = True  # Tag pushed = point of no return
            # ✅ If we reach here: patch number globally reserved!

            # === BRANCH CREATION (after reservation) ===

            # Step 12: Create branch FROM current commit (after tag push)
            self._create_git_branch(branch_name)

            # Step 13: Push empty branch to remote FIRST (required by git hooks)
            # This allows the pre-commit hook to verify the branch exists on origin
            try:
                self._push_branch_to_remote(branch_name)
            except PatchManagerError as e:
                # Tag already pushed = success, just warn about branch
                click.echo(f"⚠️  Warning: Branch push failed after 3 attempts")
                click.echo(f"⚠️  Patch {normalized_id} is reserved (tag pushed successfully)")
                click.echo(f"⚠️  Push branch manually: git push -u origin {branch_name}")
                # Don't raise - tag pushed means success

            # Step 14: Create patch directory ON PATCH BRANCH ONLY (isolation!)
            patch_dir = self.create_patch_directory(normalized_id)
            self._repo.hgit.add(patch_dir)

            # Step 14b: Update README if description provided
            if description:
                self._update_readme_with_description(patch_dir, normalized_id, description)
                # Add the updated README to staging
                readme_path = patch_dir / "README.md"
                self._repo.hgit.add(readme_path)

            # Step 14c: Commit patch directory ON PATCH BRANCH
            # Now the pre-commit hook will find the branch on origin
            self._commit_patch_directory_to_branch(normalized_id, description)

            # Step 15: Push the commit
            try:
                self._repo.hgit.push()
            except Exception as e:
                # Commit was created, just warn about push failure
                click.echo(f"⚠️  Warning: Failed to push commit: {e}")
                click.echo(f"⚠️  Push manually: git push")

            # Note: Already on branch after _create_git_branch()

        except Exception as e:
            # Only rollback if tag NOT pushed yet AND modifications started
            # modifications_started=False means failure during validation (steps 1-7)
            # modifications_started=True means failure during creation (steps 8+)
            if not tag_pushed and modifications_started:
                self._rollback_patch_creation(
                    initial_branch,
                    branch_name,
                    normalized_id,
                    patch_dir,
                    commit_created=commit_created  # Pass commit status
                )
            raise PatchManagerError(f"Patch creation failed: {e}")

        # Return result
        return {
            'patch_id': normalized_id,
            'branch_name': branch_name,
            'patch_dir': patch_dir,
            'on_branch': branch_name,
            'version': release_version,  # NEW: include release version
        }

    def _create_patch_atomically(self, patch_id: str, release_branch: str, version: str,
                                 description: Optional[str], before: Optional[str]) -> dict:
        """Create a patch in one atomic push (#94).

        Published together, or not at all:
        - ho-state, with the patch added to the candidates of its release;
        - the tag ho-patch/<number>, which must not exist on the origin: it
          is the reservation of the number, and two developers taking the
          same number cannot both get it;
        - the branch ho-patch/<id>, from the release branch, with
          Patches/<id>/README.md.

        Nothing is checked out or committed before the origin has accepted
        all of it: on a refusal, .hop/ is brought back to origin/ho-state and
        the local tag is removed; the clone is as it was.
        """
        from half_orm_dev.git_transaction import (
            GitTransactionError, LocalUpdateError, PushRefusedError)
        number = patch_id.split('-')[0]
        tag_name = f"ho-patch/{number}"
        branch_name = f"ho-patch/{patch_id}"
        hgit = self._repo.hgit
        tx = self._repo.transaction()
        release_head = tx.local_sha(release_branch)

        self._add_patch_to_candidates(patch_id, version, before=before)
        readme = os.path.relpath(
            self.get_patch_directory_path(patch_id, "candidate") / "README.md", self._repo.base_dir)
        message = f"[HOP] Create patch directory for {patch_id}"
        if description:
            message += f"\n\n{description}"
        patch_commit = tx.commit(
            release_head, message, {readme: tx.blob(patch_readme(patch_id, description))})

        tag_created = False
        try:
            # An annotated tag, signed if the user's tags are: made by git
            # tag, on the release head, and only published with the rest.
            hgit.git_repo.git.tag(
                '-a', '-m',
                f"Patch {number}: {description}" if description else f"Patch {number} reserved",
                tag_name, release_head)
            tag_created = True
            tx.create_tag(tag_name, hgit.git_repo.git.rev_parse(f'refs/tags/{tag_name}'))
            tx.create(branch_name, patch_commit)
            self._repo.hop_state.add_to(tx, f"patch create {patch_id} → {version}")
            tx.publish(end_on=branch_name)
        except LocalUpdateError as e:
            # The patch is published: nothing to roll back. .hop/ follows
            # what this clone knows of the origin, so that nothing is published again.
            self._repo.hop_state.refresh()
            click.echo(f"⚠️  Warning: {e}")
        except (GitTransactionError, GitCommandError) as e:
            self._repo.hop_state.refresh()
            if tag_created:
                hgit.git_repo.git.tag('-d', tag_name)
            # Which ref the origin refused cannot be told from git's report:
            # when the other push lands while ours is received, every ref
            # of the atomic push is "atomic transaction failed". Nothing of
            # ours was published, so a tag there now is someone else's.
            if isinstance(e, PushRefusedError) and self._tag_on_origin(tag_name):
                raise PatchManagerError(self._patch_number_taken_message(number)) from e
            raise PatchManagerError(f"Patch {patch_id} not created: {e}") from e

        return {
            'patch_id': patch_id,
            'branch_name': branch_name,
            'patch_dir': self.get_patch_directory_path(patch_id, "candidate"),
            'on_branch': branch_name,
            'version': version,
        }

    def _tag_on_origin(self, tag_name: str) -> bool:
        "Whether the origin has tag_name; fetched if it does."
        hgit = self._repo.hgit
        try:
            hgit.fetch_tags()
        except Exception:  # pylint: disable=broad-except
            return False
        return hgit.tag_exists(tag_name)

    def get_patch_close_info(self) -> dict:
        """
        Get all information needed to display before closing a patch.

        Extracts patch_id from current branch, gathers patch information,
        checks synchronization status, and prepares action summary.

        Returns:
            dict with keys:
                - patch_id: Extracted patch identifier
                - current_branch: Current branch name
                - version: Target release version
                - release_branch: Target release branch name
                - readme: README.md content or None
                - files: List of patch files with metadata
                - sync_status: Branch synchronization status
                - actions: List of actions that will be performed

        Raises:
            PatchManagerError: If not on patch branch or patch not in candidates

        Examples:
            info = patch_mgr.get_patch_close_info()
            # Returns all info needed for CLI display
        """
        # 1. Validate we're on a patch branch
        current_branch = self._repo.hgit.branch
        if not current_branch.startswith('ho-patch/'):
            raise PatchManagerError(
                f"Must be on a patch branch to close.\n"
                f"Current branch: {current_branch}\n"
                f"Expected: ho-patch/PATCH_ID"
            )

        # 2. Extract patch_id
        patch_id = current_branch.replace('ho-patch/', '')

        # 3. Find version from candidates
        version = self._find_version_for_candidate(patch_id)
        if not version:
            raise PatchManagerError(
                f"Patch {patch_id} is not in candidates.\n\n"
                f"Possible reasons:\n"
                f"  • Patch was already closed (check stage files)\n"
                f"  • Patch was removed from release\n\n"
                f"To check patch status:\n"
                f"  grep -r '{patch_id}' releases/*.txt"
            )

        release_branch = f"ho-release/{version}"

        # 4. Get README content
        readme = None
        patch_dir = Path(self._repo.base_dir) / "Patches" / patch_id
        readme_file = patch_dir / "README.md"
        if readme_file.exists():
            readme = readme_file.read_text(encoding='utf-8').strip()

        # 5. Get patch files
        files = []
        structure = self.get_patch_structure(patch_id)
        for patch_file in structure.files:
            file_info = {
                'name': patch_file.path.name,
                'is_sql': patch_file.is_sql,
                'is_python': patch_file.is_python
            }
            files.append(file_info)

        # 6. Check synchronization status
        sync_status = self._check_branch_synchronization(current_branch)

        # 7. Prepare actions list
        actions = [
            f"Merge {current_branch} into {release_branch}",
            f"Mark the patch as staged in .hop/releases/{version}-patches.toml",
            f"Rename {current_branch} to ho-staged/{patch_id}"
        ]

        return {
            'patch_id': patch_id,
            'current_branch': current_branch,
            'version': version,
            'release_branch': release_branch,
            'readme': readme,
            'files': files,
            'sync_status': sync_status,
            'actions': actions
        }

    def _check_branch_synchronization(self, branch_name: str) -> dict:
        """
        Check branch synchronization with origin.

        Args:
            branch_name: Branch to check

        Returns:
            dict with keys:
                - has_remote: bool
                - is_synced: bool or None
                - status: 'synced', 'behind', 'ahead', 'diverged', or 'no_remote'
                - message: Human-readable status message
        """
        try:
            if not self._repo.hgit.has_remote():
                return {
                    'has_remote': False,
                    'is_synced': None,
                    'status': 'no_remote',
                    'message': 'No remote configured (local-only repository)'
                }

            # Fetch to get latest state
            try:
                self._repo.hgit.fetch_from_origin()
            except Exception as e:
                return {
                    'has_remote': True,
                    'is_synced': None,
                    'status': 'fetch_failed',
                    'message': f'Could not fetch from origin: {e}'
                }

            # Check sync status
            is_synced, status = self._repo.hgit.is_branch_synced(branch_name)

            messages = {
                'synced': 'Branch is synchronized with origin',
                'behind': f'Branch is behind origin - updates available',
                'ahead': 'Branch is ahead of origin - unpushed commits',
                'diverged': 'Branch has diverged from origin - manual resolution needed'
            }

            return {
                'has_remote': True,
                'is_synced': is_synced,
                'status': status if status in messages else 'unknown',
                'message': messages.get(status, f'Branch sync status: {status}')
            }

        except Exception as e:
            return {
                'has_remote': True,
                'is_synced': None,
                'status': 'check_failed',
                'message': f'Could not check synchronization: {e}'
            }

    @with_dynamic_branch_lock(lambda self: "ho-prod")
    def merge_patch(self) -> dict:
        """
        Close a patch by merging it into the release branch.

        Extracts patch_id from current branch (must be on ho-patch/PATCH_ID).
        This replaces the old add_patch_to_release workflow. Instead of merging
        into ho-prod, we merge into ho-release/X.Y.Z where other patches can
        see the changes.

        Workflow:
        1. Extract patch_id from current branch
        2. Find which release the patch belongs to (from candidates.txt)
        3. Validate patch branch exists
        4. Checkout to ho-release/X.Y.Z
        5. Merge ho-patch/PATCH_ID into ho-release/X.Y.Z
        6. Move patch from candidates.txt to stage.txt
        7. Delete ho-patch/PATCH_ID branch
        8. Commit and push
        9. Notify other candidate patches to sync

        Returns:
            dict with keys:
                - version: Release version
                - patch_id: Patch identifier
                - stage_file: Path to stage file
                - merged_into: Release branch name
                - notified_branches: List of notified patch branches

        Raises:
            PatchManagerError: If not on patch branch, patch not found, or merge fails

        Examples:
            # Must be on ho-patch/456-user-auth
            result = patch_mgr.merge_patch()
            # Merges into ho-release/0.17.0, moves to stage
        """
        # 0. Remove stale local ho-* branches before any state change.
        #    A stale branch (local but no longer on remote) causes
        #    sync_hop_to_active_branches to leave staged-but-uncommitted
        #    .hop/ changes that block subsequent checkouts, silently
        #    skipping branches that should receive the TOML update.
        try:
            stale_result = self._repo.hgit.prune_local_branches(
                pattern="ho-*",
                dry_run=False,
                exclude_current=True,
            )
            if stale_result.get('deleted'):
                click.echo(
                    f"  ℹ Removed {len(stale_result['deleted'])} stale local "
                    f"branch(es): {', '.join(stale_result['deleted'])}"
                )
        except Exception as e:
            raise PatchManagerError(f"Failed to clean up stale branches: {e}")

        # 1. Extract patch_id from current branch
        current_branch = self._repo.hgit.branch
        if not current_branch.startswith('ho-patch/'):
            raise PatchManagerError(
                f"Must be on a patch branch to close.\n"
                f"Current branch: {current_branch}\n"
                f"Expected: ho-patch/PATCH_ID"
            )

        patch_id = current_branch.replace('ho-patch/', '')

        # 2. Find version from candidates.txt
        version = self._find_version_for_candidate(patch_id)
        if not version:
            raise PatchManagerError(
                f"Patch {patch_id} not found in any candidates file.\n"
                f"Available candidates:\n{self._list_all_candidates()}"
            )

        # 2b. Check release ordering constraint (#97): no merge into a
        # release while a lower one is in preparation, even an empty one.
        blocking_releases = self._lower_releases_in_preparation(version)
        if blocking_releases:
            versions_str = ", ".join(blocking_releases)
            raise PatchManagerError(
                f"Cannot merge patch in release {version}: lower release(s) "
                f"in preparation: {versions_str}\n\n"
                f"A staged patch is validated on top of the releases below it, "
                f"which must not change afterwards: patches are merged and promoted "
                f"in version order. Promote {blocking_releases[0]} to production "
                f"first, then merge this patch again."
            )

        release_branch = f"ho-release/{version}"
        patch_branch = f"ho-patch/{patch_id}"

        # 2. Validate patch branch exists
        if not self._repo.hgit.branch_exists(patch_branch):
            raise PatchManagerError(
                f"Patch branch {patch_branch} does not exist.\n"
                f"The patch may have already been closed or deleted."
            )

        # The merged branch is kept as ho-staged/X, a reference until the
        # production promotion removes it. One left by an earlier merge is
        # replaced, unless it holds commits the patch branch does not have.
        staged_branch = f"{STAGED_BRANCH_PREFIX}{patch_id}"
        if self._repo.state_is_shared:
            self._ensure_name_is_free(self._repo.transaction(), patch_branch, staged_branch, "merge")

        # 3. Validate patch before merge (apply + tests)
        self._validate_patch_before_merge(patch_id, version, release_branch, patch_branch)

        # 4. Checkout to release branch
        try:
            self._repo.hgit.checkout(release_branch)
        except Exception as e:
            raise PatchManagerError(f"Failed to checkout {release_branch}: {e}")

        release_head = self._repo.hgit._HGit__git_repo.head.commit.hexsha

        # 5. Merge patch branch into release branch: always a merge commit
        # (#99), even where git could fast-forward. Each staging is then one
        # commit M(P) of the release's first-parent line, the patch on its
        # second parent: M(P)^1 is the release just before it.
        try:
            self._repo.hgit.merge(
                patch_branch, no_ff=True,
                message=f'''[HOP] Merge #{patch_id} into %"{version}"''')
        except (GitCommandError, Exception) as e:
            # Auto-resolve conflicts in generated files (package dir).
            # Generated files are regenerated by modules.generate() so
            # conflicts there can be safely auto-resolved.
            if not self._auto_resolve_generated_conflicts(e, patch_branch, release_branch):
                # Leave the release branch as it was found rather than
                # mid-merge with a conflicted index, and hand the
                # developer back their patch branch.
                self._abort_merge_in_progress()
                try:
                    self._repo.hgit.checkout(current_branch)
                except GitCommandError:
                    pass

                raise PatchManagerError(
                    f"Failed to merge {patch_branch} into {release_branch}: {e}\n\n"
                    f"The merge was aborted, {release_branch} is unchanged.\n"
                    f"Resolve the conflict on {patch_branch}, then retry:\n"
                    f"  git merge {release_branch}\n"
                    f"  # resolve, commit, push\n"
                    f"  half_orm dev patch merge"
                )

        # 5b. Get merge commit hash
        merge_commit = self._repo.hgit.last_commit()

        # 6. Move from candidates to stage (with merge commit hash).
        # Refused when the merge leaves the patch at both Patches/<id> and
        # Patches/staged/<id> (#62): the merge is undone, the release
        # branch is left as it was found.
        try:
            self._move_patch_to_stage(patch_id, version, merge_commit)
        except PatchManagerError:
            self._repo.hgit._HGit__git_repo.git.reset('--hard', release_head)
            try:
                self._repo.hgit.checkout(current_branch)
            except GitCommandError:
                pass
            raise

        # 7. ATOMIC TRANSACTION: All commits local, then push all at once
        issue_match = re.match(r'^(\d+)', patch_id)
        fixes_line = f"\nFixes #{issue_match.group(1)}." if issue_match else ""
        move_message = f"[HOP] move patch #{patch_id} from candidate to stage %{version}{fixes_line}"
        if self._repo.state_is_shared:
            # 2.1 (#93, #94): the release branch, ho-state and the rename of
            # the patch branch, in one push; nothing is copied to the other
            # branches.
            self._publish_merge(patch_id, version, release_branch, release_head,
                                current_branch, move_message)
        else:
            self._commit_and_sync_merge(patch_id, version, move_message)
            try:
                self._repo.hgit.rename_branch_with_remote(patch_branch, staged_branch)
            except Exception as e:
                # Non-critical — the patch is already merged and committed.
                click.echo(f"⚠️  Warning: Failed to rename branch {patch_branch} → {staged_branch}: {e}")

        return {
            'version': version,
            'patch_id': patch_id,
            'patches_file': f".hop/releases/{version}-patches.toml",
            'merged_into': release_branch,
            'staged_branch': staged_branch,
        }

    @staticmethod
    def _ensure_name_is_free(tx, branch: str, new_name: str, command: str) -> None:
        """
        Before `command` renames branch to new_name (#94): a new_name left
        on the origin by an earlier run is replaced, unless it holds commits
        that branch does not have.

        Raises:
            PatchManagerError: new_name holds commits of its own.
        """
        leftover = tx.remote_sha(new_name)
        if not leftover:
            return
        tip = tx.local_sha(branch) or tx.remote_sha(branch)
        if tip and tx.is_ancestor(leftover, tip):
            return
        raise PatchManagerError(
            f"Cannot {command} {branch}: the command renames it {new_name}, and "
            f"origin/{new_name} already exists, with commits that {branch} does "
            f"not have.\n"
            f"Look at them:\n"
            f"  git log {branch}..origin/{new_name}\n"
            f"Bring those you need into {branch}, delete {new_name}, "
            f"then {command} again:\n"
            f"  git push origin --delete {new_name}"
        )

    def _abort_merge_in_progress(self) -> None:
        """
        Abort a merge left in progress, if there is one.

        A merge that stops on a conflict leaves a conflicted index
        behind, and every later checkout then fails with "you need to
        resolve your current index first". Without this, a conflict
        during validation stranded the developer on the temporary
        ho-validate branch, mid-merge, with the branch left undeleted -
        the cleanup could neither switch back nor remove it.
        """
        try:
            self._repo.hgit.merge_abort()
        except GitCommandError:
            pass  # no merge in progress, nothing to abort

    def _auto_resolve_generated_conflicts(
        self,
        merge_error: Exception,
        patch_branch: str,
        target_branch: str = None
    ) -> bool:
        """
        Auto-resolve merge conflicts when they only affect generated files.

        Generated files (under the package directory) are regenerated by
        modules.generate() after patch apply, so conflicts there are harmless
        and can be safely resolved by accepting either side.

        Args:
            merge_error: The exception from the failed merge
            patch_branch: The patch branch being merged
            target_branch: Optional target branch name (for error messages)

        Returns:
            True if conflicts were auto-resolved, False otherwise
        """
        package_name = self._repo.name
        git = self._repo.hgit._HGit__git_repo.git

        try:
            diff_output = git.diff('--name-only', '--diff-filter=U')
            if not isinstance(diff_output, str) or not diff_output.strip():
                return False
            conflicted = diff_output.strip().splitlines()
        except GitCommandError:
            return False

        non_generated = [
            f for f in conflicted
            if not f.startswith(f"{package_name}/")
        ]

        if non_generated:
            return False

        # All conflicts are in generated files — auto-resolve
        # and conclude the interrupted merge commit.
        click.echo(f"  • Auto-resolving conflicts in generated files...")
        for f in conflicted:
            git.checkout('--theirs', f)
        git.add(*conflicted)
        git.commit('--no-verify', '--no-edit')
        return True

    @staticmethod
    def _stale_generated_code_message(
        patch_branch: str,
        release_branch: str,
        generated: List[str],
        behind_release: bool,
    ) -> str:
        """Why `patch merge` refuses a patch whose generated code moves, and
        what to run on the patch branch."""
        listed = "\n".join(f"  • {f}" for f in sorted(generated))
        if behind_release:
            steps = (
                f"  git checkout {patch_branch}\n"
                f"  git merge {release_branch}\n"
                f"  # conflicts in generated files: keep either side,\n"
                f"  # `patch apply` regenerates them\n"
                f"  half_orm dev patch apply\n"
                f"  git add -A && git commit\n"
                f"  half_orm dev patch merge")
            cause = (
                f"{patch_branch} is behind {release_branch}: their generated "
                f"files conflicted, and the patch's side was out of date.")
        else:
            steps = (
                f"  git checkout {patch_branch}\n"
                f"  half_orm dev patch apply\n"
                f"  git add -A && git commit\n"
                f"  half_orm dev patch merge")
            cause = (
                "The generated code committed on the patch branch does not "
                "match what the patch generates (Fkeys aliases changed in a "
                "developer zone, or `patch apply` not run after the last change).")
        return (
            f"Patch validation failed: the generated code is out of date.\n\n"
            f"Regenerating the package changed:\n{listed}\n\n"
            f"{cause}\n"
            f"Merged as it is, it would reach the release stale. Nothing was "
            f"merged. On the patch branch:\n{steps}")

    def _validate_patch_before_merge(
        self,
        patch_id: str,
        version: str,
        release_branch: str,
        patch_branch: str
    ) -> None:
        """
        Validate patch before merging by testing in temporary branch.

        Creates a temporary validation branch, merges the patch, runs apply
        to verify no modifications, and optionally runs tests. Ensures patch
        is safe to merge before committing to the release branch.

        Workflow:
        1. Save current branch
        2. Create temporary validation branch from release branch
        3. Merge patch into temp branch
        4. Run patch apply and verify no modifications
        5. Run tests (best-effort if available)
        6. Cleanup temp branch
        7. Return to original branch

        Args:
            patch_id: Patch identifier (e.g., "456-user-auth")
            version: Release version (e.g., "0.17.0")
            release_branch: Release branch name (e.g., "ho-release/0.17.0")
            patch_branch: Patch branch name (e.g., "ho-patch/456-user-auth")

        Raises:
            PatchManagerError: If validation fails (apply modifies files, tests fail, etc.)

        Examples:
            self._validate_patch_before_merge("456", "0.17.0", "ho-release/0.17.0", "ho-patch/456")
            # Creates temp branch, validates, cleans up
        """

        # Save current branch
        original_branch = self._repo.hgit.branch
        temp_branch = f"ho-validate/{patch_id}"

        try:
            click.echo(f"\n🔍 Validating patch {utils.Color.bold(patch_id)} before merge...")

            # 1. Create temporary validation branch from release branch
            click.echo(f"  • Creating temporary validation branch: {temp_branch}")
            self._repo.hgit.checkout(release_branch)
            self._repo.hgit.checkout('-b', temp_branch)

            # 2. Merge patch into temp branch
            click.echo(f"  • Merging {patch_branch} into temp branch...")
            # Set when generated files conflicted: the patch branch is then
            # behind the release, and its side of those files was kept.
            generated_conflicts_resolved = False
            try:
                self._repo.hgit.merge(patch_branch, message=f"[VALIDATE] Test merge #{patch_id}")
            except (GitCommandError, Exception) as e:
                # Auto-resolve conflicts in generated files (package dir).
                # Generated files are regenerated by modules.generate() so
                # conflicts there can be safely auto-resolved.
                generated_conflicts_resolved = self._auto_resolve_generated_conflicts(
                    e, patch_branch)
                if not generated_conflicts_resolved:
                    raise PatchManagerError(
                        f"Failed to merge {patch_branch} during validation: {e}\n\n"
                        f"Nothing was committed and the validation branch is "
                        f"discarded - you are back on {patch_branch}.\n"
                        f"Resolve the conflict there, then retry:\n"
                        f"  git merge {release_branch}\n"
                        f"  # resolve, commit, push\n"
                        f"  half_orm dev patch merge"
                    )

            # 3. Run patch apply and verify no modifications
            click.echo(f"  • Running patch apply to verify idempotency...")
            try:
                # Rebuild the release context from the production baseline:
                # all patches already staged for this release, then the
                # patch being merged.
                staged_patches = self._staged_patches_on_branch(release_branch, version)
                for pid in staged_patches:
                    self._check_staged_patch_available(pid, version)

                self._repo.restore_database_from_schema()

                # Staged patches are read from Patches/staged/ explicitly:
                # a branch cut while one of them was still a candidate may
                # keep an outdated copy at Patches/{id}, which the
                # filesystem-first resolution would prefer.
                for pid in staged_patches:
                    self.apply_patch_files(pid, self._repo.model, status="staged")

                self.apply_patch_files(patch_id, self._repo.model)

                # Generate modules
                modules.generate(self._repo)

                # Generated tests changed by hand: shown by `patch apply`,
                # refused here (#95). The tests of the release run with the
                # files half-orm-dev writes.
                if modules.HONEW_FILES:
                    from half_orm_dev.generated_tests import ModifiedGeneratedTestsError
                    raise PatchManagerError(
                        str(ModifiedGeneratedTestsError(modules.HONEW_FILES)))

                # Nothing may change: neither the files the developer
                # writes, nor the generated ones. Generated code that moves
                # here was not regenerated on the patch branch (or the
                # branch is behind the release), and it would be merged
                # into the release as it is - stale.
                package_name = self._repo.name
                if not self._repo.hgit.repos_is_clean():
                    modified_files = self._repo.hgit.get_modified_files()
                    non_generated = [
                        f for f in modified_files
                        if not f.startswith(f"{package_name}/")
                    ]
                    generated = [
                        f for f in modified_files
                        if f.startswith(f"{package_name}/")
                    ]
                    if non_generated:
                        raise PatchManagerError(
                            f"Patch validation failed: patch apply modified files!\n"
                            f"This indicates the patch is not idempotent or schema is out of sync.\n\n"
                            f"Modified files:\n" + "\n".join(f"  • {f}" for f in non_generated) + "\n\n"
                            f"Actions required:\n"
                            f"  1. Verify patch SQL is idempotent (uses CREATE IF NOT EXISTS, etc.)\n"
                            f"  2. Ensure schema.sql is up to date with all previous patches\n"
                            f"  3. Run 'half_orm dev patch apply' on your patch branch to test"
                        )

                    if generated:
                        raise PatchManagerError(
                            self._stale_generated_code_message(
                                patch_branch, release_branch, generated,
                                generated_conflicts_resolved))

                click.echo(f"  • {utils.Color.green('✓')} Patch apply succeeded with no modifications")

            except PatchManagerError:
                raise
            except Exception as e:
                raise PatchManagerError(
                    f"Failed to run patch apply during validation: {e}"
                )

            # 4. Undefined names: refused, like failing tests (#77)
            found = undefined_names.check_repository(self._repo.base_dir)
            if found:
                raise PatchManagerError(str(undefined_names.UndefinedNamesError(found)))
            click.echo(f"  • {utils.Color.green('✓')} No undefined names")

            # 5. Run tests
            self._run_tests_if_available()

            # A reminder, never a refusal: the constraints no test names.
            for line in self.constraints_warning(release_branch):
                click.echo(f"    {line}")

            click.echo(f"  • {utils.Color.green('✓')} Validation passed!\n")

        finally:
            # 5. Cleanup: Delete temp branch and return to original branch
            try:
                # A conflicted merge has to be undone first: with the
                # index left unmerged, both the checkout below and the
                # deletion of the temp branch fail.
                self._abort_merge_in_progress()

                # Discard any staged/unstaged changes in the generated package
                # dir so checkout doesn't fail (they were staged during validation).
                package_name = self._repo.name
                try:
                    self._repo.hgit._HGit__git_repo.git.reset('HEAD', '--', f'{package_name}/')
                    self._repo.hgit._HGit__git_repo.git.checkout('--', f'{package_name}/')
                except GitCommandError:
                    pass

                # Return to original branch
                if self._repo.hgit.branch != original_branch:
                    self._repo.hgit.checkout(original_branch)

                # Delete temp branch if it exists
                if self._repo.hgit.branch_exists(temp_branch):
                    self._repo.hgit.delete_branch(temp_branch, force=True)
            except (GitCommandError, TypeError) as e:
                # Cleanup errors are non-critical, just warn
                click.echo(f"⚠️  Warning: Failed to cleanup temp branch {temp_branch}: {e}")

    def _staged_from_release_branches(self, context) -> Dict[str, Path]:
        """Since 2.1 (#93), Patches/staged/<id> of each patch of the
        release context that is not on the branch checked out, read on the
        branch of its release: patch merge copies it nowhere else. The
        branch of the release itself (and the validation branch of patch
        merge, made from it) has them in its working tree.

        The files are extracted to a temporary directory (psql and the
        Python scripts need files).

        Args:
            context: [(patch_id, release version), ...]

        Returns:
            {patch_id: directory of its files}
        """
        if not self._repo.state_is_shared:
            return {}
        import tempfile
        git = self._repo.hgit._HGit__git_repo.git
        current = self._repo.hgit.branch or ''
        root = Path(tempfile.mkdtemp(prefix='hop-staged-'))
        sources = {}
        for patch_id, version in context:
            path = f"Patches/staged/{patch_id}"
            if current == f"ho-release/{version}" or (
                    current.startswith('ho-validate/') and (Path(self._base_dir) / path).is_dir()):
                continue  # in the working tree
            for ref in (f"origin/ho-release/{version}", f"ho-release/{version}"):
                try:
                    if not git.ls_tree(ref, path):
                        continue
                    target = root / version
                    target.mkdir(exist_ok=True)
                    archive = subprocess.run(
                        ['git', 'archive', ref, path], cwd=self._base_dir,
                        capture_output=True, check=True).stdout
                    subprocess.run(['tar', '-x', '-C', str(target)],
                                   input=archive, check=True)
                    sources[patch_id] = target / 'Patches' / 'staged' / patch_id
                    break
                except (GitCommandError, subprocess.CalledProcessError):
                    continue
        if not sources:
            shutil.rmtree(root, ignore_errors=True)
        return sources

    def _release_staged_sources(self) -> None:
        "Forget the directories of _staged_from_release_branches(), and remove them."
        sources, self._staged_sources = getattr(self, '_staged_sources', {}), {}
        for directory in {path.parents[3] for path in sources.values()}:
            shutil.rmtree(directory, ignore_errors=True)

    def _check_staged_patch_available(self, patch_id: str, version: str) -> None:
        """
        Fail early, and clearly, when a staged patch cannot be replayed.

        Rebuilding the release context replays every patch already staged
        for it, so their directories have to be present: in the working
        tree of a release branch, on the release branch itself for a
        patch branch (#93). Skipping one silently would rebuild a
        database missing that patch's tables and validate the current
        patch against it, so this stops instead.

        Args:
            patch_id: Staged patch that has to be replayed
            version: Release the patch is staged for

        Raises:
            PatchManagerError: If the staged directory is missing
        """
        if self.get_patch_directory_path(patch_id, "staged").exists():
            return

        if self._repo.state_is_shared and \
                (self._repo.hgit.branch or '').startswith('ho-patch/'):
            raise PatchManagerError(
                f"Patch {patch_id} is staged for release {version}, but "
                f"Patches/staged/{patch_id}/ is not on ho-release/{version}.\n\n"
                f"Fetch the origin (git fetch origin), then retry.")
        raise PatchManagerError(
            f"Patch {patch_id} is staged for release {version}, but "
            f"Patches/staged/{patch_id}/ is missing on this branch.\n\n"
            f"This branch was cut before {patch_id} was merged into the "
            f"release. Bring it up to date, then retry:\n"
            f"  git merge ho-release/{version}"
        )

    def _staged_patches_on_branch(self, branch: str, version: str) -> List[str]:
        """
        Patches already staged for `version`, as recorded on `branch`.

        Read straight out of git rather than from the working tree: the
        validation branch merges the patch branch, whose .hop/ is only a
        synced copy and can be stale (a partial sync, an old branch).
        The release branch is the authoritative record of what is staged,
        and therefore of what has to be replayed to rebuild the release
        context.

        Args:
            branch: Branch holding the authoritative release file
            version: Release version (e.g., "0.17.0")

        Returns:
            Staged patch IDs in file order, empty if the release file
            doesn't exist on that branch (hotfix workflow)
        """
        if self._repo.state_is_shared:
            # 2.1 (#92): the release files are in ho-state, at .hop/, brought
            # to the origin's at the start of the command: the record.
            path = Path(self._repo.releases_dir) / f"{version}-patches.toml"
            if not path.is_file():
                return []
            return ReleaseFile.parse_patches(path.read_text(encoding='utf-8'), status="staged")

        git = self._repo.hgit._HGit__git_repo.git
        toml_path = f".hop/releases/{version}-patches.toml"

        try:
            content = git.show(f"{branch}:{toml_path}")
        except GitCommandError:
            return []

        return ReleaseFile.parse_patches(content, status="staged")

    def constraints_warning(self, release_branch: Optional[str] = None) -> List[str]:
        """
        The warning about the named constraints no test mentions, as lines
        ([] when they all are), from the constraints.txt files of tests/.

        The relations whose constraints.txt differs from release_branch (the
        ones the patch changed, committed or not) are listed in full, the
        others only counted. Without a release branch, or if git cannot
        tell, everything is listed.
        """
        base_dir = Path(self._repo.base_dir)
        changed = None
        if release_branch:
            try:
                git = self._repo.hgit.git_repo.git
                names = git.diff('--name-only', release_branch, '--', 'tests').splitlines()
                names += git.ls_files(
                    '--others', '--exclude-standard', '--', 'tests').splitlines()
                changed = [base_dir / name for name in names
                           if Path(name).name == constraints.FILE_NAME]
            except Exception:  # pylint: disable=broad-except
                changed = None
        return constraints.warning(base_dir / 'tests', changed)

    def _run_tests_if_available(self) -> None:
        """
        Run tests if test configuration is available.

        Detects if the project has test configuration (pytest.ini, pyproject.toml
        with pytest config, etc.) and runs pytest if available.
        - If no test config found: skip silently
        - If tests fail: raise PatchManagerError (BLOCKS workflow)
        - If tests pass: success message
        - If pytest not installed: warning but continue

        This ensures code quality by blocking patches with failing tests.

        Raises:
            PatchManagerError: If tests fail

        Examples:
            self._run_tests_if_available()
            # With tests configured and passing → ✓ Tests passed
            # With tests configured but failing → raises PatchManagerError
            # Without test config → skips silently
        """
        base_dir = Path(self._repo.base_dir)

        # Check if test configuration exists
        test_config_files = [
            base_dir / "pytest.ini",
            base_dir / "pyproject.toml",
            base_dir / "setup.cfg",
            base_dir / "tox.ini"
        ]

        has_test_config = any(f.exists() for f in test_config_files)

        # Also check if tests directory exists
        tests_dir = base_dir / "tests"
        has_tests_dir = tests_dir.exists() and tests_dir.is_dir()

        if not has_test_config and not has_tests_dir:
            # No test config - skip silently (project may not have tests yet)
            return

        # Try to run pytest
        try:
            click.echo(f"  • Running tests...")
            result = subprocess.run(
                ["pytest", "-v", "--tb=short"],
                cwd=str(base_dir),
                capture_output=True,
                text=True
                # No timeout - user can Ctrl+C if needed
                # Cleanup (temp branch + lock) is protected by finally blocks
            )

            if result.returncode in (0, 5):
                # 0: all tests passed; 5: no tests collected (not a failure)
                if result.returncode == 0:
                    click.echo(f"  • {utils.Color.green('✓')} Tests passed")
                else:
                    click.echo(f"  • No tests collected (skipping)")
            else:
                # Tests failed - BLOCK the workflow
                error_msg = f"Tests failed! Cannot close patch with failing tests.\n\n"

                if result.stdout:
                    # Show test output
                    error_msg += "Test output:\n"
                    output_lines = result.stdout.strip().split('\n')
                    # Show last 20 lines to give enough context
                    last_lines = output_lines[-20:] if len(output_lines) > 20 else output_lines
                    for line in last_lines:
                        error_msg += f"  {line}\n"

                if result.stderr:
                    error_msg += f"\nErrors:\n{result.stderr}\n"

                error_msg += "\nFix the failing tests before closing the patch."
                raise PatchManagerError(error_msg)

        except FileNotFoundError:
            # pytest not installed - warn but don't block
            click.echo(f"  • {utils.Color.bold('⚠')} pytest not found (install pytest to run tests)")
        except PatchManagerError:
            # Re-raise our own exceptions (test failures)
            raise
        except Exception as e:
            # Any other error - warn but don't block (might be environment issue)
            click.echo(f"  • {utils.Color.bold('⚠')} Failed to run tests: {e} (continuing anyway)")

        # Note: KeyboardInterrupt (Ctrl+C) is not caught here - it inherits from
        # BaseException, not Exception, so it will propagate up to the decorator
        # where the lock will be properly released in the finally block

    def _validate_on_ho_release(self) -> str:
        """
        Validate that current branch is ho-release/X.Y.Z.

        The create_patch operation must start from a release integration branch
        to allow patches to see each other's changes and support dependencies.

        Returns:
            branch name (e.g., "ho-release/0.17.0")

        Raises:
            PatchManagerError: If not on ho-release/* branch

        Examples:
            branch_name = self._validate_on_ho_release()
            # On ho-release/X.Y.Z → returns "ho-release/X.Y.Z"
            # On main → raises PatchManagerError
        """
        current_branch = self._repo.hgit.branch
        if not current_branch.startswith("ho-release/"):
            raise PatchManagerError(
                "Must be on ho-release/X.Y.Z branch to create patch. "
                f"Current branch: {current_branch}\n"
                "Hint: Run 'half_orm dev release create <level>' first to create a release "
                "or switch to a release branch."
            )

        return current_branch

    def _validate_repo_clean(self) -> None:
        """
        Validate that git repository has no uncommitted changes.

        Ensures clean state before creating new patch branch to avoid
        accidentally including unrelated changes in the patch.

        Raises:
            PatchManagerError: If repository has uncommitted changes

        Examples:
            self._validate_repo_clean()
            # Passes if clean, raises if uncommitted changes exist
        """
        if not self._repo.hgit.repos_is_clean():
            raise PatchManagerError(
                "Repository has uncommitted changes. "
                "Commit or stash changes before creating patch."
            )

    def _create_git_branch(self, branch_name: str) -> None:
        """
        Create new git branch from current HEAD.

        Creates the patch branch in git repository. Branch name follows
        the convention: ho-patch/PATCH_ID

        Args:
            branch_name: Full branch name to create (e.g., "ho-patch/456-user-auth")

        Raises:
            PatchManagerError: If branch creation fails or branch already exists

        Examples:
            self._create_git_branch("ho-patch/456-user-auth")
            # Creates branch from current HEAD but doesn't checkout to it
        """
        try:
            # Use HGit checkout proxy to create branch
            self._repo.hgit.checkout('-b', branch_name)
        except GitCommandError as e:
            if "already exists" in str(e):
                raise PatchManagerError(
                    f"Branch already exists: {branch_name}"
                )
            raise PatchManagerError(
                f"Failed to create branch {branch_name}: {e}"
            )

    def _validate_has_remote(self) -> None:
        """
        Validate that git remote is configured for patch ID reservation.

        Patch IDs must be globally unique across all developers working
        on the project. Remote configuration is required to push patch
        branches and reserve IDs.

        Raises:
            PatchManagerError: If no git remote configured

        Examples:
            self._validate_has_remote()
            # Raises if no origin remote configured
        """
        if not self._repo.hgit.has_remote():
            raise PatchManagerError(
                "No git remote configured. Cannot reserve patch ID globally.\n"
                "Patch IDs must be globally unique across all developers.\n\n"
                "Configure remote with: git remote add origin <url>"
            )

    def _check_patch_id_available(self, patch_id: str) -> None:
        """
        Check if patch number is available via tag lookup.

        Fetches tags and checks if reservation tag exists.
        Much more efficient than scanning all branches.

        Args:
            patch_id: Full patch ID (e.g., "456-user-auth")

        Raises:
            PatchManagerError: If patch number already reserved

        Examples:
            self._check_patch_id_available("456-user-auth")
            # Checks if tag ho-patch/456 exists
        """
        try:
            # Fetch latest tags from remote
            self._repo.hgit.fetch_tags()
        except Exception as e:
            raise PatchManagerError(
                f"Failed to fetch tags from remote: {e}\n"
                f"Cannot verify patch number availability.\n"
                f"Check network connection and remote access."
            )

        # Extract patch number
        patch_number = patch_id.split('-')[0]
        tag_name = f"ho-patch/{patch_number}"

        # Check if reservation tag exists
        if self._repo.hgit.tag_exists(tag_name):
            raise PatchManagerError(self._patch_number_taken_message(patch_number))

    def _patch_number_taken_message(self, patch_number: str) -> str:
        """
        Why patch number `patch_number` cannot be used: the patch holding
        it, its state and what to do (#64).
        """
        holders = {
            patch_id: info
            for patch_id, info in self._build_patch_status_map().items()
            if patch_id.split('-')[0] == patch_number
        }
        choose = "Choose a different patch number."
        if not holders:
            return (
                f"Patch number {patch_number} already reserved.\n"
                f"Tag ho-patch/{patch_number} exists on remote, with no known patch.\n"
                f"{choose}"
            )
        patch_id, info = sorted(holders.items())[0]
        status, version = info.get('status'), info.get('version')
        if version in self._repo.release_manager.releases_in_preparation():
            return (
                f"Patch {patch_id} is already in release {version} ({status}).\n"
                f"To resume it: git checkout ho-patch/{patch_id}"
            )
        if status == 'detached':
            branch = f"ho-detached/{patch_id}"
            try:
                has_branch = (
                    self._repo.hgit.branch_exists(branch)
                    or f"origin/{branch}" in self._repo.hgit.get_remote_branches()
                )
            except Exception:
                has_branch = False
            return (
                f"Patch {patch_id} is detached"
                + (f" (branch {branch})" if has_branch else "") + ".\n"
                f"To attach it back, from a release branch: "
                f"half_orm dev release attach-patch {patch_id}"
            )
        if version:
            return (
                f"Patch {patch_id} was released in {version}.\n"
                f"A patch number is used only once. {choose}"
            )
        return f"Patch number {patch_number} is used by patch {patch_id} ({status}).\n{choose}"


    def _validate_branch_synced_with_origin(self, branch: str) -> None:
        """
        Validate that local release branch is synchronized with origin.

        Prevents creating branch on an outdated integration branch.

        Args:
            branch: branch name (e.g., "ho-release/0.17.0", "ho-prod", ...)

        Raises:
            PatchManagerError: If branch is not synced with origin

        Examples:
            self._validate_branch_synced_with_origin("ho-release/0.17.0")
            # Passes if synced, raises otherwise
        """
        try:
            # Check sync status with origin
            is_synced, status = self._repo.hgit.is_branch_synced(branch, remote="origin")

            if is_synced:
                return

            # Not synced - provide specific guidance
            if status == "ahead":
                raise PatchManagerError(
                    f"{branch} is ahead of origin/{branch}.\n"
                    f"Push your local commits before creating patch:\n"
                    f"  git push origin {branch}"
                )
            elif status == "behind":
                raise PatchManagerError(
                    f"{branch} is behind origin/{branch}.\n"
                    f"Pull remote commits before creating patch:\n"
                    f"  git pull origin {branch}"
                )
            elif status == "diverged":
                raise PatchManagerError(
                    f"{branch} has diverged from origin/{branch}.\n"
                    f"Resolve conflicts before creating patch:\n"
                    f"  git pull --rebase origin {branch}"
                )
            else:
                raise PatchManagerError(
                    f"{branch} sync check failed with status: {status}\n"
                    f"Ensure {branch} is synchronized with origin."
                )

        except GitCommandError as e:
            raise PatchManagerError(
                f"Failed to check {branch} sync status: {e}\n"
                "Ensure origin remote is configured and accessible."
            )
        except PatchManagerError:
            raise
        except Exception as e:
            raise PatchManagerError(
                f"Unexpected error checking {branch} sync: {e}"
            )


    def _add_patch_to_candidates(self, patch_id: str, version: str, before: str = None) -> None:
        """
        Add patch ID to X.Y.Z-patches.toml file as candidate.

        Automatically tracks patches in development by adding to the patches file.

        Args:
            patch_id: Normalized patch identifier (e.g., "456-user-auth")
            version: Release version (e.g., "0.17.0")
            before: Optional patch ID to insert before

        Raises:
            PatchManagerError: If patches file doesn't exist or write fails

        Examples:
            self._add_patch_to_candidates("456-user-auth", "0.17.0")
            # Adds "456-user-auth" = "candidate" to releases/0.17.0-patches.toml

            self._add_patch_to_candidates("456-user-auth", "0.17.0", before="457-feature")
            # Inserts before "457-feature"
        """
        release_file = ReleaseFile(version, self._releases_dir)

        try:
            release_file.add_patch(patch_id, before=before)
            # Update cache
            self._add_patch_to_status_cache(patch_id, "candidate", version)
        except ReleaseFileError as e:
            raise PatchManagerError(str(e))

    def _commit_patch_directory_to_branch(
        self,
        patch_id: str,
        description: Optional[str] = None
    ) -> None:
        """
        Commit Patches/PATCH_ID directory on patch branch.

        This is the second commit that happens on the ho-patch/PATCH_ID branch,
        creating the actual Patches/PATCH_ID directory structure isolated to this branch.

        Args:
            patch_id: Normalized patch identifier
            description: Optional description for commit message

        Raises:
            PatchManagerError: If commit fails

        Examples:
            self._commit_patch_directory_to_branch("456-user-auth", "Add auth")
            # Commits with message: "[HOP] Create patch directory for 456-user-auth"
        """
        try:
            # Construct commit message
            msg = f"[HOP] Create patch directory for {patch_id}"
            if description:
                msg += f"\n\n{description}"

            # Commit the Patches/ directory on patch branch
            self._repo.hgit.commit("-m", msg)

        except Exception as e:
            raise PatchManagerError(
                f"Failed to commit patch directory to branch: {e}"
            )

    def _find_version_for_candidate(self, patch_id: str) -> Optional[str]:
        """
        Find which release version a patch belongs to from patches files.

        Searches all X.Y.Z-patches.toml files in releases/ directory to find
        which release the patch is assigned to.

        Args:
            patch_id: Patch identifier to search for

        Returns:
            Version string (e.g., "0.17.0") or None if not found

        Examples:
            version = self._find_version_for_candidate("456-user-auth")
            # Returns "0.17.0" if found in 0.17.0-patches.toml
        """
        patches_files = self._releases_dir.glob("*-patches.toml")

        for patches_file in patches_files:
            # Extract version from filename (X.Y.Z-patches.toml → X.Y.Z)
            version = patches_file.stem.replace('-patches', '')
            release_file = ReleaseFile(version, self._releases_dir)

            status = release_file.get_patch_status(patch_id)
            if status is not None:
                return version

        return None

    def _lower_releases_in_preparation(self, version: str) -> list:
        """
        The releases in preparation below `version`, lowest first: a patch
        cannot be merged into `version` while there is one (#97).

        A staged patch is validated on top of the releases below it as they
        are at its merge. A lower release can still change -- an empty one
        too -- so nothing is staged above it until it is in production.
        (Before #97, only a lower release holding patches blocked: an empty
        one let a patch be staged above it, then took merges under it.)

        Args:
            version: Release version to check (e.g., "0.1.0")

        Returns:
            The lower releases in preparation, [] if there is none.
        """
        current_version = Version(version)
        lower = []
        for patches_file in self._releases_dir.glob("*-patches.toml"):
            file_version_str = patches_file.stem.replace('-patches', '')
            try:
                file_version = Version(file_version_str)
            except InvalidVersion:
                continue
            if file_version < current_version:
                lower.append(file_version_str)
        return sorted(lower, key=Version)

    def _list_all_candidates(self) -> str:
        """
        List all candidate patches across all releases for error messages.

        Returns:
            Formatted string showing all releases and their candidates

        Examples:
            candidates = self._list_all_candidates()
            # Returns:
            # "Release 0.17.0:\n  - 456-user-auth\n  - 457-feature-x"
        """
        patches_files = sorted(self._releases_dir.glob("*-patches.toml"))

        if not patches_files:
            return "No releases with candidates found."

        lines = []
        for patches_file in patches_files:
            version = patches_file.stem.replace('-patches', '')
            release_file = ReleaseFile(version, self._releases_dir)

            candidates = release_file.get_patches(status="candidate")

            if candidates:
                lines.append(f"Release {version}:")
                for patch in candidates:
                    lines.append(f"  - {patch}")
            else:
                lines.append(f"Release {version}: (no candidates)")

        return '\n'.join(lines)

    def _move_patch_to_stage(self, patch_id: str, version: str, merge_commit: str) -> None:
        """
        Move patch from candidate to staged status.

        Changes the patch status from "candidate" to "staged" in the TOML file,
        preserving its position (order) in the file.
        Also moves the patch directory from Patches/{patch_id}/ to Patches/staged/{patch_id}/.

        Args:
            patch_id: Patch identifier to move
            version: Release version
            merge_commit: Git commit hash of the merge commit

        Raises:
            PatchManagerError: If operation fails or patch directory not found

        Examples:
            self._move_patch_to_stage("456-user-auth", "0.17.0", "abc123de")
            # Changes "456-user-auth" = {status = "candidate"}
            # to "456-user-auth" = {status = "staged", merge_commit = "abc123de"}
            # Directory moved from Patches/456-user-auth/ to Patches/staged/456-user-auth/
        """
        release_file = ReleaseFile(version, self._releases_dir)

        try:
            # 1. Update TOML status
            release_file.move_to_staged(patch_id, merge_commit)
            self._repo.hgit.add(str(release_file.file_path))

            # 2. Move directory to staged/
            # Use explicit status to avoid filesystem auto-detection:
            # get_patch_directory_path(patch_id) would return Patches/staged/X
            # if the directory is already there, making old_path == new_path.
            old_path = self.get_patch_directory_path(patch_id, "candidate")
            new_path = self.get_patch_directory_path(patch_id, "staged")

            if old_path.exists():
                self._move_patch_directory(patch_id, old_path, new_path)
            elif new_path.exists():
                # Directory already in staged position — a previous partial run moved it
                # but the commit was never completed (e.g. interrupted by hop migrate).
                # Nothing to move; the TOML update above is sufficient.
                pass
            else:
                raise PatchManagerError(
                    f"CRITICAL: Patch directory not found: {old_path}\n"
                    f"The patch '{patch_id}' must exist in Patches/ before merge."
                )

            # 4. Update cache
            self._update_patch_status_cache(patch_id, "staged", merge_commit)

        except ReleaseFileError as e:
            raise PatchManagerError(str(e))
        except PatchManagerError:
            raise  # Re-raise our own errors
        except Exception as e:
            raise PatchManagerError(
                f"Failed to move patch to staged: {e}"
            )

    @with_dynamic_branch_lock(lambda self, patch_id: "ho-prod")
    def detach_patch(self, patch_id: str) -> dict:
        """
        Detach a candidate patch from its release, under the ho-prod lock.

        The lock lets the sync commit through ho-prod's pre-commit hook:
        without it, ho-prod kept the release TOML with the patch still
        listed. Callers already holding the lock (`release promote prod`)
        use _detach_patch().
        """
        return self._detach_patch(patch_id)

    def _detach_patch(self, patch_id: str) -> dict:
        """
        Detach a candidate patch from its release (move to detached/).

        Workflow:
        1. Validate patch is candidate (not staged)
        2. Remove patch from TOML file
        3. Move directory to Patches/detached/
        4. Keep git branch as-is (for future reattachment)
        5. Update cache
        6. Commit and sync changes

        Args:
            patch_id: Patch identifier to detach

        Returns:
            dict with 'patch_id', 'version', 'detached_path'

        Raises:
            PatchManagerError: If patch not found, not candidate, or operation fails
        """
        # 1. Get patch status
        status_map = self.get_patch_status_map()
        if patch_id not in status_map:
            raise PatchManagerError(f"Patch '{patch_id}' not found")

        patch_info = status_map[patch_id]
        status = patch_info.get("status")
        version = patch_info.get("version")

        # 2. Validate: only candidates can be detached
        if status == "staged":
            raise PatchManagerError(
                f"Cannot detach staged patch '{patch_id}'. "
                "Only candidate patches can be detached."
            )
        if status == "detached":
            raise PatchManagerError(f"Patch '{patch_id}' is already detached.")

        # Before changing anything: the branch must be renamable once the
        # detachment is committed (cf. _check_patch_branch_movable).
        patch_branch = f"{PATCH_BRANCH_PREFIX}{patch_id}"
        self._check_patch_branch_movable(patch_branch, allow_ahead=True)
        detached_path = self.get_patch_directory_path(patch_id, "detached")
        if detached_path.exists():
            raise self._two_copies_error(
                patch_id,
                [self._relative(self.get_patch_directory_path(patch_id, "candidate")),
                 self._relative(detached_path)])

        release_file = ReleaseFile(version, self._releases_dir)
        if self._repo.state_is_shared:
            return self._detach_patch_atomically(patch_id, version, release_file)

        # 3. Remove from TOML
        release_file.remove_patch(patch_id)
        self._repo.hgit.add(str(release_file.file_path))

        # 4. Move directory to detached/
        old_path = self.get_patch_directory_path(patch_id)
        detached_dir = self._schema_patches_dir / DETACHED_DIR
        new_path = detached_dir / patch_id

        # Detached from another branch (the release): the directory, with
        # the patch's work, is on the patch branch only. Taken from there,
        # or the release would not know the patch is detached.
        if not old_path.exists():
            self._take_patch_directory_from(patch_branch, [old_path])

        if old_path.exists():
            self._move_patch_directory(patch_id, old_path, new_path)

        # 5. Update cache
        self._update_patch_status_cache(patch_id, "detached")

        # 6. Commit, and propagate the move: the new path is copied to the
        # other active branches and the old one removed from them (copying
        # all of Patches/ left both paths on every branch).
        self._repo.commit_and_sync_to_active_branches(
            message=f"[HOP] detach patch #{patch_id} from release %{version}",
            files=[self._relative(new_path)],
            removed_files=[self._relative(old_path)],
            # Since 2.1 (#93), of the patch branches only its own, frozen next.
            patch_branch=f"ho-patch/{patch_id}",
        )

        # 7. Freeze the branch: ho-patch/<id> → ho-detached/<id>. Out of the
        # active branches, it no longer receives the .hop/ sync commits.
        detached_branch = self._rename_patch_branch(
            patch_branch, f"{DETACHED_BRANCH_PREFIX}{patch_id}"
        )

        return {
            'patch_id': patch_id,
            'version': version,
            'detached_path': str(new_path),
            'branch': detached_branch,
        }

    def _detach_patch_atomically(self, patch_id: str, version: str,
                                 release_file: ReleaseFile) -> dict:
        """Detach a candidate patch in one atomic push (2.1, #94).

        Built off the working tree, published together or not at all:
        - ho-state: the patch out of its release;
        - the patch's branch, with its commits not pushed yet: its directory
          moved to Patches/detached/<id>, renamed ho-detached/<id>;
        - ho-prod and the release branches: a copy of that directory, by
          which every branch knows the patch is detached. Always the one of
          the patch's branch, which has the patch's work, wherever the
          command is run from.

        Refused (someone pushed meanwhile): .hop/ is brought back to
        origin/ho-state; nothing was published, nothing changed locally.
        """
        from half_orm_dev.git_transaction import GitTransactionError, LocalUpdateError
        hgit = self._repo.hgit
        patch_branch = f"{PATCH_BRANCH_PREFIX}{patch_id}"
        detached_branch = f"{DETACHED_BRANCH_PREFIX}{patch_id}"
        root = f"Patches/{patch_id}"
        detached = f"Patches/{DETACHED_DIR}/{patch_id}"
        message = f"[HOP] detach patch #{patch_id} from release %{version}"

        tx = self._repo.transaction()
        tip = tx.local_sha(patch_branch) or tx.remote_sha(patch_branch)
        if tip:
            self._ensure_name_is_free(tx, patch_branch, detached_branch, "detach")
            if tx.entries(tip, root) and tx.entries(tip, detached):
                raise self._two_copies_error(patch_id, [root, detached])
        # A patch without a branch: what its release knows of it.
        files = {}
        for commit in (tip, tx.local_sha(f"ho-release/{version}")):
            files = files or (tx.entries(commit, root) if commit else {})

        def moved(commit):
            "commit, with the directory of the patch at Patches/detached/<id> only."
            changes = {path: None for where in (root, detached)
                       for path in tx.entries(commit, where)}
            changes.update({detached + path[len(root):]: entry
                            for path, entry in files.items()})
            return tx.commit(commit, message, changes) if changes else None

        current = hgit.branch
        targets, _ = self._repo.hop_sync_targets(patch_branch)
        release_file.remove_patch(patch_id)
        try:
            for branch in targets:
                new = moved(tx.remote_sha(branch))
                if new:
                    tx.update(branch, new)
            if tip:
                tx.update(detached_branch, moved(tip) or tip)
                if tx.remote_sha(patch_branch):
                    tx.delete(patch_branch)
            self._repo.hop_state.add_to(tx, f"patch detach {patch_id} from {version}")
            tx.publish(end_on=detached_branch if current == patch_branch else current)
            if tip and hgit.branch_exists(patch_branch):
                # Gone from the origin already: only the local one was left.
                hgit.delete_branch(patch_branch, force=True)
        except LocalUpdateError as e:
            # Detached on the origin: nothing to roll back. .hop/ follows
            # what this clone knows of the origin, so that nothing is published again.
            self._repo.hop_state.refresh()
            click.echo(f"⚠️  Warning: {e}")
        except GitTransactionError as e:
            self._repo.hop_state.refresh()
            raise PatchManagerError(
                f"Patch {patch_id} not detached (nothing was published): {e}") from e

        # `release promote prod` detaches the candidates first: if it fails
        # afterwards, its rollback must not undo what is published here.
        hgit.update_snapshot()
        self._update_patch_status_cache(patch_id, "detached")
        return {
            'patch_id': patch_id,
            'version': version,
            'detached_path': str(self._schema_patches_dir / DETACHED_DIR / patch_id),
            'branch': detached_branch if tip else None,
        }

    def unstage_plan(self, patch_id: str) -> Tuple[str, List[str]]:
        """
        What `patch unstage patch_id` puts back to candidates (#97).

        A patch staged after patch_id was validated on a release that held
        it: without it, it is no longer validated. So the release branch
        goes back to just before the staging of patch_id (M(P)^1, #99), and
        patch_id and every patch staged after it go back to candidates; the
        patches staged before it stay.

        Returns:
            (version, [patch_id, the patches staged after it...]), in the
            order of the release file.

        Raises:
            PatchManagerError: the patch is not staged in a release in
                preparation, the release has a release candidate, or the
                state is older than 2.1.
        """
        from half_orm_dev.unstaging import UnstageError, reset_point, staging_mark
        if not self._repo.state_is_shared:
            raise PatchManagerError(
                "patch unstage needs the state of half-orm-dev 2.1 (ho-state): "
                "run half_orm dev migrate first.")
        info = self.get_patch_status_map().get(patch_id)
        if info is None:
            raise PatchManagerError(f"Patch '{patch_id}' not found.")
        version = info.get('version')
        release_file = ReleaseFile(version, self._releases_dir) if version else None
        if info.get('status') != 'staged' or not release_file or not release_file.exists():
            raise PatchManagerError(
                f"Patch '{patch_id}' is not staged in a release in preparation "
                f"(status: {info.get('status')}): only a staged patch is put back "
                f"to candidates.")
        if self._repo.release_manager._get_label_files(version, 'rc'):
            raise PatchManagerError(
                f"Patch '{patch_id}' cannot be put back to candidates: {version} has "
                f"a release candidate, whose files are immutable. A fix goes in a "
                f"new patch, for the next release candidate.")
        tx = self._repo.transaction()
        release_branch = f"ho-release/{version}"
        head = tx.remote_sha(release_branch)
        if head is None:
            raise PatchManagerError(f"{release_branch} is not on the origin.")
        try:
            marks = {}
            for staged in release_file.get_patches(status='staged'):
                tip = tx.remote_sha(f'ho-staged/{staged}')
                if tip is None:
                    raise UnstageError(f"ho-staged/{staged} is not on the origin.")
                marks[staged] = staging_mark(
                    tx, staged, tip, release_file.get_merge_commit(staged))
            reset = reset_point(tx, release_branch, head, [marks[patch_id]])
        except UnstageError as e:
            raise PatchManagerError(f"Patch '{patch_id}' cannot be put back to candidates: {e}") from e
        return version, [staged for staged, mark in marks.items()
                         if not tx.is_ancestor(mark, reset)]

    @with_dynamic_branch_lock(lambda self, patch_id: "ho-prod")
    def unstage_patch(self, patch_id: str) -> dict:
        """
        Put a staged patch back to candidates, with the patches staged after
        it (see unstage_plan), in one atomic push (#97): the machinery of
        `release create --force-unstage` (half_orm_dev.unstaging), with the
        release branch reset to just before its staging.

        Returns:
            dict with 'version', 'patches' (put back to candidates), 'report'.
        """
        from half_orm_dev.git_transaction import GitTransactionError, LocalUpdateError
        from half_orm_dev.unstaging import Unstaging, UnstageError
        version, patches = self.unstage_plan(patch_id)
        tx = self._repo.transaction()
        unstaging = Unstaging(
            self._repo, tx, {version: patches}, f"patch unstage {patch_id}",
            self._releases_dir,
            closing="Rework them on their branches, then merge them again: "
                    "half_orm dev patch merge.")
        try:
            unstaging.apply()
            self._repo.hop_state.add_to(tx, f"patch unstage {patch_id}: {', '.join(patches)}")
            tx.publish(end_on=f"{PATCH_BRANCH_PREFIX}{patch_id}")
        except LocalUpdateError as e:
            # Published: nothing to roll back. .hop/ follows what this clone
            # knows of the origin, so that nothing is published again.
            self._repo.hop_state.refresh()
            click.echo(f"⚠️  Warning: {e}")
        except (UnstageError, GitTransactionError) as e:
            self._repo.hop_state.refresh()
            raise PatchManagerError(
                f"Patch '{patch_id}' not put back to candidates (nothing was "
                f"published): {e}") from e
        for unstaged in patches:
            self._update_patch_status_cache(unstaged, "candidate")
        return {'version': version, 'patches': patches, 'report': unstaging.report()}

    @with_dynamic_branch_lock(lambda self, patch_id, version: "ho-prod")
    def attach_patch(self, patch_id: str, version: str) -> dict:
        """
        Attach an detached patch to a release, under the ho-prod lock (cf.
        detach_patch).
        """
        return self._attach_patch(patch_id, version)

    def _attach_patch(self, patch_id: str, version: str) -> dict:
        """
        Attach an detached patch to a release (move from detached/ to root).

        Reverse of detach_patch(). Workflow:
        1. Validate patch is detached
        2. Validate target release exists (TOML file)
        3. Add patch to TOML as candidate
        4. Move directory from Patches/detached/ to Patches/
        5. Update cache
        6. Commit and sync changes

        Args:
            patch_id: Patch identifier to attach
            version: Target release version (e.g., "0.1.0")

        Returns:
            dict with 'patch_id', 'version', 'patch_path'

        Raises:
            PatchManagerError: If patch not found, not detached, or release doesn't exist
        """
        # 1. Get patch status
        status_map = self.get_patch_status_map()
        if patch_id not in status_map:
            raise PatchManagerError(f"Patch '{patch_id}' not found")

        patch_info = status_map[patch_id]
        status = patch_info.get("status")

        # 2. Validate: only detached patches can be attached
        if status == "candidate":
            raise PatchManagerError(
                f"Patch '{patch_id}' is already a candidate in release "
                f"{patch_info.get('version')}."
            )
        if status == "staged":
            raise PatchManagerError(
                f"Cannot attach staged patch '{patch_id}'. "
                "Staged patches are already integrated."
            )
        if status != "detached":
            raise PatchManagerError(
                f"Patch '{patch_id}' has unexpected status '{status}'."
            )

        # 3. Validate release exists and add to TOML
        release_file = ReleaseFile(version, self._releases_dir)
        if not release_file.file_path.exists():
            raise PatchManagerError(
                f"Release {version} not found. "
                f"No file {release_file.file_path.name} exists."
            )

        # Before changing anything: the frozen branch must be exactly what
        # origin has (a commit on it, or a rewrite, is not attached blindly).
        # compat(2.0.0a5, #61): a patch detached before ho-detached/ existed,
        # whose branch the 2.0.0a5 migration could not rename, still has its
        # ho-patch/ branch.
        detached_branch = f"{DETACHED_BRANCH_PREFIX}{patch_id}"
        patch_branch = f"{PATCH_BRANCH_PREFIX}{patch_id}"
        if self._branch_exists_anywhere(detached_branch):
            self._check_patch_branch_movable(detached_branch, allow_ahead=False)
        elif self._branch_exists_anywhere(patch_branch):
            detached_branch = None
        else:
            raise PatchManagerError(
                f"No branch for patch '{patch_id}': neither {detached_branch} "
                f"nor {patch_branch} exists, locally or on origin."
            )

        detached_path = self._schema_patches_dir / DETACHED_DIR / patch_id
        legacy_path = self._schema_patches_dir / LEGACY_DETACHED_DIR / patch_id
        new_path = self._schema_patches_dir / patch_id
        if detached_path.exists() and new_path.exists():
            raise self._two_copies_error(
                patch_id, [self._relative(new_path), self._relative(detached_path)])

        if self._repo.state_is_shared:
            return self._attach_patch_atomically(
                patch_id, version, release_file, detached_branch or patch_branch)

        release_file.add_patch(patch_id)
        self._repo.hgit.add(str(release_file.file_path))

        # 4. Move directory from detached/ to root
        # compat(2.0.0a5, #61): not recorded on this branch (detached before
        # the fix of #61 from another branch): taken from the patch's own
        # branch.
        if not detached_path.exists() and not new_path.exists():
            # Patches/<id> when the branch was never told it was detached.
            self._take_patch_directory_from(
                detached_branch or patch_branch,
                [detached_path, legacy_path, new_path]
            )
            # compat(2.0.0a7, #66): a branch frozen before 2.0.0a7 has it
            # under the old name.
            if legacy_path.exists():
                self._move_patch_directory(patch_id, legacy_path, detached_path)
            if new_path.exists() and not detached_path.exists():
                self._repo.hgit.add(self._relative(new_path))

        if detached_path.exists():
            self._move_patch_directory(patch_id, detached_path, new_path)

        # 5. Update cache
        self._update_patch_status_cache(patch_id, "candidate")

        # 6. Commit, and propagate the move (cf. _detach_patch). Since 2.1
        # (#93), on this release branch only: Patches/<id> belongs to no
        # other branch, and the Patches/detached/<id> they keep follows the
        # release's move (to Patches/staged/<id> at merge) when it reaches
        # them; the copy of a move that patch merge no longer copies made
        # the promotion conflict.
        self._repo.commit_and_sync_to_active_branches(
            message=f"[HOP] attach patch #{patch_id} to release %{version}",
            files=[self._relative(new_path)],
            removed_files=[self._relative(detached_path)],
            others=not self._repo.state_is_shared,
        )

        # 7. Thaw the branch, then bring it up to date with the release it
        # now belongs to (it was frozen since its detachment).
        if detached_branch:
            self._rename_patch_branch(detached_branch, patch_branch)
        merge = self._update_attached_patch_branch(patch_id, version)

        return {
            'patch_id': patch_id,
            'version': version,
            'patch_path': str(new_path),
            'branch': patch_branch,
            'merge': merge,
        }

    def _attach_patch_atomically(self, patch_id: str, version: str,
                                 release_file: ReleaseFile, branch: str) -> dict:
        """Attach a detached patch in one atomic push (2.1, #97).

        Built off the working tree, published together or not at all:
        - ho-release/<version>: the patch directory moved back to
          Patches/<id> (from Patches/detached/<id>, or taken from the
          patch's branch when the release never had it: compat #61);
        - ho-state: the patch a candidate of the release;
        - the patch's branch: ho-detached/<id> renamed ho-patch/<id>, with
          the release merged into it. Its own copy of the patch directory
          (Patches/detached/<id>) is the patch's work: it replaces the
          release's at Patches/<id>. A conflict leaves the merge to the
          developer: the branch is renamed as it is, and the patch attached.

        A frozen branch can hold a patch merged into a release that this
        release does not hold: one put back to candidates since (#97), or
        one staged in the release it was detached from. Merged as it is, it
        would bring that patch in unmerged. Such a branch is rebased first:
        its own commits replayed without the merges (cf. unstaging), on the
        last commit of the release that its tag ho-patch/<number> holds;
        recorded in rewrites.toml for the clones of its owner. A conflict in
        hand-written code: nothing is published.

        Refused (someone pushed meanwhile): .hop/ is brought back to
        origin/ho-state; nothing was published, nothing changed locally.
        """
        from half_orm_dev.git_transaction import (
            CherryPickConflictError, GitTransactionError, LocalUpdateError)
        from half_orm_dev.unstaging import UnstageError, rebase_own_commits, record_rewrites
        release_branch = f"ho-release/{version}"
        patch_branch = f"{PATCH_BRANCH_PREFIX}{patch_id}"
        tx = self._repo.transaction()
        release_head = tx.local_sha(release_branch)
        if release_head is None:
            raise PatchManagerError(f"{release_branch} does not exist in this clone.")
        tip = frozen = tx.local_sha(branch) or tx.remote_sha(branch)
        foreign = self._foreign_patches(tx, patch_id, tip, release_head)
        if foreign:
            try:
                tip = rebase_own_commits(self._repo, tx, patch_id, branch, tip, release_head)
            except CherryPickConflictError as e:
                raise PatchManagerError(
                    f"Patch {patch_id} not attached (nothing was published): {branch} "
                    f"holds {', '.join(foreign)}, merged into a release but not into "
                    f"{release_branch}, and its commit {e.commit[:12]} conflicts "
                    f"without it in: {', '.join(e.paths)}.\n"
                    f"Take that dependency out of the patch, or attach it once "
                    f"{', '.join(foreign)} {'is' if len(foreign) == 1 else 'are'} "
                    f"merged into {release_branch}.") from e
            except UnstageError as e:
                raise PatchManagerError(f"Patch {patch_id} not attached: {e}") from e
        root = f"Patches/{patch_id}"
        # compat(2.0.0a7, #66): Patches/orphaned/<id> on a branch frozen
        # before 2.0.0a7.
        sources = [f"Patches/{DETACHED_DIR}/{patch_id}",
                   f"Patches/{LEGACY_DETACHED_DIR}/{patch_id}"]

        # The release: its copy of the patch directory back at Patches/<id>.
        changes = self._directory_back_to_root(tx, release_head, root, sources)
        if not changes and not tx.entries(release_head, root):
            # compat(2.0.0a5, #61): never recorded on the release, taken
            # from the patch's own branch.
            for path in sources + [root]:
                found = tx.entries(tip, path)
                if found:
                    changes = {root + p[len(path):]: e for p, e in found.items()}
                    break
        release_commit = tx.commit(
            release_head, f"[HOP] attach patch #{patch_id} to release %{version}",
            changes) or release_head

        new_tip, merge = self._merge_release_into_attached(
            tx, tip, release_commit, patch_id, version, root, sources)

        release_file.add_patch(patch_id)
        if new_tip != frozen and foreign:
            record_rewrites(self._repo.base_dir, [(patch_branch, branch, frozen, new_tip)],
                            f"release attach-patch {patch_id}")
        try:
            if release_commit != release_head:
                tx.update(release_branch, release_commit)
            self._repo.hop_state.add_to(tx, f"release attach-patch {patch_id} → {version}")
            if branch != patch_branch:
                if tx.remote_sha(branch):
                    tx.delete(branch)
                tx.create(patch_branch, new_tip)
            elif new_tip != frozen:
                tx.update(patch_branch, new_tip)
            tx.publish(end_on=release_branch)
        except LocalUpdateError as e:
            # Attached on the origin: nothing to roll back. .hop/ follows
            # what this clone knows of the origin, so that nothing is published again.
            self._repo.hop_state.refresh()
            click.echo(f"⚠️  Warning: {e}")
        except GitTransactionError as e:
            self._repo.hop_state.refresh()
            raise PatchManagerError(
                f"Patch {patch_id} not attached (nothing was published): {e}") from e

        git = self._repo.hgit._HGit__git_repo.git
        try:
            git.branch(f'--set-upstream-to=origin/{patch_branch}', patch_branch)
        except GitCommandError:
            pass  # only the tracking of the local branch: git push -u sets it
        self._update_patch_status_cache(patch_id, "candidate")
        return {
            'patch_id': patch_id,
            'version': version,
            'patch_path': str(self._schema_patches_dir / patch_id),
            'branch': patch_branch,
            'merge': merge,
            'rebased_without': foreign,
        }

    def _foreign_patches(self, tx, patch_id: str, tip: str, release_head: str) -> List[str]:
        """The patches merged into a release (staged, or put back to
        candidates since) that the branch at tip holds and release_head does
        not: holding a patch is holding its first own commit. A merged patch
        whose own commits cannot be told (no tag ho-patch/<number>) is left
        out."""
        from half_orm_dev.unstaging import UnstageError, merged_patches, own_commits
        foreign = []
        for other, other_tip in merged_patches(tx, self._repo.base_dir):
            if other == patch_id or other in foreign:
                continue
            try:
                first = own_commits(tx, other, f'ho-staged/{other}', other_tip)[0]
            except UnstageError:
                continue
            if tx.is_ancestor(first, tip) and not tx.is_ancestor(first, release_head):
                foreign.append(other)
        return foreign

    @staticmethod
    def _directory_back_to_root(tx, commit: str, root: str, sources: List[str]) -> dict:
        """The changes that move the first of sources commit has to root
        (replacing what root holds there); {} if it has none of them."""
        for source in sources:
            found = tx.entries(commit, source)
            if found:
                changes = {path: None for path in tx.entries(commit, root)}
                changes.update({path: None for path in found})
                changes.update({root + p[len(source):]: e for p, e in found.items()})
                return changes
        return {}

    def _merge_release_into_attached(self, tx, tip: str, release_commit: str,
                                     patch_id: str, version: str, root: str,
                                     sources: List[str]) -> tuple:
        """The merge of release_commit into the branch of an attached patch
        (at tip), built with git merge-tree (cf. _update_attached_patch_branch).

        Returns:
            (new tip, {'status': 'merged' | 'up-to-date' | 'conflict'[, 'message']})
        """
        if tx.is_ancestor(release_commit, tip):
            return tip, {'status': 'up-to-date'}
        release_branch = f"ho-release/{version}"
        patch_branch = f"{PATCH_BRANCH_PREFIX}{patch_id}"
        result = tx._run('merge-tree', '--write-tree', '-z', '--name-only',
                         tip, release_commit, check=False)
        if result.returncode != 0:
            fields = result.stdout.split('\0')
            unmerged = []
            for field in fields[1:]:
                if not field:
                    break
                unmerged.append(field)
            return tip, {
                'status': 'conflict',
                'message': (
                    f"{patch_branch} conflicts with {release_branch}"
                    f" ({', '.join(dict.fromkeys(unmerged)) or 'merge failed'}).\n"
                    f"The patch is attached; merge the release into it by hand:\n"
                    f"  git checkout {patch_branch}\n"
                    f"  git merge {release_branch}\n"
                    f"  # resolve, commit, push"
                ),
            }
        tree = result.stdout.split('\0')[0]
        changes = self._directory_back_to_root(tx, tree, root, sources)
        if changes:
            tree = tx._tree_with(tree, changes)
        merge = tx.commit_tree(
            tree, tip, f"[HOP] Merge %{version} into #{patch_id} (attach)", release_commit)
        return merge, {'status': 'merged'}

    # ------------------------------------------------------------------
    # Patch branch moves (detach / attach)
    # ------------------------------------------------------------------

    def _two_copies_error(self, patch_id: str, paths: List[str]) -> PatchManagerError:
        """
        The patch is (or would be) at two paths: nothing is chosen for the
        developer, nothing is deleted.
        """
        listed = '\n'.join(f"  {path}" for path in paths)
        return PatchManagerError(
            f"Patch '{patch_id}' has two directories:\n{listed}\n"
            f"Nothing was changed. Keep the right copy (git rm -r the other, "
            f"commit, push), then retry."
        )

    def _move_patch_directory(self, patch_id: str, source: Path, destination: Path) -> None:
        """
        git mv a patch directory. An existing destination is refused:
        `git mv` would move the source into it (<destination>/<id>/).
        """
        if destination.exists():
            raise self._two_copies_error(
                patch_id, [self._relative(source), self._relative(destination)])
        destination.parent.mkdir(parents=True, exist_ok=True)
        self._repo.hgit.mv(str(source), str(destination))

    def _relative(self, path: Path) -> str:
        """Path relative to the repository root, as git takes it."""
        return str(Path(path).resolve().relative_to(Path(self._repo.base_dir).resolve()))

    def _take_patch_directory_from(self, branch: str, paths: List[Path]) -> None:
        """
        Check out, from `branch`, the first of `paths` it has (best effort).

        The local branch is used when there is one, origin's otherwise. A
        branch without any of the paths leaves the working tree unchanged.
        """
        hgit = self._repo.hgit
        if hgit.branch_exists(branch):
            ref = branch
        elif f"origin/{branch}" in hgit.get_remote_branches():
            ref = f"origin/{branch}"
        else:
            return
        for path in paths:
            try:
                hgit._HGit__git_repo.git.checkout(ref, '--', self._relative(path))
                return
            except GitCommandError:
                continue

    def _branch_exists_anywhere(self, branch: str) -> bool:
        """True if the branch exists locally or on origin."""
        hgit = self._repo.hgit
        return (hgit.branch_exists(branch)
                or f"origin/{branch}" in hgit.get_remote_branches())

    def _check_patch_branch_movable(self, branch: str, allow_ahead: bool) -> None:
        """
        Make sure `branch` can be renamed on origin without losing anything.

        The rename publishes the local branch under its new name and deletes
        the old name on origin: the local branch must hold everything origin
        has. A local branch behind origin is brought up to date; one that
        diverged (history rewritten here or on origin) is refused. With
        allow_ahead (detach), local commits not yet on origin are accepted:
        the detach commit pushes them.

        Raises:
            PatchManagerError: if the branch diverged from origin, or (without
                allow_ahead) has commits origin does not have.
        """
        hgit = self._repo.hgit
        try:
            hgit.fetch_from_origin()
        except GitCommandError as e:
            raise PatchManagerError(f"Cannot fetch from origin to check {branch}: {e}")

        if not hgit.branch_exists(branch) or f"origin/{branch}" not in hgit.get_remote_branches():
            return  # only one side: nothing to reconcile

        synced, status = hgit.is_branch_synced(branch)
        if synced or (status == "ahead" and allow_ahead):
            return
        git_repo = hgit._HGit__git_repo
        if status == "behind":
            if hgit.branch == branch:
                git_repo.git.reset('--hard', f"origin/{branch}")
            else:
                git_repo.git.branch('-f', branch, f"origin/{branch}")
            return
        raise PatchManagerError(
            f"{branch} is {status} compared to origin/{branch}.\n"
            f"Make both identical first, for instance:\n"
            f"  git checkout {branch}\n"
            f"  git reset --hard origin/{branch}   # keep origin's version\n"
            f"  # or: git push --force origin {branch}   # keep the local one"
        )

    def _rename_patch_branch(self, old: str, new: str) -> Optional[str]:
        """
        Rename a patch branch locally and on origin.

        A branch that exists nowhere (patch created without one) is left
        alone. A failed rename is not fatal: the release files are already
        committed; the user is told how to finish it by hand.

        Returns:
            The new branch name, or None if nothing was renamed.
        """
        if not self._branch_exists_anywhere(old):
            return None
        try:
            self._repo.hgit.rename_branch_with_remote(old, new)
        except GitCommandError as e:
            click.echo(utils.Color.red(
                f"⚠️  Could not rename {old} → {new}: {e}\n"
                f"   Finish it by hand:\n"
                f"     git push origin {old}:refs/heads/{new} :refs/heads/{old}\n"
                f"     git branch -m {old} {new}"
            ), err=True)
            return None
        return new

    def _update_attached_patch_branch(self, patch_id: str, version: str) -> dict:
        """
        Merge ho-release/<version> into the patch branch just attached.

        The branch was frozen since its detachment: it lacks what the release
        received meanwhile, starting with its own move from Patches/detached/
        back to Patches/. .hop/ is taken from the release (the branch's copy
        is stale by construction). Any other conflict is left to the
        developer: the merge is aborted and the patch stays attached.

        Returns:
            dict with 'status' ('merged', 'up-to-date' or 'conflict') and,
            for a conflict, 'message'.
        """
        hgit = self._repo.hgit
        git_repo = hgit._HGit__git_repo
        release_branch = f"ho-release/{version}"
        patch_branch = f"{PATCH_BRANCH_PREFIX}{patch_id}"
        if not hgit.branch_exists(patch_branch):
            return {'status': 'no-branch'}

        current = hgit.branch
        try:
            hgit.checkout(patch_branch)
            before = git_repo.head.commit.hexsha
            try:
                hgit.merge(
                    release_branch, no_commit=True,
                )
            except GitCommandError:
                unmerged = [
                    f for f in git_repo.git.diff('--name-only', '--diff-filter=U').splitlines()
                    if f.strip()
                ]
                if not unmerged or any(not f.startswith('.hop/') for f in unmerged):
                    self._abort_merge_in_progress()
                    return {
                        'status': 'conflict',
                        'message': (
                            f"{patch_branch} conflicts with {release_branch}"
                            f" ({', '.join(unmerged) or 'merge failed'}).\n"
                            f"The patch is attached; merge the release into it by hand:\n"
                            f"  git checkout {patch_branch}\n"
                            f"  git merge {release_branch}\n"
                            f"  # resolve, commit, push"
                        ),
                    }
            base = Path(self._repo.base_dir)
            try:
                # .hop/ is the release's, conflict or not (before 2.1: since
                # 2.1, #92, the code branches have no .hop/).
                if not self._repo.state_is_shared:
                    git_repo.git.checkout(release_branch, '--', '.hop/')
                    hgit.add('.hop/')
                # The patch directory belongs at Patches/<id> again. When the
                # branch never had it there, both sides added it at different
                # paths: the release at Patches/<id> (attach), the branch at
                # Patches/detached/<id> (detach). The branch's copy is the
                # patch's own work: it replaces the release's.
                # compat(2.0.0a7, #66): Patches/orphaned/<id> on a branch
                # frozen before 2.0.0a7.
                root_dir = Path('Patches') / patch_id
                for name in (DETACHED_DIR, LEGACY_DETACHED_DIR):
                    detached_dir = Path('Patches') / name / patch_id
                    if (base / detached_dir).exists():
                        if (base / root_dir).exists():
                            git_repo.git.rm('-r', '-q', '-f', '--', str(root_dir))
                        hgit.mv(str(detached_dir), str(root_dir))

                merging = (base / '.git' / 'MERGE_HEAD').exists()
                if merging or git_repo.git.status('--porcelain', '--untracked-files=no').strip():
                    hgit.commit('-m', f'[HOP] Merge %{version} into #{patch_id} (attach)')
            except GitCommandError as e:
                # Back to the branch as it was, nothing half done.
                if (base / '.git' / 'MERGE_HEAD').exists():
                    self._abort_merge_in_progress()
                git_repo.git.reset('--hard', before)
                return {
                    'status': 'conflict',
                    'message': (
                        f"Could not merge {release_branch} into {patch_branch}: {e}\n"
                        f"The patch is attached; merge the release into it by hand:\n"
                        f"  git checkout {patch_branch}\n"
                        f"  git merge {release_branch}\n"
                        f"  # resolve, commit, push"
                    ),
                }
            if git_repo.head.commit.hexsha == before:
                return {'status': 'up-to-date'}
            try:
                hgit.push_branch(patch_branch)
            except GitCommandError as e:
                return {
                    'status': 'conflict',
                    'message': (
                        f"{patch_branch} was updated with {release_branch} but not "
                        f"pushed: {e}\n  git push origin {patch_branch}"
                    ),
                }
            return {'status': 'merged'}
        finally:
            try:
                hgit.checkout(current)
            except GitCommandError:
                pass
