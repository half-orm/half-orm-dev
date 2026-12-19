"""
The state of a project: the orphan branch ho-state, checked out at .hop/ (#88, #92).

ho-state holds what every command shares: `config`, `releases/`, `model/`,
a README and a .gitignore for the local files of .hop/. In every clone,
.hop/ is a git worktree of ho-state; the code branches ignore .hop/.

- The code reads and writes .hop/ as files, where it always did.
- At the start of a command that changes the origin, refresh() brings .hop/
  to origin/ho-state: what a failed command left there is gone.
- At the end, the changes in .hop/ become one commit on ho-state, published
  in the atomic push of the command (add_to) or on their own (publish).
- `git switch ho-state` in the project is refused by git itself: the branch
  is checked out at .hop/.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Dict, Optional

from half_orm_dev.errors import HalfORMDevError

BRANCH = 'ho-state'

README = """# The state of the project, written by half-orm-dev

This branch is not code. It holds what half-orm-dev shares between the
developers of the project: its configuration (`config`), its releases
(`releases/`) and the schema of each production version (`model/`).

In every clone of the project it is checked out at `.hop/`, and only
`half_orm dev` commits to it: one commit per command that changes the
state, so its history is the journal of the project. Do not commit to it,
do not check it out elsewhere.
"""

GITIGNORE = """# Local files of .hop/, never shared
/local_config
/alt_config
/backups/
/production
/staging
/.fetching
"""

# Files of .hop/ that are local to a clone: they stay out of ho-state.
LOCAL_FILES = ('local_config', 'alt_config', 'backups', 'production', 'staging', '.fetching')


class HopStateError(HalfORMDevError):
    """The state could not be read, set up or published."""


class HopState:
    """The worktree .hop/ of the branch ho-state, in the clone at base_dir."""

    def __init__(self, base_dir, remote: str = 'origin'):
        self.base_dir = str(base_dir)
        self.path = os.path.join(self.base_dir, '.hop')
        self.remote = remote

    # ── git ──────────────────────────────────────────────────────────────

    def _git(self, *args, cwd=None, check=True, input=None):
        result = subprocess.run(
            ['git', *args], cwd=cwd or self.base_dir, input=input,
            capture_output=True, text=True)
        if check and result.returncode != 0:
            raise HopStateError(f"git {' '.join(args[:2])} failed: {result.stderr.strip()}")
        return result.stdout.strip()

    def _sha(self, ref) -> Optional[str]:
        out = subprocess.run(['git', 'rev-parse', '--verify', '--quiet', f'{ref}^{{commit}}'],
                             cwd=self.base_dir, capture_output=True, text=True).stdout.strip()
        return out or None

    # ── where is the state ───────────────────────────────────────────────

    @property
    def origin_sha(self) -> Optional[str]:
        "ho-state on the origin at the last fetch."
        return self._sha(f'refs/remotes/{self.remote}/{BRANCH}')

    @property
    def local_sha(self) -> Optional[str]:
        return self._sha(f'refs/heads/{BRANCH}')

    def is_worktree(self) -> bool:
        "Whether .hop/ is the worktree of ho-state."
        if not os.path.isfile(os.path.join(self.path, '.git')):
            return False
        result = subprocess.run(['git', 'symbolic-ref', '--quiet', '--short', 'HEAD'],
                                cwd=self.path, capture_output=True, text=True)
        return result.stdout.strip() == BRANCH

    # ── setting up ───────────────────────────────────────────────────────

    def _move_local_files_aside(self):
        "Move the files of .hop/ out of it; return where (None if .hop/ was absent)."
        if not os.path.isdir(self.path):
            return None
        aside = tempfile.mkdtemp(prefix='hop-local-', dir=os.path.join(self.base_dir, '.git'))
        for name in os.listdir(self.path):
            shutil.move(os.path.join(self.path, name), os.path.join(aside, name))
        os.rmdir(self.path)
        return aside

    def _put_local_files_back(self, aside):
        if aside is None:
            return
        for name in os.listdir(aside):
            target = os.path.join(self.path, name)
            if name in LOCAL_FILES and not os.path.exists(target):
                shutil.move(os.path.join(aside, name), target)
        shutil.rmtree(aside, ignore_errors=True)

    def _tracks_hop(self, ref) -> bool:
        return bool(self._git('ls-tree', '--name-only', ref, '--', '.hop', check=False))

    def _leave_tracked_hop(self) -> None:
        """A clone of before the migration (#92): its code branches still
        track .hop/, and moving them to the migrated ones would delete the
        files of .hop/ (the worktree of ho-state, then). The local ho-*
        branches are moved first to their migrated upstream when it is a
        fast-forward (the current one by a merge: its .hop/ files leave the
        working tree, the local files stay, being untracked); a current
        branch that cannot is left with .hop/ out of its index, the change
        the migration made on the origin."""
        out = self._git('for-each-ref', '--format=%(refname:short) %(upstream:short)',
                        'refs/heads/', check=False)
        current = self._git('symbolic-ref', '--quiet', '--short', 'HEAD', check=False)
        for line in out.splitlines():
            parts = line.split()
            if len(parts) != 2 or not parts[0].startswith('ho-') or parts[0] == BRANCH:
                continue
            branch, upstream = parts
            if not self._tracks_hop(branch) or self._sha(upstream) is None \
                    or self._tracks_hop(upstream):
                continue
            ancestor = subprocess.run(['git', 'merge-base', '--is-ancestor', branch, upstream],
                                      cwd=self.base_dir).returncode == 0
            if not ancestor:
                continue
            if branch == current:
                self._git('merge', '--quiet', '--ff-only', upstream, check=False)
            else:
                self._git('update-ref', f'refs/heads/{branch}', self._sha(upstream),
                          self._sha(branch), check=False)
        if current and self._tracks_hop('HEAD'):
            self._git('rm', '-r', '--cached', '--quiet', '--', '.hop', check=False)

    def setup(self) -> None:
        """Check out ho-state at .hop/, from the local branch or the origin's.

        The local files of .hop/ (local_config, backups/...) are kept; the
        rest of an old .hop/ (the files the code branches used to track) is
        replaced by the state.
        """
        if self.is_worktree():
            return
        if self.local_sha is None:
            if self.origin_sha is None:
                raise HopStateError(
                    f"No {BRANCH} branch, here or on the origin: the project has not "
                    f"been migrated to half-orm-dev 2.1 (half_orm dev migrate).")
            self._git('branch', '--quiet', '--track', BRANCH, f'{self.remote}/{BRANCH}')
        # A worktree left behind (a .hop/ removed by hand) is forgotten.
        self._git('worktree', 'prune')
        self._leave_tracked_hop()
        aside = self._move_local_files_aside()
        try:
            self._git('worktree', 'add', '--quiet', self.path, BRANCH)
        except HopStateError:
            if aside is not None and not os.path.exists(self.path):
                os.rename(aside, self.path)
            raise
        self._put_local_files_back(aside)

    # ── reading the origin ───────────────────────────────────────────────

    def refresh(self) -> None:
        """Bring .hop/ to origin/ho-state (after a fetch): what a command
        left there without publishing it is dropped. The local files stay."""
        target = self.origin_sha
        if target is None:
            return
        self._git('reset', '--quiet', '--hard', target, cwd=self.path)
        self._git('clean', '--quiet', '-fd', cwd=self.path)

    # ── publishing ───────────────────────────────────────────────────────

    def has_changes(self) -> bool:
        return bool(self._git('status', '--porcelain', cwd=self.path))

    def add_to(self, tx, message: str) -> Optional[str]:
        """Add to the transaction tx the commit of the changes in .hop/, on
        top of origin/ho-state. Returns the commit, None if nothing changed."""
        self._git('add', '--all', '.', cwd=self.path)
        tree = self._git('write-tree', cwd=self.path)
        parent = self.origin_sha or self.local_sha
        if parent and tree == self._git('rev-parse', f'{parent}^{{tree}}'):
            return None
        commit = tx.commit_tree(tree, parent, message)
        tx.update(BRANCH, commit)
        return commit

    def publish(self, message: str) -> Optional[str]:
        """Publish the changes in .hop/ as one commit on ho-state, in a
        transaction of their own. Refused: .hop/ is brought back to
        origin/ho-state, and the error raised."""
        from half_orm_dev.git_transaction import GitTransaction, GitTransactionError
        if not self.has_changes():
            return None
        tx = GitTransaction(self.base_dir)
        try:
            commit = self.add_to(tx, message)
            if commit:
                tx.publish()
        except GitTransactionError:
            self.refresh()
            raise
        return commit

    # ── creating ─────────────────────────────────────────────────────────

    def _directory_changes(self, tx) -> Dict[str, tuple]:
        "The files of .hop/ (but the local ones), as (mode, object) entries."
        files = {}
        for root, dirs, names in os.walk(self.path):
            rel_root = os.path.relpath(root, self.path)
            if rel_root == '.':
                dirs[:] = [d for d in dirs if d not in LOCAL_FILES and d != '.git']
                names = [n for n in names if n not in LOCAL_FILES and n != '.git']
            for name in names:
                full = os.path.join(root, name)
                rel = os.path.normpath(os.path.join(rel_root, name)).replace(os.sep, '/')
                if os.path.islink(full):
                    mode, obj = tx.blob(os.readlink(full))
                    files[rel] = ('120000', obj)
                else:
                    with open(full, 'rb') as file_:
                        files[rel] = tx.blob(file_.read())
        return files

    def create_from_directory(self, message: str) -> str:
        """Create ho-state on the origin from the files of .hop/ (a new
        project), then check it out at .hop/. Returns the commit."""
        from half_orm_dev.git_transaction import GitTransaction
        tx = GitTransaction(self.base_dir)
        changes = self.initial_changes(tx, self._directory_changes(tx))
        commit = tx.commit(None, message, changes)
        tx.create(BRANCH, commit)
        tx.publish()
        self.setup()
        return commit

    @staticmethod
    def initial_changes(tx, files: Dict[str, object]) -> Dict[str, tuple]:
        """The tree of a new ho-state: files ({path: content or (mode,
        object)}), plus the README and the .gitignore."""
        changes = {'README.md': tx.blob(README), '.gitignore': tx.blob(GITIGNORE)}
        for path, content in files.items():
            changes[path] = content if isinstance(content, tuple) else tx.blob(content)
        return changes


# The lines of the .gitignore of 2.0 for the local files of .hop/: /.hop/ covers them.
_OLD_HOP_LINE = re.compile(r'^/?\.hop/\S*$')


def code_commit_without_hop(tx, commit: str, message: str) -> str:
    """commit, or a commit on top of it without .hop/ and whose .gitignore
    ignores /.hop/, when it is of before the migration to 2.1 (#92): a
    branch made from an old tag (release hotfix) can then be checked out
    next to the worktree of ho-state. Built off the working tree."""
    tracked = tx.entries(commit, '.hop/')
    if not tracked:
        return commit
    old = tx.read(commit, '.gitignore') or ''
    lines = [line for line in old.splitlines() if not _OLD_HOP_LINE.match(line.strip())]
    lines += ['# The state of the project: the branch ho-state, checked out at .hop/', '/.hop/']
    changes = {path: None for path in tracked}
    changes['.gitignore'] = tx.blob('\n'.join(lines).lstrip('\n') + '\n')
    return tx.commit(commit, message, changes) or commit
