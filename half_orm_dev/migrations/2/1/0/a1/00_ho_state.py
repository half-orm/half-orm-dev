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
        tracked = tx.entries(base, '.hop/')
        gitignore = _gitignore(tx.read(base, '.gitignore'))
        if not tracked and tx.read(base, '.gitignore') == gitignore:
            continue
        changes = {path: None for path in tracked}
        changes['.gitignore'] = tx.blob(gitignore)
        new = tx.commit(base, "[HOP] .hop/ is the branch ho-state now (migration to 2.1)", changes)
        if new:
            tx.update(branch, new)

    current = tx._current_branch()
    tx.publish(end_on=current)
    print(f"  ✓ ho-state created; .hop/ removed from {len(tx.updates) - 1} branch(es)")
    state.setup()
    print("  ✓ .hop/ is now the worktree of ho-state")
    return {}
