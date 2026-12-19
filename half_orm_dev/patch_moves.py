"""
A patch moved between releases: detach (out of its release, its branch frozen),
attach (into a release), unstage (staged to candidate again). Each is one
atomic push.
"""

from __future__ import annotations

from pathlib import Path
from typing import List, Tuple
import click
from git.exc import GitCommandError

from half_orm_dev.decorators import with_dynamic_branch_lock
from half_orm_dev.errors import PatchManagerError
from half_orm_dev.patch_names import (
    PATCH_BRANCH_PREFIX, DETACHED_BRANCH_PREFIX,
    DETACHED_DIR, LEGACY_DETACHED_DIR,
)
from half_orm_dev.release_file import ReleaseFile


class PatchMoves:
    """Detaches, attaches and un-stages patches."""

    def __init__(self, repo, patches):
        """
        Args:
            repo: the Repo.
            patches: the PatchManager: directories, status and branches of the patches.
        """
        self._repo = repo
        self._patches = patches
        self._schema_patches_dir = Path(repo.base_dir) / "Patches"
        self._releases_dir = Path(repo.releases_dir)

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
        status_map = self._patches.get_patch_status_map()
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
        self._patches._check_patch_branch_movable(patch_branch, allow_ahead=True)
        detached_path = self._patches.get_patch_directory_path(patch_id, "detached")
        if detached_path.exists():
            raise self._patches._two_copies_error(
                patch_id,
                [self._patches._relative(self._patches.get_patch_directory_path(patch_id, "candidate")),
                 self._patches._relative(detached_path)])

        release_file = ReleaseFile(version, self._releases_dir)
        return self._detach_patch_atomically(patch_id, version, release_file)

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
            self._patches._ensure_name_is_free(tx, patch_branch, detached_branch, "detach")
            if tx.entries(tip, root) and tx.entries(tip, detached):
                raise self._patches._two_copies_error(patch_id, [root, detached])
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
        self._patches._update_patch_status_cache(patch_id, "detached")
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
        info = self._patches.get_patch_status_map().get(patch_id)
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
            self._patches._update_patch_status_cache(unstaged, "candidate")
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
        status_map = self._patches.get_patch_status_map()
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
        if self._patches._branch_exists_anywhere(detached_branch):
            self._patches._check_patch_branch_movable(detached_branch, allow_ahead=False)
        elif self._patches._branch_exists_anywhere(patch_branch):
            detached_branch = None
        else:
            raise PatchManagerError(
                f"No branch for patch '{patch_id}': neither {detached_branch} "
                f"nor {patch_branch} exists, locally or on origin."
            )

        detached_path = self._schema_patches_dir / DETACHED_DIR / patch_id
        new_path = self._schema_patches_dir / patch_id
        if detached_path.exists() and new_path.exists():
            raise self._patches._two_copies_error(
                patch_id, [self._patches._relative(new_path), self._patches._relative(detached_path)])

        return self._attach_patch_atomically(
            patch_id, version, release_file, detached_branch or patch_branch)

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
        self._patches._update_patch_status_cache(patch_id, "candidate")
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
        (at tip), built with git merge-tree.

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
