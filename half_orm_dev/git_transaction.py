"""
Atomic writes to the origin (#84, #87).

A command that changes the origin builds every commit it produces without
touching the working tree nor the index of the clone, collects the ref
updates, each with the value it expects the origin to have, and publishes
them in one ``git push --atomic`` with a lease on every ref: all or nothing
on the origin. The push is the commit point of the command: before it,
nothing changed anywhere; after it, everything is done, and the local refs
follow in one ``git update-ref --stdin`` transaction.

If the process dies between the push and the local update, the clone is
only behind the origin: the next command brings it up to date
(Repo.sync_with_origin). The same if the local update fails: publish()
then raises LocalUpdateError, which is not a GitTransactionError: what
was published must not be rolled back.

    tx = GitTransaction(repo_dir)
    base = tx.local_sha('ho-prod')
    new = tx.commit(base, "message", {'.hop/releases/1.0.0-patches.toml': tx.blob(b'...')})
    tx.update('ho-prod', new)
    tx.create('ho-release/1.0.0', new)
    tx.publish(end_on='ho-release/1.0.0')
"""

from __future__ import annotations

import os
import re
import subprocess
import tempfile
from dataclasses import dataclass
from typing import Callable, Dict, List, Optional, Tuple

from half_orm_dev.errors import HalfORMDevError

MINIMUM_GIT = (2, 38)

# The mode and object of a path in a tree, or None to remove the path.
Entry = Optional[Tuple[str, str]]


class GitTransactionError(HalfORMDevError):
    """A git command of the transaction failed. Nothing was published."""


class CherryPickConflictError(GitTransactionError):
    """A commit cannot be replayed without conflicts (#97). Nothing was
    published.

    Attributes:
        commit: the commit replayed.
        paths: the conflicted paths.
    """

    def __init__(self, commit, paths):
        super().__init__(f"{commit[:12]} conflicts in: {', '.join(paths)}")
        self.commit = commit
        self.paths = paths


class LocalUpdateError(HalfORMDevError):
    """Everything was published, but the clone could not follow (a local
    ref locked, a checkout refused...). Not a GitTransactionError: the
    command is done and nothing must be rolled back; the clone is only
    behind the origin, and the next command brings it up to date."""


class GitTooOldError(GitTransactionError):
    """The installed git is older than MINIMUM_GIT."""


class PushRefusedError(GitTransactionError):
    """The origin refused the push: nothing was published.

    Attributes:
        refused: [(ref, reason)] as git reported them.
        stale: True if a lease failed: someone pushed in between.
    """

    def __init__(self, message, refused, stale):
        super().__init__(message)
        self.refused = refused
        self.stale = stale


@dataclass
class RefUpdate:
    """A branch (or, given as refs/tags/<name>, a tag) to create, update or delete.

    new: the commit the branch points to after the push, None to delete it.
    expected: the commit the origin must have, None if the branch must not
        exist on the origin.
    """
    branch: str
    new: Optional[str]
    expected: Optional[str]

    @property
    def ref(self) -> str:
        "The full name of the ref."
        return self.branch if self.branch.startswith('refs/') else f'refs/heads/{self.branch}'

    @property
    def is_branch(self) -> bool:
        return self.ref.startswith('refs/heads/')


def git_version(runner=subprocess.run) -> Tuple[int, ...]:
    "The version of the installed git, as a tuple of ints."
    out = runner(['git', '--version'], capture_output=True, text=True, check=True).stdout
    found = re.search(r'(\d+)\.(\d+)(?:\.(\d+))?', out)
    if not found:
        raise GitTransactionError(f"Cannot read the version of git: {out.strip()}")
    return tuple(int(part) for part in found.groups() if part is not None)


def check_git_version() -> None:
    "Raise GitTooOldError if git is older than MINIMUM_GIT."
    installed = git_version()
    if installed[:2] < MINIMUM_GIT:
        raise GitTooOldError(
            f"half_orm dev needs git {'.'.join(map(str, MINIMUM_GIT))} or later "
            f"(git {'.'.join(map(str, installed))} is installed): it builds the "
            f"commits of a command without touching your working tree, and "
            f"publishes them in one atomic push. Upgrade git, then run the "
            f"command again."
        )


class GitTransaction:
    """The commits and ref updates of one command, published in one push."""

    def __init__(self, repo_dir: str, remote: str = 'origin',
                 before_push: Optional[Callable[[], None]] = None):
        """
        Args:
            repo_dir: the working directory of the clone.
            remote: the remote to publish to.
            before_push: called before the push (HGit refuses there to
                write from a mirror).
        """
        check_git_version()
        self._dir = str(repo_dir)
        self._remote = remote
        self._before_push = before_push
        self._updates: Dict[str, RefUpdate] = {}
        self._sign = self._config_bool('commit.gpgSign')

    # ── git ──────────────────────────────────────────────────────────────

    def _run(self, *args, input=None, env=None, check=True):
        full_env = None
        if env:
            full_env = dict(os.environ)
            full_env.update(env)
        result = subprocess.run(
            ['git', *args], cwd=self._dir, input=input, env=full_env,
            capture_output=True, text=not isinstance(input, bytes))
        if check and result.returncode != 0:
            stderr = result.stderr if isinstance(result.stderr, str) else result.stderr.decode(errors='replace')
            raise GitTransactionError(
                f"git {' '.join(args[:2])} failed: {stderr.strip()}")
        return result

    def _out(self, *args, **kwargs) -> str:
        out = self._run(*args, **kwargs).stdout
        if isinstance(out, bytes):
            out = out.decode()
        return out.strip()

    def _config_bool(self, key) -> bool:
        result = self._run('config', '--bool', key, check=False)
        return result.returncode == 0 and result.stdout.strip() == 'true'

    # ── reading ──────────────────────────────────────────────────────────

    def _sha(self, ref) -> Optional[str]:
        result = self._run('rev-parse', '--verify', '--quiet', f'{ref}^{{commit}}', check=False)
        return result.stdout.strip() or None

    def local_sha(self, branch: str) -> Optional[str]:
        "The commit of the local branch, None if it does not exist."
        return self._sha(f'refs/heads/{branch}')

    def remote_sha(self, branch: str) -> Optional[str]:
        "The commit of the branch on the origin at the last fetch, None if absent."
        return self._sha(f'refs/remotes/{self._remote}/{branch}')

    def entries(self, commit: str, prefix: str = '') -> Dict[str, Tuple[str, str]]:
        "{path: (mode, object)} of the files of commit under prefix."
        args = ['ls-tree', '-r', '-z', '--full-tree', commit]
        if prefix:
            args += ['--', prefix]
        out = self._run(*args).stdout
        found = {}
        for record in out.split('\0'):
            if not record:
                continue
            meta, path = record.split('\t', 1)
            mode, _type, obj = meta.split()
            found[path] = (mode, obj)
        return found

    def read(self, commit: str, path: str) -> Optional[str]:
        "The content of path in commit, None if it is not there."
        result = self._run('show', f'{commit}:{path}', check=False)
        return result.stdout if result.returncode == 0 else None

    # ── building ─────────────────────────────────────────────────────────

    def blob(self, content) -> str:
        "Store content (str or bytes) and return the (mode, object) entry of a file."
        data = content.encode() if isinstance(content, str) else content
        obj = self._out('hash-object', '-w', '--stdin', input=data)
        return ('100644', obj)

    def commit(self, parent: Optional[str], message: str,
               changes: Dict[str, Entry]) -> Optional[str]:
        """A commit on top of parent with changes applied, built without
        touching the working tree nor the index.

        Args:
            parent: the parent commit (None for a root commit).
            changes: {path: (mode, object)} to add or replace, {path: None}
                to remove.

        Returns:
            The new commit, or None if changes leave the tree of parent as it is.
        """
        tree = self._tree_with(parent, changes)
        if parent and tree == self._out('rev-parse', f'{parent}^{{tree}}'):
            return None
        return self.commit_tree(tree, parent, message)

    def _tree_with(self, base: Optional[str], changes: Dict[str, Entry]) -> str:
        "The tree of base (a commit or a tree; None: empty) with changes applied."
        handle, index = tempfile.mkstemp(prefix='hop-index-')
        os.close(handle)
        os.unlink(index)  # git creates it; an empty file is not a valid index
        env = {'GIT_INDEX_FILE': index}
        try:
            if base:
                self._run('read-tree', base, env=env)
            else:
                self._run('read-tree', '--empty', env=env)
            lines = []
            for path, entry in changes.items():
                if entry is None:
                    lines.append(f"0 {'0' * 40}\t{path}")
                else:
                    lines.append(f"{entry[0]} {entry[1]}\t{path}")
            if lines:
                self._run('update-index', '--index-info',
                          input='\n'.join(lines) + '\n', env=env)
            return self._out('write-tree', env=env)
        finally:
            if os.path.exists(index):
                os.unlink(index)

    def commit_tree(self, tree: str, parent: Optional[str], message: str,
                    *other_parents: str, env: Optional[Dict[str, str]] = None) -> str:
        """A commit of tree on top of parent (None: a root commit), and of
        other_parents (a merge). env: GIT_AUTHOR_* to keep an author."""
        args = ['commit-tree', tree, '-m', message]
        for one in (parent, *other_parents):
            if one:
                args += ['-p', one]
        if self._sign:
            # commit-tree does not read commit.gpgSign: what `git commit`
            # would sign is signed.
            args.append('-S')
        return self._out(*args, env=env)

    def is_ancestor(self, ancestor: str, commit: str) -> bool:
        "Whether ancestor is commit or one of its ancestors."
        return self._run('merge-base', '--is-ancestor', ancestor, commit,
                         check=False).returncode == 0

    def cherry_pick(self, commit: str, onto: str,
                    resolve: Optional[Callable[[str, Dict[int, Tuple[str, str]]], Entry]] = None
                    ) -> str:
        """Replay commit (not a merge) on top of onto, as `git cherry-pick`
        would, without touching the working tree nor the index (#97).

        The author and the message of commit are kept. A conflicted path is
        passed to resolve(path, {stage: (mode, object)}) -- stage 1 the
        parent of commit, 2 onto, 3 commit, each present only if the path
        exists there -- which returns the entry to keep, None to remove the
        path, or raises to give up.

        Returns:
            The new commit, or onto if commit changes nothing on it.

        Raises:
            CherryPickConflictError: a conflict and no resolve.
        """
        tree, stages = self._merge_tree(self._out('rev-parse', f'{commit}^1'), onto, commit)
        if stages:
            if resolve is None:
                raise CherryPickConflictError(commit, sorted(stages))
            tree = self._tree_with(tree, {path: resolve(path, found)
                                          for path, found in stages.items()})
        if tree == self._out('rev-parse', f'{onto}^{{tree}}'):
            return onto
        name, email, date, message = self._out(
            'log', '-1', '--format=%an%x00%ae%x00%ad%x00%B', '--date=raw', commit
        ).split('\0', 3)
        return self.commit_tree(tree, onto, message.rstrip('\n'), env={
            'GIT_AUTHOR_NAME': name, 'GIT_AUTHOR_EMAIL': email, 'GIT_AUTHOR_DATE': date})

    def revert(self, commit: str, onto: str) -> str:
        """Undo commit (not a merge) on top of onto, as `git revert` would,
        without touching the working tree nor the index.

        Returns:
            The new commit, or onto if it has nothing of commit any more.

        Raises:
            CherryPickConflictError: what commit changed was changed since.
        """
        tree, stages = self._merge_tree(commit, onto, self._out('rev-parse', f'{commit}^1'))
        if stages:
            raise CherryPickConflictError(commit, sorted(stages))
        if tree == self._out('rev-parse', f'{onto}^{{tree}}'):
            return onto
        subject = self._out('log', '-1', '--format=%s', commit)
        return self.commit_tree(
            tree, onto, f'Revert "{subject}"\n\nThis reverts commit {commit}.')

    def _merge_tree(self, base: str, onto: str, other: str) -> tuple:
        """Bring to onto the changes from base to other: (tree, conflicts),
        conflicts being {path: {stage: (mode, object)}}."""
        result = self._run('merge-tree', '--write-tree', '-z',
                           f'--merge-base={base}', onto, other, check=False)
        if result.returncode not in (0, 1):
            raise GitTransactionError(f"git merge-tree failed: {result.stderr.strip()}")
        fields = result.stdout.split('\0')
        stages: Dict[str, Dict[int, Tuple[str, str]]] = {}
        if result.returncode == 1:
            for field in fields[1:]:
                if not field:
                    break
                meta, path = field.split('\t', 1)
                mode, obj, stage = meta.split()
                stages.setdefault(path, {})[int(stage)] = (mode, obj)
        return fields[0], stages

    # ── ref updates ──────────────────────────────────────────────────────

    def _add(self, update: RefUpdate):
        if update.branch in self._updates:
            raise GitTransactionError(f"{update.branch} is updated twice in one transaction")
        self._updates[update.branch] = update

    def update(self, branch: str, new: str, expected: Optional[str] = None):
        """branch → new; the origin must have expected (default: its value at
        the last fetch). With no value at the last fetch, the branch must not
        exist on the origin."""
        if expected is None:
            expected = self.remote_sha(branch)
        self._add(RefUpdate(branch, new, expected))

    def create(self, branch: str, new: str):
        "Create branch at new; it must not exist on the origin."
        self._add(RefUpdate(branch, new, None))

    def create_tag(self, name: str, obj: str):
        """Create the tag name at obj (a tag object or a commit); it must not
        exist on the origin -- which makes it a reservation (#94)."""
        self._add(RefUpdate(f'refs/tags/{name}', obj, None))

    def delete(self, branch: str, expected: Optional[str] = None):
        "Delete branch; the origin must have expected (default: its value at the last fetch)."
        if expected is None:
            expected = self.remote_sha(branch)
        self._add(RefUpdate(branch, None, expected))

    def delete_tag(self, name: str):
        """Delete the tag name of this clone; the origin must have the same.
        One the origin does not have is not in the push."""
        ref = f'refs/tags/{name}'
        if self._out('ls-remote', self._remote, ref):
            self._add(RefUpdate(ref, None, self._out('rev-parse', ref)))

    @property
    def updates(self) -> List[RefUpdate]:
        return list(self._updates.values())

    # ── publishing ───────────────────────────────────────────────────────

    def _current_branch(self) -> Optional[str]:
        result = self._run('symbolic-ref', '--quiet', '--short', 'HEAD', check=False)
        return result.stdout.strip() or None

    def _push(self):
        args = ['push', '--atomic', '--porcelain', self._remote]
        for update in self._updates.values():
            args.append(f'--force-with-lease={update.ref}:{update.expected or ""}')
        for update in self._updates.values():
            args.append(f'{update.new}:{update.ref}' if update.new else f':{update.ref}')
        result = self._run(*args, check=False)
        if result.returncode == 0:
            return
        refused, stale = [], False
        for line in (result.stdout or '').splitlines():
            # <flag>\t<from>:<to>\t<summary> (<reason>)
            parts = line.split('\t')
            if len(parts) >= 3 and parts[0] == '!':
                ref = parts[1].split(':')[-1].replace('refs/heads/', '')
                refused.append((ref, parts[2]))
                if 'stale info' in parts[2]:
                    stale = True
        details = '\n'.join(f'  • {ref}: {reason}' for ref, reason in refused) \
            or '  ' + (result.stderr or result.stdout).strip()
        if stale:
            message = ("The origin changed while the command ran (someone pushed "
                       "in between): nothing was published.\n" + details +
                       "\nRun the command again: it starts from the new state of the origin.")
        else:
            message = "The origin refused the push: nothing was published.\n" + details
        raise PushRefusedError(message, refused, stale)

    def publish(self, end_on: Optional[str] = None, follow: bool = True) -> None:
        """Push every ref update in one atomic push, then update the local
        refs in one transaction, and check out end_on (or the branch the
        user was on, if it still exists).

        follow=False: push only. For a repository that is not (or will no
        longer be) the origin of this clone (set-git-origin, #101).

        Raises:
            PushRefusedError: the origin refused: nothing was published,
                nothing changed locally.
            LocalUpdateError: everything was published, but the local
                refs or the checkout could not follow.
        """
        if not self._updates:
            return
        if self._before_push:
            self._before_push()
        self._push()
        if not follow:
            return

        # The origin has everything: from here, a failure is the clone's only.
        current = self._current_branch()
        try:
            self._follow(current, end_on)
        except GitTransactionError as e:
            if current and self._current_branch() is None:
                # Back on the branch the user was on, as it was.
                self._run('checkout', '--quiet', current, check=False)
            raise LocalUpdateError(
                f"Published on the origin, but this clone could not follow: {e}\n"
                f"Nothing is to be done again: the next half_orm dev command "
                f"brings the clone up to date (or: git fetch"
                + (f", then git checkout {end_on}" if end_on else "") + ").") from e

    def _follow(self, current: Optional[str], end_on: Optional[str]) -> None:
        "The local refs follow the origin, in one transaction; end_on is checked out."
        moved = current in self._updates
        if moved:
            # The working tree stays as it is, on the commit HEAD had; the
            # checkout below moves it to the new state of the branch.
            self._run('checkout', '--quiet', '--detach')
        lines = ['start']
        for update in self._updates.values():
            refs = [update.ref]
            if update.is_branch:
                refs.append(f'refs/remotes/{self._remote}/{update.branch}')
            for ref in refs:
                if update.new:
                    lines.append(f'update {ref} {update.new}')
                else:
                    lines.append(f'delete {ref}')
        lines += ['prepare', 'commit']
        self._run('update-ref', '--stdin', input='\n'.join(lines) + '\n')
        for update in self._updates.values():
            if update.new and update.expected is None and update.is_branch:
                self._run('branch', '--quiet',
                          f'--set-upstream-to={self._remote}/{update.branch}',
                          update.branch, check=False)

        target = end_on
        if target is None and moved:
            target = current if self._updates[current].new else None
        if target:
            self._run('checkout', '--quiet', target)
