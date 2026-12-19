"""
The project moved to another origin: set-git-origin (#101).

1. Checks, which change nothing: the new origin can be read, and holds
   nothing but what the project already has.
2. One atomic push to the new origin, its commit point: every ho-* branch
   and tag of the project, with the new git_origin on ho-state and the
   Homepage of pyproject.toml on ho-prod and the release branches. The
   commits are built off the working tree; nothing is written on the patch
   branches (#93). Never forced.
3. The old origin is told: its ho-state names the new one, and the other
   clones stop there with a message (OriginSync.sync_with_origin).
4. This clone follows.
"""

from __future__ import annotations

import io
import re
import subprocess

from configparser import ConfigParser
from typing import Dict, List, Optional

from half_orm_dev import hop_state
from half_orm_dev.config import _git_origin_to_https, _set_pyproject_homepage
from half_orm_dev.decorators import with_dynamic_branch_lock
from half_orm_dev.errors import HalfORMDevError, RepoError
from half_orm_dev.git_transaction import GitTransaction, GitTransactionError

HEADS, TAGS = 'refs/heads/', 'refs/tags/'
# The lock tags (HGit.acquire_branch_lock) belong to the origin, not to the project.
_LOCK_TAG = re.compile(r'^refs/tags/lock-.*-\d+$')


def _config_with_origin(config: str, url: str) -> str:
    "The text of .hop/config, with its git_origin set to url."
    parser = ConfigParser()
    parser.read_string(config)
    try:
        parser['halfORM']['git_origin'] = url
    except ValueError as e:  # a '%', which ConfigParser could not read again
        raise RepoError(f"'{url}' cannot be written in .hop/config: {e}") from e
    out = io.StringIO()
    parser.write(out)
    return out.getvalue()


class OriginChange:
    """Moves the project of a Repo to another origin."""

    def __init__(self, repo):
        self._repo = repo

    # ── reading ──────────────────────────────────────────────────────────

    def _remote_refs(self, remote: str) -> Dict[str, str]:
        "{ref: object} of the ho-* branches and the tags of remote (a name or a URL)."
        result = subprocess.run(
            ['git', 'ls-remote', '--', remote, f'{HEADS}ho-*', f'{TAGS}*'],
            cwd=self._repo.base_dir, capture_output=True, text=True)
        if result.returncode != 0:
            raise RepoError(result.stderr.strip())
        refs = {}
        for line in result.stdout.splitlines():
            obj, ref = line.split('\t', 1)
            if not ref.endswith('^{}') and not _LOCK_TAG.match(ref):
                refs[ref] = obj
        return refs

    def _known_refs(self) -> Dict[str, str]:
        "The same for the origin, as this clone knows it."
        git = self._repo.hgit.git_repo.git
        refs = {}
        for pattern, prefix in (('refs/remotes/origin/ho-*', HEADS), ('refs/remotes/origin/ho-*/**', HEADS),
                                (TAGS, TAGS)):
            for line in git.for_each_ref('--format=%(objectname) %(refname)', pattern).splitlines():
                obj, ref = line.split(' ', 1)
                name = ref[len('refs/remotes/origin/' if prefix == HEADS else TAGS):]
                if not _LOCK_TAG.match(ref):
                    refs[prefix + name] = obj
        return refs

    def _conflicts(self, tx, project: Dict[str, str], there: Dict[str, str]) -> List[str]:
        """What the new origin holds that the project does not have: pushing
        there would overwrite it, or mix two projects."""
        conflicts = []
        for ref, obj in sorted(there.items()):
            if ref.startswith(TAGS):
                if project.get(ref, obj) != obj:
                    conflicts.append(f"tag {ref[len(TAGS):]}: not the one of the project")
            elif ref in project:
                if not tx.is_ancestor(obj, project[ref]):
                    conflicts.append(
                        f"{ref[len(HEADS):]}: has commits that {ref[len(HEADS):]} "
                        f"of the project does not have")
            elif not any(tx.is_ancestor(obj, tip) for name, tip in project.items()
                         if name.startswith(HEADS)):
                conflicts.append(f"{ref[len(HEADS):]}: not a branch of the project")
        return conflicts

    # ── moving ───────────────────────────────────────────────────────────

    def move_to(self, url: str, without_old_origin: bool = False) -> dict:
        """
        Move the project to the repository at url.

        Args:
            url: the new origin.
            without_old_origin: the old one is gone: move what this clone
                fetched from it last, without a lock there nor telling it.

        Returns:
            {'homepage': the new one ('' if url gives none),
             'branches': those whose pyproject.toml changed,
             'pushed': the number of refs pushed to the new origin,
             'warnings': what could not be done after the move}

        Raises:
            RepoError: refused. Nothing was changed, here or on any origin.
        """
        if without_old_origin:
            self._repo.check_ready_to_change_origin()
            result = self._publish(url, self._known_refs())
        else:
            try:
                self._remote_refs('origin')
            except RepoError as e:
                raise RepoError(
                    f"Cannot reach the present origin, nothing was changed:\n  {e}\n"
                    f"If it is gone for good, --without-old-origin moves what this "
                    f"clone fetched from it last. What was pushed there since, by "
                    f"others, would be missing.") from e
            result = self._move_under_lock(url)

        # The lock is released on the old origin: the clone can leave it.
        try:
            self._repo.hgit.change_origin(url)
            self._repo.sync_with_origin()
        except Exception as e:  # pylint: disable=broad-except
            result['warnings'].append(
                f"The project has moved, but this clone could not follow: {e}\n"
                f"Run: git remote set-url origin {url} && git fetch --prune")
        return result

    @with_dynamic_branch_lock(lambda self, url: 'ho-prod', sync_hop=False)
    def _move_under_lock(self, url: str) -> dict:
        "Publish on the new origin, then tell the old one, under its ho-prod lock."
        result = self._publish(url, self._remote_refs('origin'))
        try:
            self._tell_old_origin(result['state'])
        except HalfORMDevError as e:
            result['warnings'].append(
                f"The old origin could not be told of the move: {e}\n"
                f"The other clones go on working with it until each one runs: "
                f"git remote set-url origin {url}")
        return result

    def _publish(self, url: str, project: Dict[str, str]) -> dict:
        "Steps 1 and 2. project: the refs to move."
        try:
            there = self._remote_refs(url)
        except RepoError as e:
            raise RepoError(
                f"Cannot read the new origin, nothing was changed:\n  {e}\n"
                f"The repository must exist (it can be empty) and you must have "
                f"access to it.") from e

        tx = GitTransaction(self._repo.base_dir, remote=url)
        conflicts = self._conflicts(tx, project, there)
        if conflicts:
            raise RepoError(
                "The new origin is not empty, and holds something else than this "
                "project. Nothing was changed:\n"
                + '\n'.join(f"  • {c}" for c in conflicts)
                + f"\nCheck the URL: {url}")

        state_ref = HEADS + hop_state.BRANCH
        missing = [ref for ref in (HEADS + 'ho-prod', state_ref) if ref not in project]
        if missing:
            raise RepoError(
                f"Nothing was changed: the present origin has no "
                f"{' nor '.join(ref[len(HEADS):] for ref in missing)}.")

        target = dict(project)
        message = f"[HOP] set git-origin to {url}"
        homepage = _git_origin_to_https(url)
        changed = []
        for ref in sorted(project):
            if ref != HEADS + 'ho-prod' and not ref.startswith(HEADS + 'ho-release/'):
                continue
            content = tx.read(project[ref], 'pyproject.toml')
            if content is None:
                continue
            commit = tx.commit(project[ref], message, {
                'pyproject.toml': tx.blob(_set_pyproject_homepage(content, homepage))})
            if commit:
                target[ref] = commit
                changed.append(ref[len(HEADS):])

        config = _config_with_origin(tx.read(project[state_ref], 'config'), url)
        target[state_ref] = tx.commit(
            project[state_ref], f"set-git-origin {url}",
            {'config': tx.blob(config)}) or project[state_ref]

        for ref, obj in target.items():
            if there.get(ref) != obj:
                tx.update(ref, obj, expected=there.get(ref))
        try:
            tx.publish(follow=False)
        except GitTransactionError as e:
            raise RepoError(f"The project was not moved: {e}") from e
        return {'homepage': homepage, 'branches': changed, 'pushed': len(tx.updates),
                'state': target[state_ref], 'warnings': []}

    def _tell_old_origin(self, state: str) -> None:
        "Step 3. Nothing to do when both URLs lead to the same repository."
        there: Optional[str] = self._remote_refs('origin').get(HEADS + hop_state.BRANCH)
        if there == state:
            return
        tx = GitTransaction(self._repo.base_dir)
        tx.update(hop_state.BRANCH, state, expected=there)
        tx.publish(follow=False)
