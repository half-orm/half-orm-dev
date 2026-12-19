"""
Put the staged patches of releases back to candidates (#97).

A staged patch is validated on top of the releases below it as they are at
its merge. When a release is opened below it (`release create --force-unstage`),
the staged patches of the higher releases go back to candidates, to be merged
again -- and validated again -- once the new release is in production. All of
it goes in the transaction of the command, published in one push:

- ho-release/X goes back to its commit just before its first staging: with
  the ordering rule of patch merge, ho-prod was only merged into it before,
  so that commit holds the current production. What reached its Patches/
  since, but for the directories of the patches put back (a patch detached
  or attached), is kept, in one more commit;
- each staged patch: ho-staged/<id> → ho-patch/<id>, candidate again in the
  release file;
- a patch branch of X (put back to candidate, or candidate already) that
  holds no commit of an un-staged patch is left as it is. One that holds
  such a commit (anchored after a staging, or a merge of the release branch
  that brought one in) is rebased: its own commits -- its first-parent
  line from its tip down to its tag ho-patch/<number>, set by patch create
  where the branch starts, without the merges -- are replayed one by one
  on the last commit of the reset release branch that the tag also holds
  (the reset point, or the tag itself if the branch starts before it). A conflict in generated code takes
  the side of the patch (`patch apply` regenerates it, `patch merge`
  requires it); a conflict in hand-written code publishes nothing;
- each branch rewritten or renamed is recorded in rewrites.toml (ho-state),
  so that the clones of its owner can follow.

Nothing is written, here or on the origin, before every branch is computed.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Dict, List

import tomllib

import tomli_w

from half_orm_dev.errors import HalfORMDevError
from half_orm_dev.git_transaction import CherryPickConflictError
from half_orm_dev.release_file import ReleaseFile

REWRITES = 'rewrites.toml'


class UnstageError(HalfORMDevError):
    """The staged patches cannot be put back to candidates. Nothing was
    changed."""


@dataclass
class BranchMove:
    "A patch branch of a release un-staged, before and after."
    patch_id: str
    version: str
    old_name: str
    old: str
    name: str
    new: str
    rebased: bool
    staged: bool


class Unstaging:
    """The staged patches of `releases` ({version: [patch_id, ...]}) put back
    to candidates, in the transaction tx (see the module)."""

    def __init__(self, repo, tx, releases: Dict[str, List[str]], command: str,
                 releases_dir,
                 closing: str = "They are merged again once the new release is in production."):
        self._repo = repo
        self._releases_dir = releases_dir
        self._tx = tx
        self._releases = releases
        self._command = command
        self._closing = closing
        self.moves: List[BranchMove] = []
        self.resets: Dict[str, tuple] = {}

    # ── computing ────────────────────────────────────────────────────────

    def apply(self) -> None:
        """Compute every branch, then add the ref updates to the transaction
        and write the release files and rewrites.toml in .hop/.

        Raises:
            UnstageError: a branch is missing, has local commits not on the
                origin, or conflicts in hand-written code. Nothing written.
        """
        for version, staged in self._releases.items():
            self._plan_release(version, staged)
        self._check_local_branches()
        self._add_updates()
        self._write_state()

    def _plan_release(self, version: str, staged: List[str]) -> None:
        tx = self._tx
        release_branch = f'ho-release/{version}'
        head = tx.remote_sha(release_branch)
        if head is None:
            raise UnstageError(f"{release_branch} is not on the origin.")
        tips, marks = {}, {}
        release_file = ReleaseFile(version, self._releases_dir)
        for patch_id in staged:
            tip = tx.remote_sha(f'ho-staged/{patch_id}')
            if tip is None:
                raise UnstageError(
                    f"ho-staged/{patch_id} is not on the origin: the staged patch "
                    f"{patch_id} of {version} cannot be put back to candidates.")
            tips[patch_id] = tip
            marks[patch_id] = staging_mark(
                tx, patch_id, tip, release_file.get_merge_commit(patch_id))
        reset = self._reset_point(release_branch, head, list(marks.values()))
        self.resets[version] = (head, self._keep_patches(version, head, reset, staged))

        branches = [(patch_id, f'ho-staged/{patch_id}', tips[patch_id], True)
                    for patch_id in staged]
        for patch_id in release_file.get_patches(status='candidate'):
            tip = tx.remote_sha(f'ho-patch/{patch_id}')
            if tip is not None:
                branches.append((patch_id, f'ho-patch/{patch_id}', tip, False))

        for patch_id, name, tip, is_staged in branches:
            others = [other for other, mark in marks.items()
                      if other != patch_id and tx.is_ancestor(mark, tip)]
            new = self._rebase(patch_id, name, tip, reset) if others else tip
            self.moves.append(BranchMove(
                patch_id=patch_id, version=version, old_name=name, old=tip,
                name=f'ho-patch/{patch_id}', new=new, rebased=bool(others),
                staged=is_staged))

    def _reset_point(self, release_branch: str, head: str, marks: List[str]) -> str:
        return reset_point(self._tx, release_branch, head, marks)

    def _keep_patches(self, version: str, head: str, reset: str, staged: List[str]) -> str:
        """The new head of the release branch: reset, with Patches/ as head
        has it, but for the directories of the patches put back to
        candidates (Patches/staged/<id>). What else reached Patches/ since
        the first staging stays: a patch detached (Patches/detached/<id>,
        how it is known to be detached) or attached (Patches/<id>)."""
        tx = self._tx
        dropped = tuple(f'Patches/staged/{patch_id}/' for patch_id in staged)
        kept = {path: entry for path, entry in tx.entries(head, 'Patches').items()
                if not path.startswith(dropped)}
        at_reset = tx.entries(reset, 'Patches')
        changes = {path: None for path in at_reset if path not in kept}
        changes.update({path: entry for path, entry in kept.items()
                        if at_reset.get(path) != entry})
        return tx.commit(
            reset, f"[HOP] Un-stage {', '.join(staged)} from %{version}: "
                   f"keep the detached and attached patches", changes) or reset

    def _rebase(self, patch_id: str, name: str, tip: str, onto: str) -> str:
        "The own commits of the branch replayed without the patches un-staged (see the module)."
        try:
            return rebase_own_commits(self._repo, self._tx, patch_id, name, tip, onto)
        except CherryPickConflictError as e:
            raise UnstageError(
                f"{name} cannot be rebased: it holds a commit of another patch "
                f"put back to candidates, and its commit {e.commit[:12]} conflicts "
                f"without it in: {', '.join(e.paths)}.\n"
                f"Nothing was changed. Its developer can take that dependency "
                f"out of {name}, or the patch it depends on can be kept staged "
                f"by not opening the release below it.") from e

    def _check_local_branches(self) -> None:
        """A branch rewritten or removed here must not hold local commits
        that are not on the origin: they would be lost."""
        tx = self._tx
        for move in self.moves:
            if not (move.rebased or move.staged):
                continue
            for name in {move.old_name, move.name}:
                local = tx.local_sha(name)
                # Behind the origin is fine: no commit of its own.
                if local is not None and not tx.is_ancestor(local, move.old):
                    raise UnstageError(
                        f"{name} has local commits that are not on the origin; "
                        f"it is rewritten by this command. Push them (git push) "
                        f"or set them aside, then run the command again.")

    # ── writing ──────────────────────────────────────────────────────────

    def _add_updates(self) -> None:
        tx = self._tx
        for version, (head, reset) in self.resets.items():
            tx.update(f'ho-release/{version}', reset, expected=head)
        for move in self.moves:
            if move.staged:
                tx.delete(move.old_name, expected=move.old)
                tx.create(move.name, move.new)
            elif move.rebased:
                tx.update(move.name, move.new, expected=move.old)

    def _write_state(self) -> None:
        for version, staged in self._releases.items():
            release_file = ReleaseFile(version, self._releases_dir)
            for patch_id in staged:
                release_file.move_to_candidate(patch_id)
        record_rewrites(
            self._repo.base_dir,
            [(m.name, m.old_name, m.old, m.new) for m in self.moves
             if not (m.old_name == m.name and m.old == m.new)],
            self._command)

    # ── reporting ────────────────────────────────────────────────────────

    def report(self) -> str:
        "What was done, for the developers concerned."
        lines = []
        for version, staged in self._releases.items():
            lines.append(f"Put back to candidates in {version}: {', '.join(staged)}")
        rebased = [m.name for m in self.moves if m.rebased]
        kept = [m.name for m in self.moves if not m.rebased]
        if rebased:
            lines.append(
                f"Rebased, without the patches put back to candidates: {', '.join(rebased)}\n"
                f"  Their clones follow at their next half_orm dev command that "
                f"changes the origin (or: git fetch, then git reset --keep "
                f"origin/<branch>); then `half_orm dev patch apply`, and commit "
                f"what it changes.")
        if kept:
            lines.append(f"Left as they were: {', '.join(kept)}")
        lines.append(self._closing)
        return '\n'.join(lines)



# ── shared with release attach-patch ─────────────────────────────────────

def own_commits(tx, patch_id: str, name: str, tip: str) -> List[str]:
    """The own commits of a patch branch, oldest first: its first-parent
    line from its tip down to its tag ho-patch/<number>, set by patch
    create on the commit the branch starts from, without the merges.

    Raises:
        UnstageError: the tag is missing, or the branch has no commit above it.
    """
    number = patch_id.split('-')[0]
    anchor = tx._sha(f'refs/tags/ho-patch/{number}')
    if anchor is None or not tx.is_ancestor(anchor, tip):
        raise UnstageError(
            f"{name}: its tag ho-patch/{number}, where the branch starts, is "
            f"missing: cannot tell its own commits.")
    own = tx._out('rev-list', '--first-parent', '--no-merges', '--reverse',
                  tip, f'^{anchor}').split()
    if not own:
        raise UnstageError(f"{name} has no commit of its own above its tag ho-patch/{number}.")
    return own


def reset_point(tx, release_branch: str, head: str, marks: List[str]) -> str:
    """The commit of the release branch (at head) just before the first of
    the stagings marked by marks (see staging_mark): the first parent of the
    oldest commit of its first-parent line that holds one of them -- M(P)^1
    for a patch merged with a merge commit (#99).

    Raises:
        UnstageError: the release branch holds none of them.
    """
    prod = tx.remote_sha('ho-prod')
    args = ['rev-list', '--first-parent', '--reverse', head]
    if prod:
        args.append(f'^{prod}')
    for commit in tx._out(*args).split():
        if any(tx.is_ancestor(mark, commit) for mark in marks):
            return tx._out('rev-parse', f'{commit}^1')
    raise UnstageError(
        f"{release_branch} holds none of its staged patches: cannot find "
        f"where it was before their staging.")


def staging_mark(tx, patch_id: str, tip: str, merge_commit) -> str:
    """The commit that tells whether a branch holds the staged patch at
    tip: holding the patch is holding it.

    Its merge commit M(P), recorded in the release file, when there is one
    whose second parent is tip: since #99, `patch merge` always makes one.
    Otherwise -- a patch staged by a fast-forward before #99, its merge
    commit being its own last commit -- its first own commit (see
    own_commits)."""
    if merge_commit:
        result = tx._run('rev-parse', '--verify', '--quiet', f'{merge_commit}^{{commit}}',
                         check=False)
        full = result.stdout.strip()
        if full:
            second = tx._run('rev-parse', '--verify', '--quiet', f'{full}^2',
                             check=False).stdout.strip()
            if second == tip:
                return full
    return own_commits(tx, patch_id, f'ho-staged/{patch_id}', tip)[0]


def resolve_generated(repo):
    """The resolve of GitTransaction.cherry_pick for a rebase: a conflict in
    a file the generator writes whole takes the side of the patch (`patch
    apply` regenerates it, `patch merge` requires it); anything else is the
    developers' code: give up."""
    package = f"{repo.name}/"

    def resolve(path, stages):
        generated = path.startswith(package) and (
            os.path.basename(path) in ('ho_baseclasses.py', 'ho_typeddicts.py')
            or path.endswith('/__init__.py'))
        if not generated:
            raise CherryPickConflictError('', [path])
        return stages.get(3) or stages.get(2)
    return resolve


def rebase_own_commits(repo, tx, patch_id: str, name: str, tip: str, onto: str) -> str:
    """The own commits of a patch branch replayed, without the merges, on
    the last commit of onto that its tag ho-patch/<number> also holds: free
    of what onto does not hold, and below the tag, so that the own commits
    of the result are still told by the tag.

    Raises:
        CherryPickConflictError: a conflict in hand-written code (its
            commit: the commit of the branch replayed).
        UnstageError: see own_commits.
    """
    own = own_commits(tx, patch_id, name, tip)
    anchor = tx._sha(f"refs/tags/ho-patch/{patch_id.split('-')[0]}")
    new = tx._out('merge-base', anchor, onto)
    resolve = resolve_generated(repo)
    for commit in own:
        try:
            new = tx.cherry_pick(commit, new, resolve)
        except CherryPickConflictError as e:
            raise CherryPickConflictError(commit, e.paths) from e
    return new


def merged_patches(tx, base_dir) -> List[tuple]:
    """[(patch_id, tip)] of the patches merged into a release: staged
    (ho-staged/<id> on the origin), or put back to candidates by an
    un-staging (the tip of ho-staged/<id> it recorded)."""
    found = []
    prefix = f'refs/remotes/{tx._remote}/ho-staged/'
    for line in tx._out('for-each-ref', '--format=%(refname) %(objectname)',
                        prefix).splitlines():
        ref, sha = line.split()
        found.append((ref[len(prefix):], sha))
    path = os.path.join(base_dir, '.hop', REWRITES)
    if os.path.exists(path):
        with open(path, 'rb') as file_:
            records = tomllib.load(file_)
        for record in records.values():
            source = record.get('from', '')
            if source.startswith('ho-staged/') and record.get('old'):
                found.append((source[len('ho-staged/'):], record['old']))
    return found


def record_rewrites(base_dir, moves: List[tuple], command: str) -> None:
    """Record in rewrites.toml (.hop/) each branch rewritten or renamed,
    [(name, from, old, new)], for the clones of its owner to follow."""
    path = os.path.join(base_dir, '.hop', REWRITES)
    records = {}
    if os.path.exists(path):
        with open(path, 'rb') as file_:
            records = tomllib.load(file_)
    when = datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
    for name, source, old, new in moves:
        records[name] = {'from': source, 'old': old, 'new': new, 'by': command, 'when': when}
    with open(path, 'wb') as file_:
        tomli_w.dump(records, file_)


# ── the owners' clones (#97, step 3) ─────────────────────────────────────

def follow_rewrites(repo) -> tuple:
    """The local patch branches rewritten or renamed on the origin by an
    un-staging follow it: run by sync_with_origin, right after the fetch.

    For each record of rewrites.toml (origin/ho-state) whose branch is on
    the origin and still descends from the commit recorded, each local
    branch of that patch (ho-patch/<id>, and ho-staged/<id> it was renamed
    from):

    - with no commit of its own (at the old commit, or behind it): moved to
      the origin's;
    - with commits of its own since the old commit: they are replayed on the
      origin's (without merges); a conflict leaves the branch as it is, and
      is a problem to report;
    - anything else (already following, or unrelated): left alone.

    A branch checked out is moved with `git reset --keep`, which keeps the
    uncommitted changes or refuses. ho-staged/<id> is replaced by
    ho-patch/<id>.

    Returns:
        (handled, messages, problems): the branches dealt with (whatever
        their sync status was), what to tell, what refuses the command.
    """
    from half_orm_dev.git_transaction import GitTransactionError
    tx = repo.transaction()
    try:
        text = tx._out('show', f'{tx._remote}/ho-state:{REWRITES}')
    except GitTransactionError:
        return set(), [], []
    records = tomllib.loads(text) if text else {}
    git = repo.hgit._HGit__git_repo.git
    current = repo.hgit.branch
    handled, messages, problems = set(), [], []
    for name, record in sorted(records.items()):
        origin = tx.remote_sha(name)
        new, old = record.get('new'), record.get('old')
        if not origin or not new or not old or not tx.is_ancestor(new, origin):
            continue  # the branch has moved on since: the record is history
        for local_name in dict.fromkeys((record.get('from', name), name)):
            local = tx.local_sha(local_name)
            if local is None:
                continue
            renamed = local_name != name
            if local == origin and not renamed:
                continue
            if tx.is_ancestor(local, old) or tx.is_ancestor(local, origin):
                target, replayed = origin, 0
            elif tx.is_ancestor(old, local):
                own = tx._out('rev-list', '--first-parent', '--no-merges',
                              '--reverse', local, f'^{old}').split()
                target = origin
                try:
                    for commit in own:
                        target = tx.cherry_pick(commit, target)
                except CherryPickConflictError as e:
                    handled.add(local_name)
                    problems.append(
                        f"{local_name}: {name} was rebased on the origin by "
                        f"`{record.get('by', 'an un-staging')}`, and your commits "
                        f"conflict with it in: {', '.join(e.paths)}. They are kept "
                        f"on {local_name}. To follow it:\n"
                        f"      git checkout {local_name} && "
                        f"git rebase --onto origin/{name} {old[:12]}")
                    continue
                replayed = len(own)
            else:
                continue  # unrelated to the rewrite: the usual checks apply
            handled.update((local_name, name))
            if local_name == current:
                git.reset('--keep', target)
            else:
                git.update_ref(f'refs/heads/{local_name}', target, local)
            if renamed:
                if local_name == current:
                    git.checkout('-B', name)
                elif name != current:
                    git.branch('-f', name, target)
                git.branch('-D', local_name)
                git.branch(f'--set-upstream-to=origin/{name}', name)
                current = repo.hgit.branch
            by = record.get('by', 'an un-staging')
            if old == new:
                messages.append(f"{local_name} is now {name}: put back to candidates by `{by}`.")
                continue
            what = f"{local_name} is now {name}" if renamed else name
            extra = f", {replayed} commit(s) of yours replayed on it" if replayed else ""
            messages.append(
                f"{what}: rebased by `{by}` without the patches put back to "
                f"candidates{extra}. Run `half_orm dev patch apply` on it.")
    return handled, messages, problems
