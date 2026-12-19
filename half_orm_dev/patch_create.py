"""
patch create: the release that gets the patch, then its number reserved (the tag
ho-patch/<number>), its branch, its directory and its line in the release file,
in one atomic push.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import List, Optional
import click
from git.exc import GitCommandError

from half_orm import utils
from half_orm_dev.decorators import with_dynamic_branch_lock
from half_orm_dev.errors import PatchManagerError
from half_orm_dev.patch_validator import PatchValidator
from half_orm_dev.release_file import ReleaseFile, ReleaseFileError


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


class PatchCreate:
    """Creates a patch in a release in preparation."""

    def __init__(self, repo, patches):
        """
        Args:
            repo: the Repo.
            patches: the PatchManager: directories, status and branches of the patches.
        """
        self._repo = repo
        self._patches = patches
        self._releases_dir = Path(repo.releases_dir)
        self._validator = PatchValidator()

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
            info = self._patches.get_patch_status_map().get(other_id, {})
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
        try:
            # Step 6: Fetch all references from remote (branches + tags) - with lock held
            self._fetch_from_remote()

            # Step 6.5: Validate ho-release/X.Y.Z is synced with origin
            self._validate_branch_synced_with_origin(release_branch)

            # Step 7: Check patch number available (via tag, with up-to-date state)
            self._check_patch_id_available(normalized_id)

            # One atomic push (#94): nothing to roll back.
            return self._create_patch_atomically(
                normalized_id, release_branch, release_version, description, before)
        except Exception as e:
            raise PatchManagerError(f"Patch creation failed: {e}")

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
            self._patches.get_patch_directory_path(patch_id, "candidate") / "README.md", self._repo.base_dir)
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
            'patch_dir': self._patches.get_patch_directory_path(patch_id, "candidate"),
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
            for patch_id, info in self._patches._build_patch_status_map().items()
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
            self._patches._add_patch_to_status_cache(patch_id, "candidate", version)
        except ReleaseFileError as e:
            raise PatchManagerError(str(e))
