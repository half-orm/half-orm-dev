"Provides the HGit class"

from __future__ import annotations

import os
import sys
import subprocess
import fnmatch
import git
from contextlib import contextmanager
from git.exc import GitCommandError
from typing import List, Optional
import time
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

from urllib.parse import urlparse, unquote

from half_orm import utils


class MirrorRepositoryError(Exception):
    """An operation that writes to origin was attempted from a mirror.

    Deliberately not a GitCommandError: callers that treat a failed push as
    best effort (lock clean-up, for instance) must not swallow this one.
    """


_SCP_LIKE = re.compile(r'^(?:[^@/]+@)?(?P<host>[^:/]+):(?P<path>(?!//).*)$')


def _repository_key(url: str):
    """What identifies a repository in a remote URL, for comparison.

    The same repository is written in several ways: git@host:a/b.git,
    ssh://git@host:22/a/b, https://host/a/b.git, or for a local one a
    path, ~/path, file:///path. Scheme, user, port, a trailing '/' and
    '.git' do not change which repository it is; host and path do.
    """
    url = (url or '').strip()
    parsed = urlparse(url)
    if parsed.scheme in ('http', 'https', 'ssh', 'git', 'git+ssh', 'ssh+git'):
        host, path = (parsed.hostname or '').lower(), unquote(parsed.path)
    elif parsed.scheme == 'file':
        host, path = '', os.path.realpath(unquote(parsed.path))
    elif _SCP_LIKE.match(url) and not os.path.isabs(url):
        match = _SCP_LIKE.match(url)
        host, path = match.group('host').lower(), match.group('path')
    else:
        host, path = '', os.path.realpath(os.path.expanduser(url))
    path = path.rstrip('/')
    if path.endswith('.git'):
        path = path[:-len('.git')]
    if host:
        path = path.lstrip('/')
    return host, path


def same_repository(url_a: str, url_b: str) -> bool:
    """Whether two remote URLs name the same repository."""
    if not url_a or not url_b:
        return False
    return _repository_key(url_a) == _repository_key(url_b)

class HGit:
    "Manages the git operations on the repo."
    def __init__(self, repo=None):
        self.__origin = None
        self.__repo = repo
        self.__base_dir = None
        self.__git_repo: git.Repo = None
        self.__snapshot: dict = {}
        self.__remote_origin = None
        if repo:
            self.__origin = repo.git_origin
            self.__base_dir = repo.base_dir
            self.__post_init()

    def __post_init(self):
        """
        Initialize HGit for existing repository.

        Requires a git remote 'origin'. When it is not the configured
        git_origin, the clone is a mirror (see is_mirror): it is not
        refused, but nothing is pushed from it.
        For new projects, remote is configured during init().

        Raises:
            SystemExit: If no remote origin is configured
        """
        self.__git_repo = git.Repo(self.__base_dir)

        # Verify remote origin is configured
        try:
            git_remote_origin = self.__git_repo.git.remote('get-url', 'origin')
        except Exception:
            # No remote origin configured - this is an error
            utils.error(
                "❌ Git remote origin not configured!\n\n"
                "half_orm_dev requires a Git remote for patch management.\n"
                "The remote origin is used for:\n"
                "  • Patch ID reservation (via tags)\n"
                "  • Branch synchronization (ho-patch branches)\n"
                "  • Collaborative development workflow\n\n"
                "To fix this, add a remote origin:\n"
                f"  cd {self.__base_dir}\n"
                "  git remote add origin <your-git-url>\n"
                "  git push -u origin ho-prod\n\n"
                "Or update .hop/config with the correct git_origin.",
                exit_code=1
            )

        if not self.__origin:
            utils.error(
                "❌ git_origin is not set in .hop/config.\n\n"
                "It names the project's reference repository, where patch\n"
                "numbers are reserved and branches locked. Set it to the URL\n"
                f"of that repository (this clone's origin is {git_remote_origin}).",
                exit_code=1
            )

        # A remote other than the configured origin makes this clone a
        # mirror: it can apply a patch and be committed to, but never
        # write to origin (see is_mirror).
        self.__remote_origin = git_remote_origin

        self.__current_branch = self.branch
        self.__snapshot = self.capture_branches_snapshot()

    @property
    def is_mirror(self) -> bool:
        """Whether this clone's origin is not the project's reference repository.

        The reference repository (git_origin in .hop/config) is where patch
        numbers are reserved and branches locked. A clone whose origin is
        something else -- typically another clone it pulls from -- is a
        mirror: what it pushed would land outside the reference, where
        reservations and locks mean nothing.
        """
        return (self.__remote_origin is not None
                and not same_repository(self.__origin, self.__remote_origin))

    @property
    def origin_url(self) -> Optional[str]:
        """The reference repository's URL (git_origin in .hop/config)."""
        return self.__origin

    @property
    def remote_origin(self) -> Optional[str]:
        """The URL of this clone's git remote 'origin'."""
        return self.__remote_origin

    def _ensure_reference(self) -> None:
        """Refuse any write to origin from a mirror.

        Raises:
            MirrorRepositoryError: if this clone is a mirror.
        """
        if self.is_mirror:
            raise MirrorRepositoryError(
                "This clone is a mirror: its origin is not the project's "
                "reference repository, so nothing is pushed from it.\n"
                f"  Reference (.hop/config): {self.__origin}\n"
                f"  origin of this clone:    {self.__remote_origin}\n"
                "Run this command in a clone of the reference repository.")

    def __str__(self):
        res = ['[Git]']
        res.append(f'- origin: {self.__origin or utils.Color.red("No origin")}')
        if self.is_mirror:
            res.append(f'- mirror of: {self.__remote_origin} '
                       f'({utils.Color.bold("patch apply only")})')
        res.append(f'- current branch: {self.__current_branch}')
        clean = self.repos_is_clean()
        clean = utils.Color.green(clean) \
            if clean else utils.Color.red(clean)
        res.append(f'- repo is clean: {clean}')
        res.append(f'- last commit: {self.last_commit()}')
        return '\n'.join(res)

    def init(self, base_dir, git_origin):
        "Initializes the git repo."
        cur_dir = os.path.abspath(os.path.curdir)
        self.__base_dir = base_dir
        try:
            git.Repo.init(base_dir)
            self.__git_repo = git.Repo(base_dir)
            os.chdir(base_dir)

            # Create ho-prod branch FIRST (before any commits)
            self.__git_repo.git.checkout('-b', 'ho-prod')

            # Then add files and commit on ho-prod
            self.__git_repo.git.add('.')
            self.__git_repo.git.remote('add', 'origin', git_origin)
            self.__git_repo.git.commit(m=f'[HOP] Initial commit (release: 0.0.0)')
            self.__git_repo.git.push('--set-upstream', 'origin', 'ho-prod')
            os.chdir(cur_dir)
        except GitCommandError as err:
            utils.error(
                f'Something went wrong initializing git repo in {base_dir}\n{err}\n', exit_code=1)
        return self

    @property
    def git_repo(self):
        return self.__git_repo

    @property
    def branch(self):
        "Returns the active branch"
        return str(self.__git_repo.active_branch)

    def current_branch(self):
        "Returns the active branch"
        return str(self.__git_repo.active_branch)

    @property
    def current_release(self):
        "Returns the current branch name without 'hop_'"
        return self.branch.replace('hop_', '')

    @property
    def is_hop_patch_branch(self):
        "Returns True if we are on a hop patch branch hop_X.Y.Z."
        try:
            major, minor, patch = self.current_release.split('.')
            return bool(1 + int(major) + int(minor) + int(patch))
        except ValueError:
            return False

    def repos_is_clean(self):
        "Returns True if the git repository is clean, False otherwise."
        return not self.__git_repo.is_dirty(untracked_files=True)

    def get_modified_files(self):
        """
        Returns list of modified files in working directory.

        Returns both staged and unstaged modifications, plus untracked files.

        Returns:
            List of file paths (str) that have been modified

        Examples:
            files = hgit.get_modified_files()
            # ['model/schema.sql', 'mydb/public/user.py']
        """
        modified = []

        # Get modified files (staged and unstaged)
        for item in self.__git_repo.index.diff(None):
            modified.append(item.a_path)

        # Get staged files
        for item in self.__git_repo.index.diff('HEAD'):
            if item.a_path not in modified:
                modified.append(item.a_path)

        # Get untracked files
        modified.extend(self.__git_repo.untracked_files)

        return modified

    def file_is_committed(self, relative_path) -> bool:
        """Return True if *relative_path* is tracked and has no pending change.

        In other words: whatever the file holds right now can be read back
        from the repository, so deleting it loses nothing. Anything else -
        untracked, modified, staged - answers False.

        Args:
            relative_path: Path relative to the repository root

        Examples:
            hgit.file_is_committed('mydb/public/author.py')
        """
        path = str(relative_path)
        if not self.__git_repo.git.ls_files('--', path).strip():
            return False  # untracked
        return not self.__git_repo.git.status('--porcelain', '--', path).strip()

    def last_commit(self):
        """Returns the last commit
        """
        commit = str(list(self.__git_repo.iter_commits(self.branch, max_count=1))[0])[0:8]
        assert self.__git_repo.head.commit.hexsha[0:8] == commit
        return commit

    def branch_exists(self, branch):
        "Returns True if branch is in branches"
        return branch in self.__git_repo.heads

    def set_branch(self, release_s):
        """
        LEGACY METHOD - No longer supported

        Branch management for releases removed in v0.16.0.
        Use new patch-centric workflow with PatchManager.
        """
        raise NotImplementedError(
            "Legacy branch-per-release system removed in v0.16.0. "
            "Use new patch-centric workflow via repo.patch_manager"
        )

    def cherry_pick_changelog(self, release_s):
        "Sync CHANGELOG on all hop_x.y.z branches in devel different from release_s"
        raise Exception("Deprecated legacy cherry_pick_changelog")
        branch = self.__git_repo.active_branch
        self.__git_repo.git.checkout('hop_main')
        commit_sha = self.__git_repo.head.commit.hexsha[0:8]
        for release in self.__repo.changelog.releases_in_dev:
            if release != release_s:
                self.__git_repo.git.checkout(f'hop_{release}')
                self.__git_repo.git.cherry_pick(commit_sha)
                # self.__git_repo.git.commit('--amend', '-m', f'[hop][{release_s}] CHANGELOG')
        self.__git_repo.git.checkout(branch)

    def rebase_devel_branches(self, release_s):
        "Rebase all hop_x.y.z branches in devel different from release_s on hop_main:HEAD"
        raise Exception("Deprecated legacy rebase_devel_branches")
        for release in self.__repo.changelog.releases_in_dev:
            if release != release_s:
                self.__git_repo.git.checkout(f'hop_{release}')
                self.__git_repo.git.rebase('hop_main')

    def check_rebase_hop_main(self, current_branch):
        raise Exception("Deprecated legacy check_rebase_hop_main")
        git = self.__git_repo.git
        try:
            git.branch("-D", "hop_temp")
        except GitCommandError:
            pass
        for release in self.__repo.changelog.releases_in_dev:
            git.checkout(f'hop_{release}')
            git.checkout("HEAD", b="hop_temp")
            try:
                git.rebase('hop_main')
            except GitCommandError as exc:
                git.rebase('--abort')
                git.checkout(current_branch)
                utils.error(f"Can't rebase {release} on hop_main.\n{exc}\n", exit_code=1)
            git.checkout(current_branch)
            git.branch("-D", "hop_temp")

    def rebase_to_hop_main(self, push=False):
        """
        LEGACY METHOD - No longer supported

        Release rebasing removed in v0.16.0.
        """
        raise NotImplementedError(
            "Legacy release rebasing removed in v0.16.0. "
            "Use new patch-centric workflow"
        )

    def _state_is_shared(self) -> bool:
        "Whether .hop/ is the worktree of ho-state (2.1, #92)."
        try:
            return os.path.isfile(os.path.join(self.__git_repo.working_dir, '.hop', '.git'))
        except TypeError:  # no working directory (a bare or mocked repository)
            return False

    def _outside_state(self, args):
        """args without the paths inside .hop/ when .hop/ is ho-state: the
        code branches ignore it, its changes are published on ho-state."""
        if not self._state_is_shared():
            return list(args)
        state_dir = os.path.join(self.__git_repo.working_dir, '.hop')
        kept = []
        for arg in args:
            path = str(arg)
            full = os.path.abspath(path if os.path.isabs(path)
                                   else os.path.join(self.__git_repo.working_dir, path))
            if full == state_dir or full.startswith(state_dir + os.sep):
                continue
            kept.append(arg)
        return kept

    def add(self, *args, **kwargs):
        "Proxy to git.add method (the paths inside .hop/ are left to ho-state)"
        kept = self._outside_state(args)
        if args and not kept:
            return ''
        return self.__git_repo.git.add(*kept, **kwargs)

    def rm(self, *args, **kwargs):
        "Proxy to git.rm method"
        return self.__git_repo.git.rm(*args, **kwargs)

    def commit(self, *args, **kwargs):
        """Proxy to git.commit method. When .hop/ is ho-state and nothing
        is staged, the change was in .hop/ only: it is published on
        ho-state, and there is nothing to commit here (returns '')."""
        if (self._state_is_shared() and '--allow-empty' not in args
                and not os.path.exists(os.path.join(self.__git_repo.git_dir, 'MERGE_HEAD'))
                and not self.__git_repo.git.diff('--cached', '--name-only').strip()):
            return ''
        return self.__git_repo.git.commit(*args, **kwargs)

    def rebase(self, *args, **kwargs):
        "Proxy to git.commit method"
        return self.__git_repo.git.rebase(*args, **kwargs)

    def checkout(self, *args, **kwargs):
        "Proxy to git.commit method"
        return self.__git_repo.git.checkout(*args, **kwargs)

    @contextmanager
    def on_branch(self, branch: str, silent: bool = False):
        """Temporarily switch to branch, yield, then return to original branch."""
        original = self.branch
        switched = branch != original
        if switched:
            if not silent:
                print(f"  Switching to {branch}...")
            self.__git_repo.git.checkout(branch)
            if not silent:
                print(f"  ✓ Now on {branch}")
        try:
            yield
        finally:
            if switched:
                try:
                    if not silent:
                        print(f"  Returning to {original}...")
                    self.__git_repo.git.checkout(original)
                    if not silent:
                        print(f"  ✓ Back on {original}")
                except Exception as e:
                    if not silent:
                        print(f"  ⚠  Could not return to {original}: {e}", file=sys.stderr)
                        print(f"  You are now on {branch}", file=sys.stderr)

    @property
    def snapshot(self) -> dict:
        """Return the last stored branches snapshot."""
        return self.__snapshot

    def update_snapshot(self) -> None:
        """Refresh the stored snapshot to reflect current branch HEADs."""
        self.__snapshot = self.capture_branches_snapshot()

    def capture_branches_snapshot(self) -> dict:
        """Return {branch_name: HEAD_SHA} for all active local branches.

        This snapshot is what rollback_to_snapshot() restores to after a
        failed migration or release promotion - a failure here silently
        leaves that safety net empty, so it's surfaced as a warning (not
        raised: this runs on every HGit() construction, not just before
        risky operations, so hard-failing here would be too broad).
        """
        snapshot = {}
        try:
            branches_status = self.get_active_branches_status()
        except Exception as e:
            print(
                f"  ⚠  Could not capture branches snapshot: {e}\n"
                f"  Rollback safety net will be empty until the next successful snapshot.",
                file=sys.stderr
            )
            return snapshot

        candidates = []
        prod = branches_status.get('prod_branch')
        if prod:
            candidates.append(prod['name'])
        for b in branches_status.get('release_branches', []):
            if b.get('exists_on_remote', True):
                candidates.append(b['name'])
        for b in branches_status.get('patch_branches', []):
            if b.get('exists_on_remote', True):
                candidates.append(b['name'])

        for name in candidates:
            try:
                snapshot[name] = self.__git_repo.heads[name].commit.hexsha
            except Exception:
                pass
        return snapshot

    def rollback_to_snapshot(self, snapshot: dict = None) -> dict:
        """Reset each branch to its captured SHA.

        Uses the stored snapshot when none is provided.
        Returns {'reset': [branch, ...], 'errors': [(branch, msg), ...]}.
        """
        target = snapshot if snapshot is not None else self.__snapshot
        result = {'reset': [], 'errors': []}
        original = self.branch

        if not target:
            result['errors'].append((
                '__snapshot__',
                'No branches in snapshot - nothing to roll back '
                '(snapshot capture likely failed earlier; see stderr warning)'
            ))

        # A merge stopped on conflicts (e.g. promote's --no-commit merge into
        # ho-prod) makes git refuse every checkout below: abort it first.
        try:
            self.__git_repo.git.rev_parse('-q', '--verify', 'MERGE_HEAD')
            merging = True
        except GitCommandError:
            merging = False
        if merging:
            try:
                self.__git_repo.git.merge('--abort')
            except Exception as e:
                result['errors'].append(('__merge_abort__', str(e)))

        for branch, sha in target.items():
            try:
                self.__git_repo.heads[branch].checkout()
                self.__git_repo.git.reset('--hard', sha)
                result['reset'].append(branch)
            except Exception as e:
                result['errors'].append((branch, str(e)))

        try:
            self.__git_repo.heads[original].checkout()
        except Exception as e:
            result['errors'].append(('__restore_original__', str(e)))

        return result

    def checkout_paths_from_branch(self, branch: str, paths: list) -> None:
        """
        Checkout specific paths from another branch into working directory.

        This allows selective extraction of files/directories from a branch
        without merging the entire branch. Used to sync metadata files
        (like releases/*.txt) between branches.

        Args:
            branch: Source branch name (e.g., "ho-release/0.1.0")
            paths: List of paths to checkout (e.g., ["releases/", "docs/"])

        Examples:
            # Copy only releases/ directory from release branch to current branch
            hgit.checkout("ho-prod")
            hgit.checkout_paths_from_branch("ho-release/0.1.0", ["releases/"])
            # Now releases/ contains files from ho-release/0.1.0
            hgit.commit("-m", "sync releases/ from ho-release/0.1.0")

        Notes:
            - Changes are staged automatically
            - Current branch must be checked out first
            - Paths are relative to repository root
        """
        self.__git_repo.git.checkout(branch, '--', *paths)

    def pull(self, *args, **kwargs):
        "Proxy to git.pull method"
        return self.__git_repo.git.pull(*args, **kwargs)

    def push(self, *args, **kwargs):
        "Proxy to git.push method"
        self._ensure_reference()
        return self.__git_repo.git.push(*args, **kwargs)

    def merge(self, *args, **kwargs):
        "Proxy to git.merge method"
        return self.__git_repo.git.merge(*args, **kwargs)

    def mv(self, *args, **kwargs):
        "Proxy to git.mv method"
        return self.__git_repo.git.mv(*args, **kwargs)

    def checkout_to_hop_main(self):
        "Checkout to hop_main branch"
        self.__git_repo.git.checkout('hop_main')

    def has_remote(self) -> bool:
        """
        Check if git remote 'origin' is configured.

        Returns:
            bool: True if origin remote exists, False otherwise

        Examples:
            if hgit.has_remote():
                print("Remote configured")
            else:
                print("No remote - local repo only")
        """
        remotes = self.__git_repo.remotes
        return any(remote.name == 'origin' for remote in remotes)

    def _push(self, *args, remote: str = 'origin', **kwargs):
        """Push through GitPython, raising when git refuses a ref.

        `Remote.push()` does not raise when the remote rejects a ref
        (non-fast-forward, tag that already exists, ...): it returns the
        refusal in its PushInfo list. Every push of hop goes through here,
        so that a refused push is an error, never a silent success.

        Raises:
            GitCommandError: if any ref was refused or failed.
        """
        self._ensure_reference()
        infos = self.__git_repo.remote(remote).push(*args, **kwargs)
        failed_flags = (
            git.PushInfo.ERROR | git.PushInfo.REJECTED
            | git.PushInfo.REMOTE_REJECTED | git.PushInfo.REMOTE_FAILURE
        )
        failed = [info for info in infos if info.flags & failed_flags]
        if failed:
            refs = ', '.join(
                f"{info.remote_ref_string or info.local_ref}: {info.summary.strip()}"
                for info in failed
            )
            raise GitCommandError(
                ['git', 'push', remote, *map(str, args)], 1,
                stderr=f"push refused by {remote}: {refs}"
            )
        return infos

    def push_branch(self, branch_name: str, set_upstream: bool = True) -> None:
        """
        Push branch to remote origin.

        Pushes specified branch to origin remote, optionally setting
        upstream tracking. Used for global patch ID reservation.

        Args:
            branch_name: Branch name to push (e.g., "ho-patch/456-user-auth")
            set_upstream: If True, set upstream tracking with -u flag

        Raises:
            GitCommandError: If push fails (no remote, auth issues, etc.)

        Examples:
            # Push with upstream tracking
            hgit.push_branch("ho-patch/456-user-auth")

            # Push without upstream tracking
            hgit.push_branch("ho-patch/456-user-auth", set_upstream=False)
        """
        self._push(branch_name, set_upstream=set_upstream)

    def read_file_at_ref(self, ref: str, relative_path: str) -> str:
        """
        Read a file's content from a git ref (tag or commit) without checking it out.

        Args:
            ref: Git ref (e.g., "v1.3.6", "ho-prod", commit SHA)
            relative_path: File path relative to repo root (e.g., ".hop/releases/1.3.6.txt")

        Returns:
            File content as string, or '' if not found.
        """
        try:
            return self.__git_repo.git.show(f'{ref}:{relative_path}')
        except Exception:
            return ''

    def fetch_tags(self) -> None:
        """
        Fetch all tags from remote.

        Updates local knowledge of remote tags for patch number reservation.

        Examples:
            hgit.fetch_tags()
            # Local git now knows about all remote tags
        """
        origin = self.__git_repo.remote('origin')
        marker = Path(self.__git_repo.working_dir) / '.hop' / '.fetching'
        try:
            marker.touch()
            origin.fetch(tags=True)
        finally:
            marker.unlink(missing_ok=True)

    def tag_exists(self, tag_name: str) -> bool:
        """
        Check if tag exists locally.

        Args:
            tag_name: Tag name to check (e.g., "ho-patch/456")

        Returns:
            bool: True if tag exists locally, False otherwise

        Examples:
            if hgit.tag_exists("ho-patch/456"):
                print("Patch number 456 reserved")
        """
        return tag_name in [tag.name for tag in self.__git_repo.tags]

    def create_tag(self, tag_name: str, message: str) -> None:
        """
        Create annotated tag for patch number reservation.

        Args:
            tag_name: Tag name (e.g., "ho-patch/456")
            message: Tag message/description

        Examples:
            hgit.create_tag("ho-patch/456", "Patch 456: User authentication")
        """
        self.__git_repo.create_tag(tag_name, message=message)

    def push_tag(self, tag_name: str) -> None:
        """
        Push tag to remote for global reservation.

        Args:
            tag_name: Tag name to push (e.g., "ho-patch/456")

        Examples:
            hgit.push_tag("ho-patch/456")
        """
        self._push(tag_name)

    def delete_remote_tag(self, tag_name: str) -> None:
        """
        Delete tag from remote.

        Args:
            tag_name: Tag name to delete (e.g., "ho-migration/1.0.0")

        Examples:
            hgit.delete_remote_tag("ho-migration/1.0.0")
        """
        self._push(refspec=f':refs/tags/{tag_name}')

    def fetch_from_origin(self) -> None:
        """
        Fetch all references from origin remote with pruning.

        Updates local knowledge of all remote references including:
        - All remote branches
        - All remote tags
        - Other remote refs
        - Removes stale remote-tracking references (--prune)

        This is more comprehensive than fetch_tags() which only fetches tags.
        Used before patch creation to ensure up-to-date view of remote state.

        Examples:
            hgit.fetch_from_origin()
            # Local git now has complete up-to-date view of origin
            # Stale remote refs (deleted branches on remote) are removed
        """
        origin = self.__git_repo.remote('origin')
        marker = Path(self.__git_repo.working_dir) / '.hop' / '.fetching'
        try:
            marker.touch()
            origin.fetch(prune=True)
        finally:
            marker.unlink(missing_ok=True)

    def setup_production_branches(self) -> None:
        """
        Create local tracking branches for all remote ho-prod-* branches.

        This ensures production servers have local access to all versioned
        production branches (ho-prod, ho-prod-X.Y.Z) for rollback support.

        Workflow:
            1. List all remote branches matching origin/ho-prod*
            2. For each remote branch, create local tracking branch if missing
            3. Skip if local branch already exists

        Used in:
            - Production clone: after initial checkout
            - Production upgrade: after fetch to get new releases

        Examples:
            # After clone or fetch
            hgit.setup_production_branches()
            # → Creates ho-prod-0.1.0, ho-prod-0.1.1, etc. from origin
        """
        # Get all remote branches matching ho-prod*
        remote_branches = []
        for ref in self.__git_repo.remote('origin').refs:
            branch_name = ref.name.replace('origin/', '')
            if branch_name.startswith('ho-prod'):
                remote_branches.append(branch_name)

        # Create local tracking branches for each remote ho-prod* branch
        for branch_name in remote_branches:
            try:
                # Check if local branch already exists
                if branch_name in [b.name for b in self.__git_repo.branches]:
                    continue

                # Create local tracking branch
                remote_ref = self.__git_repo.remote('origin').refs[branch_name]
                self.__git_repo.create_head(branch_name, remote_ref)

            except Exception as e:
                # A missing local tracking branch here means `hop rollback`
                # to that version will fail later, at a less convenient
                # time - surface it now instead of skipping silently.
                print(
                    f"  ⚠  Could not create local tracking branch for {branch_name}: {e}",
                    file=sys.stderr
                )

    def delete_local_branch(self, branch_name: str) -> None:
        """
        Delete local branch.

        Args:
            branch_name: Branch name to delete (e.g., "ho-patch/456-user-auth")

        Examples:
            hgit.delete_local_branch("ho-patch/456-user-auth")
            # Branch deleted locally
        """
        self.__git_repo.git.branch('-D', branch_name)


    def delete_local_tag(self, tag_name: str) -> None:
        """
        Delete local tag.

        Args:
            tag_name: Tag name to delete (e.g., "ho-patch/456")

        Examples:
            hgit.delete_local_tag("ho-patch/456")
            # Tag deleted locally
        """
        self.__git_repo.git.tag('-d', tag_name)

    def delete_branch(self, branch_name: str, force: bool = False) -> None:
        """
        Delete local branch with optional force flag.

        Args:
            branch_name: Branch name to delete (e.g., "ho-release/1.3.5/456-user-auth")
            force: If True, use -D (force delete), otherwise use -d

        Examples:
            hgit.delete_branch("ho-release/1.3.5/456-user-auth", force=True)
            # Branch deleted locally with force
        """
        flag = '-D' if force else '-d'
        self.__git_repo.git.branch(flag, branch_name)

    def delete_remote_branch(self, branch_name: str, remote: str = 'origin') -> None:
        """
        Delete branch from remote repository.

        Args:
            branch_name: Branch name to delete (e.g., "ho-release/1.3.5/456-user-auth")
            remote: Remote name (default: 'origin')

        Examples:
            hgit.delete_remote_branch("ho-release/1.3.5/456-user-auth")
            # Branch deleted from origin
        """
        self._push(refspec=f":{branch_name}", remote=remote)

    def create_branch(self, branch_name: str, from_branch: str = None) -> None:
        """
        Create a new branch from specified branch or current HEAD.

        Args:
            branch_name: Name of the new branch to create
            from_branch: Branch to create from (default: current HEAD)

        Examples:
            hgit.create_branch("ho-release/0.1.0", from_branch="ho-prod")
            # Creates ho-release/0.1.0 from ho-prod
        """
        if from_branch:
            self.__git_repo.git.branch(branch_name, from_branch)
        else:
            self.__git_repo.git.branch(branch_name)

    def create_branch_from_tag(self, branch_name: str, tag_name: str) -> None:
        """
        Create a new branch from a specific tag.

        Args:
            branch_name: Name of the new branch to create
            tag_name: Tag to create branch from

        Examples:
            hgit.create_branch_from_tag("ho-release/1.3.5", "v1.3.5")
            # Creates ho-release/1.3.5 from tag v1.3.5
        """
        self.__git_repo.git.branch(branch_name, tag_name)

    def rename_branch(self, old_name: str, new_name: str) -> None:
        """
        Rename a branch (move).

        Args:
            old_name: Current branch name
            new_name: New branch name

        Examples:
            hgit.rename_branch("ho-patch/001-first", "ho-release/0.1.0/001-first")
            # Renames the branch
        """
        self.__git_repo.git.branch('-m', old_name, new_name)

    def rename_branch_with_remote(self, old_name: str, new_name: str, remote: str = 'origin') -> None:
        """
        Rename a branch locally and on the remote.

        The branch may exist locally, on the remote, or both, and may be the
        current branch. Its content is taken from the local branch when there
        is one: the caller makes sure it is up to date with the remote.

        Sequence (remote first, so that a refused push changes nothing):
          1. git push origin <old>:refs/heads/<new>   (publish new name)
          2. git push origin :refs/heads/<old>        (delete old name)
          3. git branch -m <old> <new>                (or create it locally
             from the remote when there was no local branch)

        Args:
            old_name: Current branch name (e.g., "ho-patch/001-first")
            new_name: New branch name (e.g., "ho-staged/001-first")
            remote: Remote name (default: 'origin')

        Raises:
            GitCommandError: if the old branch does not exist, the new one
                already does, or the remote refuses a push.

        Examples:
            hgit.rename_branch_with_remote("ho-patch/001-first", "ho-staged/001-first")
            # ho-patch/001-first → ho-staged/001-first locally and on origin
        """
        repo = self.__git_repo
        remote_heads = {ref.remote_head for ref in repo.remote(remote).refs}
        has_local = old_name in repo.heads
        has_remote = old_name in remote_heads

        if not has_local and not has_remote:
            raise GitCommandError(
                ['git', 'branch', '-m', old_name, new_name], 1,
                stderr=f"branch '{old_name}' exists neither locally nor on {remote}"
            )
        if new_name in repo.heads or new_name in remote_heads:
            raise GitCommandError(
                ['git', 'branch', '-m', old_name, new_name], 1,
                stderr=f"branch '{new_name}' already exists"
            )

        source = f"refs/heads/{old_name}" if has_local else f"refs/remotes/{remote}/{old_name}"
        sha = repo.git.rev_parse(source)

        if has_remote:
            self._push(f"{sha}:refs/heads/{new_name}", remote=remote)
            self._push(refspec=f":refs/heads/{old_name}", remote=remote)
            # The pushed sha is now remote/<new>: record it without a fetch.
            repo.git.update_ref(f"refs/remotes/{remote}/{new_name}", sha)

        if has_local:
            repo.git.branch('-m', old_name, new_name)
        else:
            repo.git.branch(new_name, sha)
        if has_remote:
            repo.git.branch(f"--set-upstream-to={remote}/{new_name}", new_name)

    def merge(self, branch_name: str, no_ff: bool = False, ff_only: bool = False,
              no_commit: bool = False, message: str = None) -> None:
        """
        Merge a branch into current branch.

        Args:
            branch_name: Branch to merge into current
            no_ff: Force merge commit even if fast-forward (--no-ff)
            ff_only: Only fast-forward merge (--ff-only)
            no_commit: Stage the merge but do not commit (--no-commit --no-ff)
            message: Custom merge commit message (-m)

        Examples:
            hgit.merge("ho-release/0.1.0/001-first", no_ff=True,
                      message="[HOP] Merge patch 001-first")
            # Merges with merge commit

            hgit.merge("ho-release/0.1.0", ff_only=True)
            # Fast-forward only merge

            hgit.merge("ho-release/0.1.0", no_commit=True)
            # Stage merge without committing (allows adding changes before commit)
        """
        args = []
        if no_ff:
            args.append('--no-ff')
        if ff_only:
            args.append('--ff-only')
        if no_commit:
            args.extend(['--no-commit', '--no-ff'])
        if message:
            args.extend(['-m', message])
        args.append(branch_name)

        self.__git_repo.git.merge(*args)

    def merge_abort(self) -> None:
        """Abort an in-progress merge."""
        self.__git_repo.git.merge('--abort')

    def branch_exists(self, branch_name: str) -> bool:
        """
        Check if a local branch exists.

        Args:
            branch_name: Branch name to check

        Returns:
            True if branch exists locally, False otherwise

        Examples:
            if hgit.branch_exists("ho-patch/001-first"):
                print("Branch exists")
        """
        branches = [b.name for b in self.__git_repo.branches]
        return branch_name in branches

    def get_local_commit_hash(self, branch_name: str) -> str:
        """
        Get the commit hash of a local branch.

        Retrieves the SHA-1 hash of the HEAD commit for the specified
        local branch. Used to compare local state with remote state.

        Args:
            branch_name: Local branch name (e.g., "ho-prod", "ho-patch/456")

        Returns:
            str: Full SHA-1 commit hash (40 characters)

        Examples:
            # Get commit hash of ho-prod
            hash_prod = hgit.get_local_commit_hash("ho-prod")
            print(f"Local ho-prod at: {hash_prod[:8]}")

            # Get commit hash of patch branch
            hash_patch = hgit.get_local_commit_hash("ho-patch/456")
        """
        # Access branch from heads
        if branch_name not in self.__git_repo.heads:
            raise GitCommandError(
                f"git rev-parse {branch_name}",
                1,
                stderr=f"Branch '{branch_name}' not found locally"
            )

        branch = self.__git_repo.heads[branch_name]
        return branch.commit.hexsha

    def get_remote_commit_hash(self, branch_name: str, remote: str = 'origin') -> str:
        """
        Get the commit hash of a remote branch.

        Retrieves the SHA-1 hash of the HEAD commit for the specified
        branch on the remote repository. Requires prior fetch to have
        up-to-date information.

        Args:
            branch_name: Branch name (e.g., "ho-prod", "ho-patch/456")
            remote: Remote name (default: "origin")

        Returns:
            str: Full SHA-1 commit hash (40 characters)

        Examples:
            # Get remote commit hash (after fetch)
            hgit.fetch_from_origin()
            hash_remote = hgit.get_remote_commit_hash("ho-prod")
            print(f"Remote ho-prod at: {hash_remote[:8]}")

            # Compare with local
            hash_local = hgit.get_local_commit_hash("ho-prod")
            if hash_local == hash_remote:
                print("Branch is synced")
        """
        # Get remote
        remote_obj = self.__git_repo.remote(remote)

        # Check if branch exists in remote refs
        if branch_name not in remote_obj.refs:
            raise GitCommandError(
                f"git ls-remote {remote} {branch_name}",
                1,
                stderr=f"Branch '{branch_name}' not found on remote '{remote}'"
            )

        # Get commit hash from remote ref
        remote_ref = remote_obj.refs[branch_name]
        return remote_ref.commit.hexsha

    def is_branch_synced(self, branch_name: str, remote: str = 'origin') -> tuple[bool, str]:
        """
        Check if local branch is synchronized with remote branch.

        Compares local and remote commit hashes to determine sync status.
        Returns both a boolean indicating if synced and a status message.

        Requires fetch_from_origin() to be called first for accurate results.

        Sync states:
        - "synced": Local and remote at same commit
        - "ahead": Local has commits not on remote (need push)
        - "behind": Remote has commits not in local (need pull)
        - "diverged": Both have different commits (need merge/rebase)

        Args:
            branch_name: Branch name to check (e.g., "ho-prod")
            remote: Remote name (default: "origin")

        Returns:
            tuple[bool, str]: (is_synced, status_message)
                - is_synced: True only if "synced", False otherwise
                - status_message: One of "synced", "ahead", "behind", "diverged"

        Raises:
            GitCommandError: If branch doesn't exist locally or on remote

        Examples:
            # Basic sync check
            hgit.fetch_from_origin()
            is_synced, status = hgit.is_branch_synced("ho-prod")

            if is_synced:
                print("✅ ho-prod is synced with origin")
            else:
                print(f"⚠️  ho-prod is {status}")
                if status == "behind":
                    print("Run: git pull")
                elif status == "ahead":
                    print("Run: git push")
                elif status == "diverged":
                    print("Run: git pull --rebase or git merge")

            # Use in validation
            def validate_branch_synced(branch):
                is_synced, status = hgit.is_branch_synced(branch)
                if not is_synced:
                    raise ValidationError(
                        f"Branch {branch} is {status}. "
                        f"Sync required before creating patch."
                    )
        """
        # Get local and remote commit hashes
        local_hash = self.get_local_commit_hash(branch_name)
        remote_hash = self.get_remote_commit_hash(branch_name, remote)

        # If hashes are identical, branches are synced
        if local_hash == remote_hash:
            return (True, "synced")

        # Branches differ - determine if ahead, behind, or diverged
        # Get merge base (common ancestor)
        local_commit = self.__git_repo.heads[branch_name].commit
        remote_ref = self.__git_repo.remote(remote).refs[branch_name]
        remote_commit = remote_ref.commit

        merge_base_commits = self.__git_repo.merge_base(local_commit, remote_commit)

        if not merge_base_commits:
            # No common ancestor - diverged
            return (False, "diverged")

        merge_base_hash = merge_base_commits[0].hexsha

        # Compare merge base with local and remote
        if merge_base_hash == remote_hash:
            # Merge base = remote → local is ahead
            return (False, "ahead")
        elif merge_base_hash == local_hash:
            # Merge base = local → local is behind
            return (False, "behind")
        else:
            # Merge base different from both → diverged
            return (False, "diverged")

    def acquire_branch_lock(self, branch_name: str, timeout_minutes: int = 30) -> str:
        """
        Acquire exclusive lock on branch using Git tag.

        Creates lock tag with format: lock-{branch}-{utc_timestamp_ms}
        Only one process can hold lock on a branch at a time.

        Automatically cleans up stale locks (older than timeout).

        Args:
            branch_name: Branch to lock (e.g., "ho-prod", "ho-patch/456")
            timeout_minutes: Consider lock stale after this many minutes (default: 30)

        Returns:
            Lock tag name (e.g., "lock-ho-prod-1704123456789")

        Raises:
            GitCommandError: If lock acquisition fails

        Examples:
            # Lock ho-prod for release operations
            lock_tag = hgit.acquire_branch_lock("ho-prod")
            try:
                # ... do work on ho-prod ...
            finally:
                hgit.release_branch_lock(lock_tag)

            # Lock with custom timeout
            lock_tag = hgit.acquire_branch_lock("ho-prod", timeout_minutes=60)
        """

        # Sanitize branch name for tag (replace / with -)
        safe_branch_name = branch_name.replace('/', '-')

        # Fetch latest tags
        self.fetch_tags()

        # Check for existing locks on this branch
        lock_pattern = f"lock-{safe_branch_name}-*"
        existing_locks = self.list_tags(pattern=lock_pattern)

        if existing_locks:
            lock_name = existing_locks[0]

            # Check if the lock tag still exists on remote.
            # A local-only tag is an orphan left by a failed release_branch_lock
            # and must be cleaned up immediately regardless of age.
            remote_ref = self.__git_repo.git.ls_remote(
                '--tags', 'origin', f'refs/tags/{lock_name}'
            ).strip()

            if not remote_ref:
                # Orphaned local tag — remote was already deleted
                print(f"⚠️  Cleaning up orphaned local lock tag: {lock_name}")
                try:
                    self.delete_local_tag(lock_name)
                except GitCommandError as e:
                    print(f"Warning: Failed to delete orphaned local lock: {e}")
                # Continue to create new lock
            else:
                # Extract timestamp from first lock
                match = re.search(r'-(\d+)$', lock_name)
                if match:
                    lock_timestamp_ms = int(match.group(1))
                    lock_time = datetime.fromtimestamp(lock_timestamp_ms / 1000.0, tz=timezone.utc)
                    current_time = datetime.now(timezone.utc)

                    # Check if lock is stale
                    age_minutes = (current_time - lock_time).total_seconds() / 60

                    if age_minutes > timeout_minutes:
                        # Stale lock - delete it
                        print(f"⚠️  Cleaning up stale lock: {lock_name} (age: {age_minutes:.1f} min)")
                        try:
                            self.push("origin", "--delete", lock_name)
                            self.delete_local_tag(lock_name)
                        except GitCommandError as e:
                            print(f"Warning: Failed to delete stale lock: {e}")
                        # Continue to create new lock
                    else:
                        # Recent lock - respect it
                        raise GitCommandError(
                            f"Branch '{branch_name}' is locked by another process.\n"
                            f"Lock: {lock_name}\n"
                            f"Age: {age_minutes:.1f} minutes\n"
                            f"Wait a few minutes and retry, or manually delete the lock tag if the process died.",
                            status=1
                        )

        # Create new lock with UTC timestamp in milliseconds
        timestamp_ms = int(time.time() * 1000)
        lock_tag = f"lock-{safe_branch_name}-{timestamp_ms}"

        # Create local tag
        self.create_tag(lock_tag, message=f"Lock on {branch_name} at {datetime.now(timezone.utc).isoformat()}")

        # Push tag (ATOMIC - this is the lock acquisition)
        try:
            self.push_tag(lock_tag)
        except GitCommandError as e:
            # Push failed - someone else got the lock first
            # Cleanup local tag
            self.delete_local_tag(lock_tag)

            raise GitCommandError(
                f"Failed to acquire lock on '{branch_name}'.\n"
                f"Another process acquired it first.\n"
                f"Retry in a few seconds.",
                status=1
            ) from e

        return lock_tag


    def release_branch_lock(self, lock_tag: str) -> None:
        """
        Release branch lock by deleting lock tag.

        Always called in finally block to ensure cleanup.
        Non-fatal if deletion fails (logs warning).

        Args:
            lock_tag: Lock tag name to release (e.g., "lock-ho-prod-1704123456789")

        Examples:
            lock_tag = hgit.acquire_branch_lock("ho-prod")
            try:
                # ... work ...
            finally:
                hgit.release_branch_lock(lock_tag)
        """
        # Best effort - continue even if fails
        try:
            # Delete remote tag
            self.push("origin", "--delete", lock_tag)
        except GitCommandError as e:
            print(f"⚠️  Warning: Failed to delete remote lock tag {lock_tag}: {e}")

        try:
            # Delete local tag
            self.delete_local_tag(lock_tag)
        except GitCommandError as e:
            print(f"⚠️  Warning: Failed to delete local lock tag {lock_tag}: {e}")


    def is_branch_locked(self, branch_name: str, timeout_minutes: int = 30) -> bool:
        """Return True if a valid (non-stale) lock tag for branch_name exists on origin."""
        self.fetch_tags()
        safe_branch_name = branch_name.replace('/', '-')
        lock_pattern = f"lock-{safe_branch_name}-*"
        existing_locks = self.list_tags(pattern=lock_pattern)
        if not existing_locks:
            return False
        lock_name = existing_locks[0]
        remote_ref = self.__git_repo.git.ls_remote(
            '--tags', 'origin', f'refs/tags/{lock_name}'
        ).strip()
        if not remote_ref:
            return False
        match = re.search(r'-(\d+)$', lock_name)
        if not match:
            return True
        lock_timestamp_ms = int(match.group(1))
        lock_time = datetime.fromtimestamp(lock_timestamp_ms / 1000.0, tz=timezone.utc)
        age_minutes = (datetime.now(timezone.utc) - lock_time).total_seconds() / 60
        return age_minutes <= timeout_minutes

    def list_tags(self, pattern: Optional[str] = None) -> List[str]:
        """
        List tags matching glob pattern.

        Args:
            pattern: Optional glob pattern (e.g., "lock-*", "lock-ho-prod-*")

        Returns:
            List of tag names matching pattern

        Examples:
            # List all locks
            locks = hgit.list_tags("lock-*")

            # List locks on specific branch
            ho_prod_locks = hgit.list_tags("lock-ho-prod-*")
        """
        all_tags = [tag.name for tag in self.__git_repo.tags]

        if pattern:
            return [tag for tag in all_tags if fnmatch.fnmatch(tag, pattern)]

        return all_tags

    def rename_branch(
        self,
        old_name: str,
        new_name: str,
        delete_remote_old: bool = True
    ) -> None:
        """
        Rename local and remote branch atomically.

        Performs complete branch rename workflow: creates new branch from old,
        pushes new to remote, deletes old from remote and local. Used by
        ReleaseManager to archive patch branches after integration.

        Workflow:
        1. Fetch latest from origin (ensure we have latest state)
        2. Create new local branch from old branch (preserves history)
        3. Push new branch to remote with upstream tracking
        4. Delete old branch from remote (if delete_remote_old=True)
        5. Delete old local branch

        Args:
            old_name: Current branch name (e.g., "ho-patch/456-user-auth")
            new_name: New branch name (e.g., "ho-release/1.3.6/456-user-auth")
            delete_remote_old: If True, delete old branch on remote
                            If False, keep old branch on remote (for backup)

        Raises:
            GitCommandError: If branch operations fail:
                - Old branch doesn't exist
                - New branch already exists
                - Push/delete operations fail
                - Remote access issues

        Examples:
            # Archive patch branch after integration
            hgit.rename_branch(
                "ho-patch/456-user-auth",
                "ho-release/1.3.6/456-user-auth"
            )
            # Result:
            # - Local: ho-patch/456 deleted, ho-release/1.3.6/456 created
            # - Remote: ho-patch/456 deleted, ho-release/1.3.6/456 created

            # Restore patch branch from archive
            hgit.rename_branch(
                "ho-release/1.3.6/456-user-auth",
                "ho-patch/456-user-auth"
            )
            # Result: Branch restored to active development namespace

            # Rename without deleting old remote (keep backup)
            hgit.rename_branch(
                "ho-patch/456-user-auth",
                "ho-release/1.3.6/456-user-auth",
                delete_remote_old=False
            )
            # Result: Both branches exist on remote (old + new)

        Notes:
            - Complete Git history is preserved (new branch points to same commits)
            - If old branch is currently checked out, operation fails
            - Upstream tracking is automatically set for new branch
            - Remote operations may fail due to network or permissions
        """
        # 1. Fetch latest from origin to ensure we have up-to-date refs
        self.fetch_from_origin()

        # 2. Check if old branch exists (local or remote)
        origin = self.__git_repo.remote('origin')
        old_branch_exists_local = old_name in self.__git_repo.heads
        old_branch_exists_remote = old_name in [
            ref.name.replace('origin/', '', 1) for ref in origin.refs
        ]

        if not old_branch_exists_local and not old_branch_exists_remote:
            raise GitCommandError(
                f"Branch '{old_name}' does not exist locally or on remote",
                status=1
            )

        # 3. Check if new branch already exists
        new_branch_exists_local = new_name in self.__git_repo.heads
        new_branch_exists_remote = new_name in [
            ref.name.replace('origin/', '', 1) for ref in origin.refs
        ]

        if new_branch_exists_local or new_branch_exists_remote:
            raise GitCommandError(
                f"Branch '{new_name}' already exists. Cannot rename.",
                status=1
            )

        # 4. Create new local branch from old branch
        # If old branch only exists on remote, create from remote ref
        if not old_branch_exists_local and old_branch_exists_remote:
            self.__git_repo.git.branch(new_name, f"origin/{old_name}")
        else:
            self.__git_repo.git.branch(new_name, old_name)

        # 5. Push new branch to remote with upstream tracking
        try:
            self._push(f"{new_name}:{new_name}", set_upstream=True)
        except GitCommandError:
            # Rollback: delete local new branch
            try:
                self.__git_repo.git.branch("-D", new_name)
            except GitCommandError:
                pass  # Best effort

            raise

        # 6. Delete old branch from remote (if requested)
        if delete_remote_old and old_branch_exists_remote:
            try:
                self._push(refspec=f":{old_name}")  # Delete remote branch
            except GitCommandError as e:
                # Non-fatal: log warning but continue
                # New branch is already on remote, which is the main goal
                print(
                    f"Warning: Failed to delete old remote branch '{old_name}': {e}",
                    file=sys.stderr
                )

        # 7. Delete old local branch (if exists and not currently checked out)
        if old_branch_exists_local:
            # Check if old branch is currently checked out
            current_branch = str(self.__git_repo.active_branch)

            if current_branch == old_name:
                # Cannot delete currently checked out branch
                # This is expected behavior - caller should checkout another branch first
                raise GitCommandError(
                    f"Cannot delete branch '{old_name}' while it is checked out. "
                    f"Checkout another branch first.",
                    status=1
                )

            try:
                self.__git_repo.git.branch("-D", old_name)
            except GitCommandError as e:
                # Non-fatal: new branch exists, which is the main goal
                print(
                    f"Warning: Failed to delete old local branch '{old_name}': {e}",
                    file=sys.stderr
                )

    def get_remote_branches(self) -> List[str]:
        """
        Get list of all remote branches.

        Returns:
            List of remote branch names with 'origin/' prefix
            Example: ['origin/ho-prod', 'origin/ho-patch/456-user-auth']

        Examples:
            branches = hgit.get_remote_branches()
            # → ['origin/ho-prod', 'origin/ho-patch/456', 'origin/ho-patch/789']

            # Filter for patch branches
            patch_branches = [b for b in branches if 'ho-patch' in b]
        """
        origin = self.__git_repo.remote('origin')
        return [
            ref.name
            for ref in origin.refs
            if not ref.name.endswith('/HEAD')
        ]

    def get_local_branches(self, pattern: Optional[str] = None) -> List[str]:
        """
        Get list of local branches, optionally filtered by pattern.

        Args:
            pattern: Optional glob pattern to filter branches (e.g., "ho-*", "ho-patch/*")

        Returns:
            List of local branch names (without 'refs/heads/' prefix)
            Example: ['ho-prod', 'ho-patch/456-user-auth', 'ho-release/1.0.0/123']

        Examples:
            # Get all local branches
            all_branches = hgit.get_local_branches()
            # → ['ho-prod', 'ho-patch/456', 'ho-release/1.0.0/123']

            # Get only ho-patch branches
            patch_branches = hgit.get_local_branches(pattern="ho-patch/*")
            # → ['ho-patch/456', 'ho-patch/789']

            # Get only ho-release branches
            release_branches = hgit.get_local_branches(pattern="ho-release/*")
            # → ['ho-release/1.0.0/123', 'ho-release/1.0.0/456']
        """
        branches = [head.name for head in self.__git_repo.heads]
        if pattern is not None:
            branches = [b for b in branches if fnmatch.fnmatch(b, pattern)]
        return branches

    def prune_local_branches(
        self,
        pattern: str = "ho-*",
        dry_run: bool = False,
        exclude_current: bool = True,
        force: bool = False
    ) -> dict:
        """
        Delete local hop branches that no longer exist on remote origin.

        Origin is the source of truth: a branch deleted there has no
        reason to survive locally. Only ho-* branches are ever considered
        - a developer's own branches are none of this method's business -
        and ho-prod is always kept.

        Deletion uses `git branch -d`, so a branch carrying commits that
        exist nowhere else is refused rather than destroyed. Those are
        reported under 'unmerged' for the caller to raise explicitly;
        force=True then deletes them with `git branch -D`. This matters:
        a patch branch whose remote was deleted before its work was
        merged is the only remaining copy of that work, and it used to be
        removed by a single blanket confirmation.

        When exclude_current is False and the branch to delete is the one
        checked out, this switches to ho-prod first - you cannot delete
        the branch you stand on, and leaving it behind would defeat the
        point of the sync.

        Args:
            pattern: Glob pattern limiting the branches considered
                    (default "ho-*"). Non-hop branches are skipped
                    whatever the pattern says.
            dry_run: If True, only report what would be deleted
            exclude_current: If True, never touch the current branch
            force: If True, delete even branches carrying unmerged
                  commits (git branch -D)

        Returns:
            dict with keys:
                'deleted': List of deleted branch names
                'unmerged': List of (branch_name, commit_count) for branches
                            kept because they carry unmerged commits
                'skipped': List of (branch_name, reason) tuples
                'errors': List of (branch_name, error_message) tuples
                'switched_to': Branch checked out to allow deleting the
                               current one, or None

        Examples:
            # What would go (dry run)
            result = hgit.prune_local_branches(dry_run=True)
            print(f"Would delete: {result['deleted']}")
            print(f"Would keep (unmerged): {result['unmerged']}")

            # Delete, current branch included, work preserved
            result = hgit.prune_local_branches(exclude_current=False)

            # Delete unmerged ones too, on explicit demand
            result = hgit.prune_local_branches(exclude_current=False, force=True)
        """
        # Fetch from remote to get up-to-date branch list
        try:
            self.fetch_from_origin()
        except GitCommandError as e:
            return {
                'deleted': [],
                'unmerged': [],
                'skipped': [],
                'errors': [('fetch', f"Failed to fetch from origin: {e}")],
                'switched_to': None
            }

        # Always needed: to exclude the current branch when asked, and
        # otherwise to know we must leave it before deleting it - git
        # refuses to delete a branch used by a worktree.
        current_branch = None
        try:
            current_branch = str(self.__git_repo.active_branch)
        except TypeError:
            # active_branch raises TypeError when HEAD is detached
            pass

        # Get local and remote branches
        local_branches = self.get_local_branches(pattern=pattern)
        remote_branches = self.get_remote_branches()

        # Convert remote branches to set (without 'origin/' prefix)
        remote_branch_names = {
            b.replace('origin/', '') for b in remote_branches
        }

        deleted = []
        unmerged = []
        skipped = []
        errors = []
        switched_to = None

        for branch in local_branches:
            # Skip ho-prod and ho-state (always keep)
            if branch in ('ho-prod', 'ho-state'):
                skipped.append((branch, 'protected branch'))
                continue

            # Never touch branches outside the hop namespace, whatever
            # the pattern allows
            if not branch.startswith('ho-'):
                skipped.append((branch, 'not a hop branch'))
                continue

            # The branch of a release candidate on a staging server,
            # ho-prod-X.Y.Z-rcN, is local by design: made from its tag by
            # `upgrade`, it is what `rollback` checks out (#69).
            if re.fullmatch(r'ho-prod-\d+\.\d+\.\d+-rc\d+', branch):
                skipped.append((branch, 'release candidate (staging)'))
                continue

            # Skip current branch if requested
            if exclude_current and branch == current_branch:
                skipped.append((branch, 'currently checked out'))
                continue

            # Check if branch exists on remote
            if branch in remote_branch_names:
                skipped.append((branch, 'exists on remote'))
                continue

            # Branch doesn't exist on remote - it should go, unless it
            # carries commits that exist nowhere else.
            unmerged_count = self.count_unmerged_commits(branch)

            if dry_run:
                if unmerged_count and not force:
                    unmerged.append((branch, unmerged_count))
                else:
                    deleted.append(branch)
                continue

            # Deleting the branch we stand on requires leaving it first.
            if branch == current_branch:
                try:
                    self.__git_repo.git.checkout('ho-prod')
                    switched_to = 'ho-prod'
                    current_branch = 'ho-prod'
                except GitCommandError as e:
                    errors.append((branch, f"Could not leave {branch}: {e}"))
                    continue

            try:
                # -d refuses a branch that is not fully merged: git is
                # the backstop even when the count above says otherwise
                self.__git_repo.git.branch('-D' if force else '-d', branch)
                deleted.append(branch)
            except GitCommandError as e:
                if not force and 'not fully merged' in str(e):
                    unmerged.append((branch, unmerged_count))
                else:
                    errors.append((branch, str(e)))

        return {
            'deleted': deleted,
            'unmerged': unmerged,
            'skipped': skipped,
            'errors': errors,
            'switched_to': switched_to
        }

    def count_unmerged_commits(self, branch: str, base: str = 'ho-prod') -> int:
        """
        Number of commits on branch that are not in base.

        Used to tell a stale branch that can be dropped without loss from
        one that is the last copy of somebody's work.

        Args:
            branch: Branch to inspect
            base: Branch to compare against (default ho-prod)

        Returns:
            Commit count, 0 when everything is already in base or when
            the comparison cannot be made
        """
        try:
            return int(self.__git_repo.git.rev_list('--count', f'{base}..{branch}'))
        except (GitCommandError, ValueError):
            return 0

    def get_active_branches_status(self, stage_files: list = None) -> dict:
        """
        Get status of active Half-ORM branches (branches that can still be modified).

        Active branches are:
        1. ho-patch/* branches (in development)
        2. ho-release/{version}/* branches that are in stage files (not yet promoted)

        For each branch, checks:
        - Does it exist on remote?
        - Is it ahead/behind/synced/diverged with remote?
        - Number of commits ahead/behind

        Args:
            stage_files: List of stage file paths to identify active ho-release branches.
                        If None, considers all ho-release branches as potentially active.

        Returns:
            dict with keys:
                'current_branch': str - Currently checked out branch
                'patch_branches': list of dicts for ho-patch/* branches
                'release_branches': list of dicts for ho-release/* branches
                Each dict contains:
                    'name': str
                    'is_current': bool
                    'exists_on_remote': bool
                    'sync_status': str - 'synced', 'ahead', 'behind', 'diverged', 'no_remote'
                    'ahead': int
                    'behind': int
                    'in_stage_file': bool (for release branches only)

        Examples:
            status = hgit.get_active_branches_status()
            # → {
            #     'current_branch': 'ho-patch/123-fix',
            #     'patch_branches': [
            #         {'name': 'ho-patch/123-fix', 'is_current': True, 'exists_on_remote': True,
            #          'sync_status': 'ahead', 'ahead': 2, 'behind': 0}
            #     ],
            #     'release_branches': [
            #         {'name': 'ho-release/1.0.0/456', 'exists_on_remote': False,
            #          'sync_status': 'no_remote', 'in_stage_file': True}
            #     ]
            # }
        """
        # Fetch to get latest remote refs
        try:
            self.fetch_from_origin()
        except GitCommandError:
            pass  # Best effort for a status method

        # Get current branch
        try:
            current_branch = str(self.__git_repo.active_branch)
        except TypeError:
            # active_branch raises TypeError when HEAD is detached
            current_branch = None

        # Get remote branches
        remote_branches = self.get_remote_branches()
        remote_branch_names = {b.replace('origin/', '') for b in remote_branches}

        # Get ho-patch branches (local + remote)
        local_patch_branches = self.get_local_branches(pattern="ho-patch/*")
        remote_patch_branches = [b.replace('origin/', '') for b in remote_branches
                                if b.startswith('origin/ho-patch/')]
        # Combine local and remote, avoiding duplicates
        all_patch_branches = list(set(local_patch_branches + remote_patch_branches))

        # Get ho-staged branches (patches merged into a release, awaiting prod promotion)
        local_staged_branches = self.get_local_branches(pattern="ho-staged/*")
        remote_staged_branches = [b.replace('origin/', '') for b in remote_branches
                                  if b.startswith('origin/ho-staged/')]
        all_staged_branches = list(set(local_staged_branches + remote_staged_branches))

        # Get ho-release branches (local + remote)
        local_release_branches = self.get_local_branches(pattern="ho-release/*")
        remote_release_branches = [b.replace('origin/', '') for b in remote_branches
                                  if b.startswith('origin/ho-release/')]
        # Combine local and remote, avoiding duplicates
        all_release_branches = list(set(local_release_branches + remote_release_branches))

        # Parse stage files to identify active release branches and their order
        active_release_patches = set()
        patch_order = {}  # {version: [ordered_patch_ids]}
        if stage_files:
            for stage_file_path in stage_files:
                try:
                    # Extract version from filename (e.g., "0.1.0-stage.txt" -> "0.1.0")
                    filename = Path(stage_file_path).name
                    version = filename.replace('-stage.txt', '')

                    content = Path(stage_file_path).read_text()
                    ordered_patches = []
                    for line in content.split('\n'):
                        line = line.strip()
                        if line and not line.startswith('#'):
                            active_release_patches.add(line)
                            ordered_patches.append(line)

                    if ordered_patches:
                        patch_order[version] = ordered_patches
                except (OSError, ValueError):
                    pass

        def get_branch_info(branch: str, check_stage: bool = False, is_local: bool = True) -> dict:
            """Helper to get branch status.

            Args:
                branch: Branch name
                check_stage: Whether to check stage file membership
                is_local: Whether branch exists locally
            """
            info = {
                'name': branch,
                'is_current': branch == current_branch,
                'exists_locally': is_local,
                'exists_on_remote': branch in remote_branch_names,
                'sync_status': 'unknown',
                'ahead': 0,
                'behind': 0
            }

            if check_stage:
                # Extract patch_id and version from ho-release/{version}/{patch_id}
                parts = branch.split('/')
                if len(parts) == 3:
                    version = parts[1]
                    patch_id = parts[2]
                    info['in_stage_file'] = patch_id in active_release_patches

                    # Add order if patch is in a stage file
                    if patch_id in active_release_patches and version in patch_order:
                        try:
                            info['order'] = patch_order[version].index(patch_id)
                        except ValueError:
                            info['order'] = 999  # Fallback if not found
                    else:
                        info['order'] = 999  # Not in stage
                else:
                    info['in_stage_file'] = False
                    info['order'] = 999

            # Determine sync status
            if not info['exists_on_remote']:
                info['sync_status'] = 'no_remote'
            elif not info['exists_locally']:
                info['sync_status'] = 'remote_only'
            else:
                # Both local and remote exist - check sync
                try:
                    is_synced, status = self.is_branch_synced(branch, remote='origin')
                    info['sync_status'] = status

                    if not is_synced and status in ('ahead', 'behind', 'diverged'):
                        try:
                            counts = self.__git_repo.git.rev_list(
                                '--left-right', '--count',
                                f'{branch}...origin/{branch}'
                            )
                            ahead, behind = counts.strip().split()
                            info['ahead'] = int(ahead)
                            info['behind'] = int(behind)
                        except (GitCommandError, ValueError):
                            pass
                except GitCommandError:
                    info['sync_status'] = 'error'

            return info

        # Build branch info with local/remote indication
        patch_branch_infos = []
        for branch in all_patch_branches:
            is_local = branch in local_patch_branches
            patch_branch_infos.append(get_branch_info(branch, is_local=is_local))

        staged_branch_infos = []
        for branch in all_staged_branches:
            is_local = branch in local_staged_branches
            staged_branch_infos.append(get_branch_info(branch, is_local=is_local))

        release_branch_infos = []
        for branch in all_release_branches:
            is_local = branch in local_release_branches
            release_branch_infos.append(get_branch_info(branch, check_stage=True, is_local=is_local))

        # ho-prod is always active — include it without special treatment.
        prod_branch_info = None
        local_prod = self.branch_exists('ho-prod')
        if local_prod or 'ho-prod' in remote_branch_names:
            prod_branch_info = get_branch_info('ho-prod', is_local=local_prod)

        return {
            'current_branch': current_branch,
            'prod_branch': prod_branch_info,
            'patch_branches': patch_branch_infos,
            'staged_branches': staged_branch_infos,
            'release_branches': release_branch_infos
        }

    def _fast_forward_in_place(self, branch: str, current_branch: Optional[str]) -> None:
        """Move `branch` forward to origin/`branch` without leaving the current branch.

        Checking a branch out to pull it, then coming back, loses uncommitted
        work: a file deleted in the working tree but absent from that branch
        is restored from the current branch on the way back. The current
        branch is merged --ff-only, which keeps local changes (or refuses);
        any other branch only has its ref moved, checked as a fast-forward.

        Raises:
            GitCommandError: if it is not a fast-forward, or the merge refuses.
        """
        remote_sha = self.__git_repo.remotes.origin.refs[branch].commit.hexsha
        if branch == current_branch:
            self.__git_repo.git.merge('--ff-only', f'origin/{branch}')
            return
        local_sha = self.__git_repo.heads[branch].commit.hexsha
        # Exits non-zero (GitCommandError) unless local is an ancestor.
        self.__git_repo.git.merge_base('--is-ancestor', local_sha, remote_sha)
        # The old value makes the update conditional: nothing moved meanwhile.
        self.__git_repo.git.update_ref(f'refs/heads/{branch}', remote_sha, local_sha)

    def sync_active_branches(self, pattern: str = "ho-*", dead_branches=None) -> dict:
        """
        Synchronize local branches with remote (origin is the source of truth).

        Remote-first approach:
        1. For each remote branch matching pattern:
           - If local exists and is behind → fast-forward, in place (no
             checkout: see _fast_forward_in_place)
           - If local exists and is synced → skip
           - If local exists and is ahead → skip (user must push)
           - If local exists and diverged → skip (conflict to resolve)
           - If local doesn't exist → create local tracking branch

        Note: Local branches that no longer exist on remote are handled
        separately by stale branch detection/cleanup.

        Args:
            pattern: Glob pattern for branches to sync (default: "ho-*")
            dead_branches: optional callable, called after the fetch, that
                returns {branch: reason} for the branches that must not
                exist any more (ho-patch/X of a merged patch, #82): they
                are neither created nor updated, and are reported in
                'skipped' as (branch, 'dead: <reason>').

        Returns:
            dict with keys:
                'synced': list of branch names that were fast-forward synced
                'created': list of branch names that were created from remote
                'skipped': list of (branch, reason) tuples for branches not synced
                'errors': list of (branch, error) tuples for failed syncs
                'current_branch': str - branch we're on after sync

        Example:
            result = hgit.sync_active_branches()
            # → {
            #     'synced': ['ho-release/0.1.0', 'ho-patch/42-feature'],
            #     'created': ['ho-patch/99-new-from-colleague'],
            #     'skipped': [('ho-patch/43-other', 'ahead')],
            #     'errors': [],
            #     'current_branch': 'ho-patch/42-feature'
            # }
        """
        import fnmatch

        synced = []
        created = []
        skipped = []
        errors = []

        # Save current branch
        try:
            original_branch = str(self.__git_repo.active_branch)
        except TypeError:
            # active_branch raises TypeError when HEAD is detached
            original_branch = None

        # Fetch first to get latest remote state
        try:
            self.__git_repo.remotes.origin.fetch(prune=True)
        except GitCommandError as e:
            return {
                'synced': [],
                'created': [],
                'skipped': [],
                'errors': [('fetch', str(e))],
                'current_branch': original_branch
            }

        # Get local and remote branches
        local_branches = set(self.get_local_branches(pattern=pattern))
        remote_branches = self.get_remote_branches()

        # Filter remote branches matching pattern (strip origin/ prefix)
        remote_branch_names = []
        for rb in remote_branches:
            branch_name = rb.replace('origin/', '')
            if fnmatch.fnmatch(branch_name, pattern):
                remote_branch_names.append(branch_name)

        dead = dead_branches() if dead_branches else {}

        # Process each remote branch
        for branch in remote_branch_names:
            if branch in dead:
                skipped.append((branch, f'dead: {dead[branch]}'))
                continue
            if branch == 'ho-state':
                # Checked out at .hop/: brought up to date by HopState.refresh (#92).
                continue
            if branch in local_branches:
                # Branch exists locally - check sync status
                try:
                    is_synced, status = self.is_branch_synced(branch, remote='origin')

                    if is_synced:
                        skipped.append((branch, 'already_synced'))
                        continue

                    if status == 'ahead':
                        skipped.append((branch, 'ahead'))
                        continue

                    if status == 'diverged':
                        skipped.append((branch, 'diverged'))
                        continue

                    if status == 'behind':
                        try:
                            self._fast_forward_in_place(branch, original_branch)
                            synced.append(branch)
                        except GitCommandError as e:
                            errors.append((branch, str(e)))

                except GitCommandError as e:
                    errors.append((branch, f"status check failed: {e}"))
            else:
                # Branch doesn't exist locally - create it tracking remote
                try:
                    # Create local branch tracking remote
                    remote_ref = self.__git_repo.remotes.origin.refs[branch]
                    self.__git_repo.create_head(branch, remote_ref)
                    # Set up tracking
                    self.__git_repo.heads[branch].set_tracking_branch(remote_ref)
                    created.append(branch)
                except GitCommandError as e:
                    errors.append((branch, f"create failed: {e}"))


        return {
            'synced': synced,
            'created': created,
            'skipped': skipped,
            'errors': errors,
            'current_branch': original_branch
        }
