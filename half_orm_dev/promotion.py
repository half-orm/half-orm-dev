"""
The promotion of a release: candidate (rc), production (prod), hotfix.

The three go through _promote(): validation on a temporary branch, then
everything is built in the clone and published in one atomic push. A failure
up to there puts the clone back as it was.
"""

import os
import re
import sys

from pathlib import Path
from typing import Optional, Literal

import click

from git.exc import GitCommandError
from packaging.version import Version, InvalidVersion
from half_orm import utils
from half_orm_dev.decorators import with_dynamic_branch_lock
from half_orm_dev.errors import ReleaseFileError, ReleaseManagerError
from half_orm_dev.release_file import ReleaseFile


class Promotion:
    """Promotes the smallest release in preparation, or the hotfix."""

    def __init__(self, repo, context, prod_merge):
        """
        Args:
            repo: the Repo.
            context: the ReleaseContext, to read the releases and replay them.
            prod_merge: the ProdMerge, to bring ho-prod into the other releases.
        """
        self._repo = repo
        self._context = context
        self._prod_merge = prod_merge
        self._releases_dir = Path(repo.releases_dir)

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
            production = Version(self._context._get_production_version()).base_version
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
                merged_releases = self._prod_merge._merge_prod_into_releases_in_preparation(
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
        rc_files = self._context._get_label_files(version, 'rc')
        if not rc_files:
            return
        last = rc_files[-1]
        number = int(re.search(r'-rc(\d+)\.txt$', last.name).group(1))
        since = []
        in_rc = set(self._context.read_release_patches(last.name))
        staged = [p for p in release_file.get_patches(status='staged') if p not in in_rc]
        if staged:
            since.append(f"patches staged since: {', '.join(staged)}")
        production = self._context._get_production_version()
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

        self._context._apply_release_patches(version, hotfix=(target == 'hotfix'))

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
            patch_ids = self._context.read_release_patches(f"{prod_version}.txt")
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
        files = self._context._get_label_files(version, label)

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
