"""
The branches of this clone and those of the origin.

- before a command that changes the origin: nothing uncommitted, every ho-*
  branch brought up to date (#70), the branches of merged patches left out (#82);
- for the migrations: what one changed, published on every shared branch in
  one atomic push (#94).
"""

from __future__ import annotations

import os
import sys

from pathlib import Path
from typing import Optional

from git.exc import GitCommandError
from packaging import version

from half_orm_dev import sync_lock
from half_orm_dev.config import Config
from half_orm_dev.errors import OutdatedHalfORMDevError, RepoError
from half_orm_dev.hgit import same_repository
from half_orm_dev.hop_state import HopStateError
from half_orm_dev.release_file import tomli

from .utils import hop_version


class OriginSync:
    """Keeps the branches of a Repo in step with its origin."""

    def __init__(self, repo):
        self._repo = repo

    def hop_sync_targets(self, source_branch: str, patch_branch: str = None) -> tuple:
        """
        The branches that receive the .hop/ of source_branch.

        All the active branches that exist on the origin (ho-prod, the
        release branches, the patch branches; ho-staged/* are frozen), but
        the source, the release branches of a later version than a source
        release branch, and the ho-patch/X whose patch is merged (#82).
        Since 2.1 (#93), no patch branch, but patch_branch: the branch of
        the patch a command moves (detach, attach).

        Returns:
            (targets, skipped): the branch names, and the skipped ones with
            the reason ("ho-patch/X (merged)").
        """
        branches_status = self._repo.hgit.get_active_branches_status()
        # Only branches that still exist on the origin: a stale local branch
        # (ho-patch/X renamed ho-staged/X) is not synced.
        patch_branches = [b['name'] for b in branches_status.get('patch_branches', [])
                          if b.get('exists_on_remote', True)]
        release_branches = [b['name'] for b in branches_status.get('release_branches', [])
                            if b.get('exists_on_remote', True)]
        all_branches = ['ho-prod'] + release_branches + patch_branches

        source_version = None
        if source_branch.startswith('ho-release/'):
            try:
                source_version = version.parse(source_branch.replace('ho-release/', ''))
            except ValueError:
                pass

        # A ho-patch/X whose patch is merged is a leftover: committing to it
        # and pushing it would bring it back on every clone (#82).
        dead = self.dead_patch_branches()

        # A patch branch is the developer's only (#93): half-orm-dev writes
        # nothing on it after its creation.
        targets, skipped = [], []
        for branch in all_branches:
            if branch == source_branch:
                continue
            if branch.startswith('ho-patch/') and branch != patch_branch:
                continue
            if branch in dead:
                skipped.append(f"{branch} ({dead[branch]})")
                continue
            if source_version and branch.startswith('ho-release/'):
                try:
                    if version.parse(branch.replace('ho-release/', '')) > source_version:
                        skipped.append(f"{branch} (version > {source_version})")
                        continue
                except ValueError:
                    pass
            targets.append(branch)
        return targets, skipped

    def dead_patch_branches(self, ref: Optional[str] = None) -> dict:
        """The ho-patch/* branches that must not exist any more (#82).

        `patch merge` renames ho-patch/X to ho-staged/X: once X is staged
        in a release (status staged in X.Y.Z-patches.toml) or listed in a
        release file (X.Y.Z.txt, rc, hotfix), a ho-patch/X branch is a
        leftover, and pushing it again only brings it back to every clone.

        Read from the working tree, or from `ref` (e.g. 'origin/ho-prod',
        to know what the origin says right after a fetch).

        Returns {branch: reason}, e.g. {'ho-patch/2-feature': 'in release
        0.2.0'}.
        """
        files = {}  # file name in .hop/releases/ -> content
        if ref is None:
            releases_dir = Path(self._repo.base_dir) / '.hop' / 'releases'
            if releases_dir.is_dir():
                for path in releases_dir.iterdir():
                    if path.suffix in ('.txt', '.toml') and path.is_file():
                        files[path.name] = path.read_text(encoding='utf-8')
        else:
            git = self._repo.hgit._HGit__git_repo.git
            # ho-state has the release files at its root (#92).
            prefix = 'releases/' if ref.endswith('ho-state') else '.hop/releases/'
            try:
                names = git.ls_tree('--name-only', ref, prefix).splitlines()
            except GitCommandError:
                return {}
            for name in names:
                if name.endswith(('.txt', '.toml')):
                    try:
                        files[os.path.basename(name)] = git.show(f'{ref}:{name}')
                    except GitCommandError:
                        pass

        dead = {}
        for name, content in sorted(files.items()):
            if name.endswith('-patches.toml'):
                version = name[:-len('-patches.toml')]
                try:
                    patches = tomli.loads(content).get('patches', {})
                except tomli.TOMLDecodeError:
                    continue
                for patch_id, entry in patches.items():
                    if isinstance(entry, dict) and entry.get('status') == 'staged':
                        dead.setdefault(
                            f'ho-patch/{patch_id}', f'merged into release {version}')
            elif name.endswith('.txt'):
                version = name[:-len('.txt')]
                for line in content.splitlines():
                    patch_id = line.strip()
                    if patch_id and not patch_id.startswith('#'):
                        dead[f'ho-patch/{patch_id}'] = f'in release {version}'
        return dead

    def _dead_patch_branches_after_fetch(self) -> dict:
        """Dead patch branches, for HGit.sync_active_branches: what the
        origin says (ho-prod's .hop/ just fetched), and what this clone
        already knows (#82)."""
        # Before 2.1, ho-prod's .hop/; since, ho-state (#92).
        ref = 'origin/ho-state' if self._repo.state_is_shared else 'origin/ho-prod'
        dead = self.dead_patch_branches(ref)
        for branch, reason in self.dead_patch_branches().items():
            dead.setdefault(branch, reason)
        return dead

    def _report_dead_patch_branches(self, sync_result: dict) -> None:
        """Say, once per process, which branches of merged patches the
        origin still has and were ignored (#82)."""
        skipped = sync_result.get('skipped') if isinstance(sync_result, dict) else None
        if not isinstance(skipped, list):
            return
        reported = self.__dict__.setdefault('_dead_branches_reported', set())
        dead_on_origin = [
            (branch, status[len('dead: '):])
            for branch, status in skipped
            if status.startswith('dead: ') and branch not in reported]
        if not dead_on_origin:
            return
        reported.update(branch for branch, _ in dead_on_origin)
        print(
            "⚠️  Branches of patches already merged are still on the origin; ignored:\n"
            + '\n'.join(f"  • {b} ({reason})" for b, reason in dead_on_origin)
            + "\n  To delete them: half_orm dev check",
            file=sys.stderr)

    def drop_leftover_recovery_refs(self) -> list:
        """Delete the recovery refs left by earlier commands (#81).
        compat(2.2.0a1, #94): only a half_orm_dev before 2.2.0-a1 writes some.

        Not while a sync it interrupted is pending ('.git/hop-sync-lock'):
        its 'recover' needs them. Returns the branches whose ref was deleted.
        """
        if not self._repo.hgit:
            return []
        if os.path.exists(sync_lock.path(self._repo.base_dir)):
            return []
        git = self._repo.hgit._HGit__git_repo.git
        try:
            refs = git.for_each_ref('--format=%(refname)', 'refs/hop/sync/before/')
        except GitCommandError:
            return []
        dropped = []
        for refname in refs.splitlines():
            refname = refname.strip()
            if not refname:
                continue
            try:
                git.update_ref('-d', refname)
                dropped.append(refname[len('refs/hop/sync/before/'):])
            except GitCommandError:
                pass
        return dropped

    def check_ready_to_change_origin(self):
        """
        What a command that changes the origin checks before taking the lock
        (#70), without reaching the origin.

        Raises:
            RepoError: a half_orm_dev before 2.2.0-a1 left a sync
                interrupted, or the working tree has uncommitted changes.
        """
        if not self._repo.hgit:
            return

        # compat(2.2.0a1, #94): a sync interrupted by an earlier version.
        lock_info = sync_lock.read(self._repo.base_dir)
        if lock_info is not None:
            raise RepoError(sync_lock.describe(
                lock_info, self._repo.config.hop_version if self._repo.needs_migration() else None))

        # Skipped during migration: _migration_running means the dirty check
        # was already done once at the start of run_migrations_if_needed(),
        # and all subsequent modifications are committed by the migration itself.
        if getattr(self._repo, '_migration_running', False):
            return
        git_repo = self._repo.hgit.git_repo
        if git_repo.is_dirty(untracked_files=False):
            status = git_repo.git.status('--short')
            raise RepoError(
                f"Working directory has uncommitted changes.\n"
                f"Please commit or stash your changes before running this command:\n"
                f"  git stash\n"
                f"  OR\n"
                f"  git add . && git commit -m \"your message\"\n"
                f"Dirty files:\n{status}"
            )

    def check_not_moved(self):
        """
        Refuse to go on with an origin the project has left (set-git-origin
        in another clone, #101): .hop/, just brought up to date with it,
        names the new one.

        Raises:
            RepoError: the project has moved.
        """
        moved_to = Config(self._repo.base_dir).git_origin
        remote = self._repo.hgit.remote_origin
        if not same_repository(moved_to, remote):
            raise RepoError(
                f"The project has moved to another origin, nothing was changed:\n"
                f"  it was:    {remote}\n"
                f"  it is now: {moved_to}\n"
                f"Bring this clone there, then run the command again:\n"
                f"  git remote set-url origin {moved_to} && git fetch --prune")

    def sync_with_origin(self):
        """
        Bring the local ho-* branches up to date with the origin (#70).

        Run under the ho-prod lock by every command that changes the origin,
        so that nobody pushes in between: fetch --prune, fast-forward every
        ho-* branch behind its origin counterpart (in place, without
        checkout) and create the local ones missing. Then the .hop/config
        received is read, and the installed half_orm_dev checked against it.

        Refuses only what needs the developer: a shared branch (ho-prod,
        ho-release/*) with commits that are not on the origin (only
        half_orm_dev commits on them), a shared or patch branch that has
        diverged, a branch that could not be updated, an origin that cannot
        be reached.

        Raises:
            RepoError: origin unreachable, or branches to reconcile first.
            OutdatedHalfORMDevError: the repository needs a newer half_orm_dev.
        """
        if not self._repo.hgit:
            return

        result = self._repo.hgit.sync_active_branches(
            dead_branches=self._dead_patch_branches_after_fetch)
        self._report_dead_patch_branches(result)

        problems = []
        for branch, error in result.get('errors', []):
            if branch == 'fetch':
                raise RepoError(
                    f"Cannot reach the origin, nothing was changed:\n  {error}\n"
                    f"A command that changes the origin first brings your branches "
                    f"up to date with it. Check the network and the remote "
                    f"(git remote -v), then run the command again."
                )
            problems.append(f"{branch} could not be brought up to date: {error}")

        # The patch branches rewritten on the origin by an un-staging (#97):
        # the local ones follow, before they are checked below.
        handled = set()
        if self._repo.state_is_shared:
            from half_orm_dev.unstaging import follow_rewrites
            handled, messages, rewrite_problems = follow_rewrites(self._repo)
            for message in messages:
                print(f"ℹ️  {message}", file=sys.stderr)
            problems.extend(rewrite_problems)

        for branch, status in result.get('skipped', []):
            if branch in handled:
                continue
            shared = branch == 'ho-prod' or branch.startswith('ho-release/')
            if status == 'diverged' and (shared or branch.startswith('ho-patch/')):
                problems.append(f"{branch} has diverged from origin/{branch}")
            elif status == 'ahead' and shared:
                problems.append(
                    f"{branch} is ahead of origin/{branch} (commits that are not on the origin)")

        if problems:
            raise RepoError(
                "Your branches must be reconciled with the origin first; nothing was changed:\n"
                + '\n'.join(f"  • {p}" for p in problems) + "\n"
                "Only half_orm dev commits on ho-prod and ho-release/*. To put such a "
                "branch back on the origin without losing anything:\n"
                "  git branch keep-<branch> <branch>      # keep its commits aside\n"
                "  git checkout <branch> && git reset --hard origin/<branch>\n"
                "then bring the commits you need into a patch (git cherry-pick).\n"
                "A ho-patch/* branch that has diverged: git checkout <branch> && git pull --rebase.\n"
                "See Troubleshooting in the documentation."
            )

        # The state: .hop/ brought to origin/ho-state (#92). What a command
        # left in it without publishing it is dropped.
        if self._repo.state_is_shared:
            try:
                self._repo.hop_state.refresh()
            except HopStateError as error:
                raise RepoError(f"Cannot bring .hop/ up to date with origin/ho-state: {error}")

            self.check_not_moved()

        # The rollback of a failed command restores the branches as they are
        # now, up to date, not as they were when the command started.
        self._repo.hgit.update_snapshot()

        # The .hop/config just received may require a newer half_orm_dev.
        # Raise only when installed < required (tool too old); when installed >
        # required, needs_migration() handles it via the CLI.
        config = self._repo._Repo__config = Config(self._repo.base_dir)
        installed_version = hop_version()
        required_version = config.hop_version
        if self._repo.compare_versions(installed_version, required_version) < 0:
            raise OutdatedHalfORMDevError(
                required_version, installed_version, self._repo.base_dir)

    def sync_and_validate_ho_prod(self):
        """
        check_ready_to_change_origin() then sync_with_origin(), for a caller
        that is not under the lock yet but needs the origin's state (the
        releases in preparation, to choose one for a new patch).
        """
        self.check_ready_to_change_origin()
        self.sync_with_origin()

    def commit_and_sync_to_active_branches(
            self, message: str, reason: Optional[str] = None,
            files: Optional[list] = None, moved_paths: Optional[list] = None) -> dict:
        """
        For the migrations: publish what one changed, in one atomic push (#94) of

        - the current branch, with files (and what is staged) committed;
        - ho-prod and the release branches (hop_sync_targets), each with a
          copy of files, and moved_paths renamed with its own content, in a
          commit built off the working tree. Commits a migration made on a
          local branch and did not push go with it;
        - ho-state, with what changed in .hop/.

        A branch that has diverged from the origin is left out, and reported
        in the errors.

        Args:
            message: commit message (current branch, ho-state).
            reason: why, in the commits of the other branches (by default
                the first line of message).
            files: the files to commit here and copy to the other branches.
            moved_paths: (old, new) directories, already renamed here.

        Returns:
            {'commit_hash', 'pushed_branch', 'state_commit', 'sync_result':
            {'synced_branches', 'skipped_branches', 'errors',
            'branch_commits': {branch: commit}}}

        Raises:
            RepoError: the origin refused: nothing was published, the
                current branch and .hop/ are as they were.
        """
        from half_orm_dev.git_transaction import GitTransactionError, LocalUpdateError
        git = self._repo.hgit._HGit__git_repo.git
        current = self._repo.hgit.branch
        before = git.rev_parse('HEAD')
        files = [f for f in files or [] if not f.startswith('.hop')]
        for path in files:
            self._repo.hgit.add(path)
        if git.diff('--cached', '--name-only').strip():
            self._repo.hgit.commit('-m', message)

        tx = self._repo.transaction()
        head = tx.local_sha(current)
        if head != tx.remote_sha(current):
            tx.update(current, head)
        copied = {}
        for path in files:
            copied.update(tx.entries(head, path))

        sync = {'synced_branches': [], 'errors': [], 'branch_commits': {}}
        targets, sync['skipped_branches'] = self.hop_sync_targets(current)
        reason = reason or message.split('\n', 1)[0].replace('[HOP]', '').strip()
        for branch in targets:
            local, remote = tx.local_sha(branch), tx.remote_sha(branch)
            if remote is None:
                sync['skipped_branches'].append(f"{branch} (not on the origin)")
                continue
            base = local if local and tx.is_ancestor(remote, local) else remote
            if local and base == remote and not tx.is_ancestor(local, remote):
                sync['errors'].append(
                    f"{branch}: not synced, it has diverged from origin/{branch}. "
                    f"Reconcile it (git checkout {branch} && git pull, or "
                    f"git reset --hard origin/{branch}), then run 'half_orm dev check'.")
                sync['skipped_branches'].append(f"{branch} (diverged)")
                continue
            changes = {}
            for old, new in moved_paths or []:
                moved, left = self._moved_entries(tx, base, old, new)
                changes.update(moved)
                sync['errors'].extend(f"{branch}: {error}" for error in left)
            changes.update(copied)
            commit = tx.commit(base, f"[HOP] Sync from {current} ({reason})", changes) \
                if changes else None
            if commit:
                sync['branch_commits'][branch] = commit
            if (commit or base) == remote:
                sync['skipped_branches'].append(branch)
                continue
            tx.update(branch, commit or base)
            sync['synced_branches'].append(branch)

        state_commit = None
        try:
            state_commit = self._repo.hop_state.add_to(tx, message)
            tx.publish()
        except LocalUpdateError as e:
            # Published: nothing to roll back.
            self._repo.hop_state.refresh()
            print(f"⚠️  Warning: {e}", file=sys.stderr)
        except GitTransactionError as e:
            git.reset('--hard', before)
            self._repo.hop_state.refresh()
            self._repo._Repo__config = Config(self._repo.base_dir)
            raise RepoError(str(e)) from e
        for error in sync['errors']:
            print(f"⚠️  Sync: {error}", file=sys.stderr)
        self._repo.hgit.update_snapshot()
        return {
            'commit_hash': head if head != before else None,
            'pushed_branch': current,
            'state_commit': state_commit,
            'sync_result': sync,
        }

    @staticmethod
    def _moved_entries(tx, commit: str, old: str, new: str) -> tuple:
        """What move_directory_contents(old, new) does, on commit and off the
        working tree: ({path: entry or None}, one message per entry left)."""
        there = {path[len(new) + 1:].split('/', 1)[0] for path in tx.entries(commit, f"{new}/")}
        changes, left = {}, []
        for path, entry in tx.entries(commit, f"{old}/").items():
            name = path[len(old) + 1:].split('/', 1)[0]
            if name in there:
                left.append(f"{old}/{name} not moved: {new}/{name} exists")
                continue
            changes[path] = None
            changes[new + path[len(old):]] = entry
        return changes, list(dict.fromkeys(left))
