"""
patch merge: a patch is validated, then merged into its release.

The validation runs on a temporary branch, ho-validate/<id>: the release with
the patch merged, applied to a restored database, and the tests of the
project. Nothing reaches the release if it fails.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path
from typing import List, Optional
import click
from git.exc import GitCommandError
from packaging.version import Version, InvalidVersion

from half_orm import utils
from half_orm_dev import modules, undefined_names
from half_orm_dev.decorators import with_dynamic_branch_lock
from half_orm_dev.errors import PatchManagerError
from half_orm_dev.patch_names import STAGED_BRANCH_PREFIX
from half_orm_dev.release_file import ReleaseFile, ReleaseFileError


class PatchMerge:
    """Validates the patch of the current branch and merges it into its release."""

    def __init__(self, repo, patches):
        """
        Args:
            repo: the Repo.
            patches: the PatchManager: files, status and application of the patches.
        """
        self._repo = repo
        self._patches = patches
        self._releases_dir = Path(repo.releases_dir)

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
        structure = self._patches.get_patch_structure(patch_id)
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
        #    One that is no longer on the origin is a leftover.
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
        self._patches._ensure_name_is_free(self._repo.transaction(), patch_branch, staged_branch, "merge")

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
        # The release branch, ho-state and the rename of the patch branch, in
        # one push (#93, #94); nothing is copied to the other branches.
        self._publish_merge(patch_id, version, release_branch, release_head,
                            current_branch, move_message)

        return {
            'version': version,
            'patch_id': patch_id,
            'patches_file': f".hop/releases/{version}-patches.toml",
            'merged_into': release_branch,
            'staged_branch': staged_branch,
        }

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
                    self._patches._check_staged_patch_available(pid, version)

                self._repo.restore_database_from_schema()

                # Staged patches are read from Patches/staged/ explicitly:
                # a branch cut while one of them was still a candidate may
                # keep an outdated copy at Patches/{id}, which the
                # filesystem-first resolution would prefer.
                for pid in staged_patches:
                    self._patches.apply_patch_files(pid, self._repo.model, status="staged")

                self._patches.apply_patch_files(patch_id, self._repo.model)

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
            for line in self._patches.constraints_warning(release_branch):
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
        # The release files are in ho-state, at .hop/, brought to the origin's
        # at the start of the command: the record (#92).
        path = Path(self._repo.releases_dir) / f"{version}-patches.toml"
        if not path.is_file():
            return []
        return ReleaseFile.parse_patches(path.read_text(encoding='utf-8'), status="staged")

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
            old_path = self._patches.get_patch_directory_path(patch_id, "candidate")
            new_path = self._patches.get_patch_directory_path(patch_id, "staged")

            if old_path.exists():
                self._patches._move_patch_directory(patch_id, old_path, new_path)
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
            self._patches._update_patch_status_cache(patch_id, "staged", merge_commit)

        except ReleaseFileError as e:
            raise PatchManagerError(str(e))
        except PatchManagerError:
            raise  # Re-raise our own errors
        except Exception as e:
            raise PatchManagerError(
                f"Failed to move patch to staged: {e}"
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
