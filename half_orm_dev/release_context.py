"""
The releases as recorded in .hop/, and the replay of their patches.

- the production version (model/schema.sql) and the releases in preparation
  (releases/*-patches.toml), in this clone or as published;
- the patches of a release, read from its files, in the order they apply;
- the database rebuilt up to a release: production, then those patches.
"""

import os
import re

from pathlib import Path
from typing import Optional, Tuple, List, Dict

from packaging.version import Version, InvalidVersion
from half_orm_dev.errors import ReleaseFileError, ReleaseManagerError
from half_orm_dev.release_file import ReleaseFile


class ReleaseContext:
    """Reads the releases of a repository and replays their patches."""

    def __init__(self, repo):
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
