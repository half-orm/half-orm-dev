"""
ho-prod brought into the releases in preparation (#72), after a promotion or
a quick-fix (#78), and the quick-fix itself.
"""

from git.exc import GitCommandError
from packaging.version import Version, InvalidVersion
from half_orm_dev.decorators import with_dynamic_branch_lock
from half_orm_dev.errors import ReleaseManagerError


class ProdMerge:
    """Merges ho-prod into the releases in preparation; quick-fix."""

    def __init__(self, repo, context):
        """
        Args:
            repo: the Repo.
            context: the ReleaseContext, to rebuild a release (restore_to_release).
        """
        self._repo = repo
        self._context = context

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
        self._context.restore_to_release(version)
        modules.generate(self._repo)
        hgit.add(self._repo.name)
        # generate() also writes under tests/ (constraints.txt, generated
        # tests): committed with the package.
        modules.stage_generated_tests(git_repo.git, self._repo.base_dir)
        if git_repo.git.diff('--cached', '--name-only').strip():
            hgit.commit('-m', f"[HOP] Regenerate %{version} on production %{prod_version}")
        hgit.checkout(branch)
