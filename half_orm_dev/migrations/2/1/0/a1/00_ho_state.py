"""
Migration 2.1.0a1 — the state of the project in ho-state, checked out at .hop/ (#88, #92)

Before 2.1, every branch tracked .hop/ (config, releases/, model/), and
every command copied it to every active branch. Since 2.1, .hop/ is the
worktree of the orphan branch ho-state; the code branches ignore it.

In one atomic push:
- ho-state is created from the .hop/ of ho-prod (the reference copy of the
  release files), with a README and a .gitignore for the local files;
- every branch that still tracks .hop/ (ho-prod, ho-release/*, ho-patch/*,
  ho-staged/*, ho-detached/*) gets a commit that removes it and ignores
  /.hop/.
Then, in this clone, .hop/ becomes the worktree of ho-state (the local
files of .hop/ are kept).

In a clone of a repository already migrated (ho-state on the origin),
only the worktree is set up.
"""

import re

from half_orm_dev.hop_state import BRANCH, HopState

PREFIXES = ('ho-prod', 'ho-release/', 'ho-patch/', 'ho-staged/', 'ho-detached/')
IGNORE_LINE = '/.hop/'
# The lines of the .gitignore of 2.0 for the local files of .hop/: /.hop/ covers them.
OLD_HOP_LINE = re.compile(r'^/?\.hop/\S*$')


def get_description():
    return "the state of the project (.hop/) in the branch ho-state, checked out at .hop/ (#92)"


def _gitignore(content):
    "content of a .gitignore, with /.hop/ instead of the lines for files of .hop/."
    lines = [line for line in (content or '').splitlines() if not OLD_HOP_LINE.match(line.strip())]
    lines += ['# The state of the project: the branch ho-state, checked out at .hop/', IGNORE_LINE]
    return '\n'.join(lines).lstrip('\n') + '\n'


MESSAGE = "[HOP] .hop/ is the branch ho-state now (migration to 2.1)"


def _changes(tx, commit):
    "What removes .hop/ from commit and ignores it: {path: entry or None}."
    tracked = tx.entries(commit, '.hop/')
    gitignore = _gitignore(tx.read(commit, '.gitignore'))
    if not tracked and tx.read(commit, '.gitignore') == gitignore:
        return {}
    changes = {path: None for path in tracked}
    changes['.gitignore'] = tx.blob(gitignore)
    return changes


def _is_ancestor(tx, ancestor, descendant):
    return tx._run('merge-base', '--is-ancestor', ancestor, descendant, check=False).returncode == 0


def _keep_local_commits(tx, local, current):
    """The local branches that had commits of their own (not pushed, or no
    origin at all) get them back, without .hop/.

    publish() moved each local branch it migrated to its origin; one that was
    ahead would lose its commits. It becomes instead a merge of what it was,
    without .hop/, and of the migrated origin: the next push is a fast
    forward. A local branch with no origin gets the commit that removes .hop/.

    Returns: the branches given back their commits.
    """
    kept = []
    for branch, before in sorted(local.items()):
        origin = tx.remote_sha(branch)
        if origin is not None and _is_ancestor(tx, before, origin):
            continue  # nothing of its own: it is its migrated origin
        changes = _changes(tx, before)
        if origin is None or _is_ancestor(tx, origin, before):
            # No origin, or one the migration left as it was: only .hop/ to remove.
            new = tx.commit(before, MESSAGE, changes) if changes else None
        else:
            cleaned = tx.commit(before, MESSAGE, changes) if changes else None
            tree = tx._out('rev-parse', f'{cleaned or before}^{{tree}}')
            new = tx.commit_tree(
                tree, before,
                f"[HOP] Merge origin/{branch} migrated to 2.1 (the commits not pushed are kept)",
                origin)
        if new is None:
            continue
        if branch == current:
            # HEAD leaves the branch, so that checking it out again moves the
            # working tree to its new commit.
            tx._run('checkout', '--quiet', '--detach')
        tx._run('update-ref', f'refs/heads/{branch}', new)
        kept.append(branch)
    return kept


def migrate(repo):
    state = HopState(repo.base_dir)
    if state.origin_sha is not None:
        # Already migrated, from another clone: this one gets the worktree.
        state.setup()
        print("  ✓ .hop/ is now the worktree of ho-state")
        return {}

    tx = repo.transaction()
    branches = [name.split('/', 1)[1] for name in
                tx._out('for-each-ref', '--format=%(refname:short)', 'refs/remotes/origin/').splitlines()
                if name.startswith('origin/') and name.split('/', 1)[1].startswith(PREFIXES)]

    prod = tx.remote_sha('ho-prod')
    state_files = {path[len('.hop/'):]: entry
                   for path, entry in tx.entries(prod, '.hop/').items()}
    state_commit = tx.commit(
        None, "[HOP] The state of the project, from the .hop/ of ho-prod (migration to 2.1)",
        HopState.initial_changes(tx, state_files))
    tx.create(BRANCH, state_commit)

    for branch in sorted(branches):
        base = tx.remote_sha(branch)
        new = tx.commit(base, MESSAGE, _changes(tx, base))
        if new:
            tx.update(branch, new)

    # The local branches, before the push: a patch branch often has commits
    # not pushed yet, which the local refs must keep.
    local = {name: tx.local_sha(name) for name in
             tx._out('for-each-ref', '--format=%(refname:short)', 'refs/heads/').splitlines()
             if name.startswith(PREFIXES)}

    current = tx._current_branch()
    tx.publish(end_on=current)
    print(f"  ✓ ho-state created; .hop/ removed from {len(tx.updates) - 1} branch(es)")
    kept = _keep_local_commits(tx, local, current)
    if current in kept:
        tx._run('checkout', '--quiet', current)
    for branch in kept:
        print(f"  ✓ {branch}: its commits not pushed are kept, without .hop/")
    state.setup()
    print("  ✓ .hop/ is now the worktree of ho-state")
    return {}
