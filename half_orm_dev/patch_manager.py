"""
PatchManager module for half-orm-dev

Manages Patches/patch-name/ directory structure, SQL/Python files,
and README.md generation for the patch-centric workflow.
"""

from __future__ import annotations

import shutil
import subprocess
from functools import cached_property
from pathlib import Path
from typing import List, Dict, Optional, Tuple
from dataclasses import dataclass
import click
from git.exc import GitCommandError

from half_orm import utils
from half_orm_dev import constraints, modules, undefined_names
from half_orm_dev.release_file import ReleaseFile, ReleaseFileError
from half_orm_dev.venv_setup import sync_project_venv, VenvSetupError
from half_orm_dev.file_executor import (
    execute_sql_file, execute_sql_file_psql, execute_python_file,
    FileExecutionError
)
from half_orm_dev.errors import PatchManagerError, PatchStructureError
from half_orm_dev.patch_create import PatchCreate, patch_readme
from half_orm_dev.patch_merge import PatchMerge
from half_orm_dev.patch_moves import PatchMoves
from half_orm_dev.patch_names import DETACHED_DIR
from .patch_validator import PatchValidator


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

    # ── patch create (patch_create.py) ───────────────────────────────────

    @cached_property
    def patch_create(self) -> PatchCreate:
        "Creation of a patch in a release."
        return PatchCreate(self._repo, self)

    def select_release_for_new_patch(self, *args, **kwargs) -> str:
        "See PatchCreate.select_release_for_new_patch()."
        return self.patch_create.select_release_for_new_patch(*args, **kwargs)

    def create_patch(self, *args, **kwargs) -> dict:
        "See PatchCreate.create_patch()."
        return self.patch_create.create_patch(*args, **kwargs)

    # ── patch detach, attach, unstage (patch_moves.py) ───────────────────

    @cached_property
    def patch_moves(self) -> PatchMoves:
        "A patch out of its release, into another, or back to candidate."
        return PatchMoves(self._repo, self)

    def detach_patch(self, patch_id: str) -> dict:
        "See PatchMoves.detach_patch()."
        return self.patch_moves.detach_patch(patch_id)

    def _detach_patch(self, patch_id: str) -> dict:
        "See PatchMoves._detach_patch() (without the lock: the promotion holds it)."
        return self.patch_moves._detach_patch(patch_id)

    def unstage_plan(self, patch_id: str) -> Tuple[str, List[str]]:
        "See PatchMoves.unstage_plan()."
        return self.patch_moves.unstage_plan(patch_id)

    def unstage_patch(self, patch_id: str) -> dict:
        "See PatchMoves.unstage_patch()."
        return self.patch_moves.unstage_patch(patch_id)

    def attach_patch(self, patch_id: str, version: str) -> dict:
        "See PatchMoves.attach_patch()."
        return self.patch_moves.attach_patch(patch_id, version)

    # ── patch merge (patch_merge.py) ─────────────────────────────────────

    @cached_property
    def patch_merge(self) -> PatchMerge:
        "Validation of a patch and its merge into its release."
        return PatchMerge(self._repo, self)

    def get_patch_close_info(self) -> dict:
        "See PatchMerge.get_patch_close_info()."
        return self.patch_merge.get_patch_close_info()

    def merge_patch(self) -> dict:
        "See PatchMerge.merge_patch()."
        return self.patch_merge.merge_patch()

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

        if (self._repo.hgit.branch or '').startswith('ho-patch/'):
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

        # Note: KeyboardInterrupt (Ctrl+C) is not caught here - it inherits from
        # BaseException, not Exception, so it will propagate up to the decorator
        # where the lock will be properly released in the finally block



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

