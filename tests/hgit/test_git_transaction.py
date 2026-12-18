"""
GitTransaction (#87), on real repositories: a bare origin and two clones.

Commits are built without touching the working tree nor the index; the ref
updates are published in one atomic push with a lease on every ref; the
local refs follow only once the origin has everything.
"""

import subprocess

import pytest

from half_orm_dev import git_transaction
from half_orm_dev.git_transaction import (
    CherryPickConflictError, GitTooOldError, GitTransaction, GitTransactionError, LocalUpdateError, PushRefusedError)


def _git(cwd, *args):
    return subprocess.run(
        ['git', *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout.strip()


def _sha(cwd, ref):
    result = subprocess.run(['git', 'rev-parse', '--verify', '--quiet', ref],
                            cwd=cwd, capture_output=True, text=True)
    return result.stdout.strip() or None


@pytest.fixture
def two_clones(tmp_path):
    """A bare origin with `main` and `other` (one file each), and two clones."""
    origin = tmp_path / 'origin.git'
    _git(tmp_path, 'init', '-q', '--bare', '-b', 'main', str(origin))
    clones = {}
    for name in ('a', 'b'):
        _git(tmp_path, 'clone', '-q', str(origin), name)
        clone = tmp_path / name
        for key, value in (('user.email', 'test@example.com'), ('user.name', 'Test'),
                           ('commit.gpgsign', 'false'), ('tag.gpgsign', 'false')):
            _git(clone, 'config', key, value)
        clones[name] = clone
    a = clones['a']
    (a / 'README').write_text('readme\n')
    _git(a, 'add', 'README')
    _git(a, 'commit', '-q', '-m', 'init')
    _git(a, 'push', '-q', 'origin', 'HEAD:main')
    _git(a, 'branch', 'other')
    _git(a, 'push', '-q', '-u', 'origin', 'other')
    _git(a, 'branch', '--set-upstream-to=origin/main', 'main')
    _git(clones['b'], 'fetch', '-q')
    _git(clones['b'], 'checkout', '-q', 'main')
    return origin, clones


def test_commits_are_built_without_touching_the_working_tree(two_clones):
    _, clones = two_clones
    a = clones['a']
    (a / 'README').write_text('changed, not staged\n')
    (a / 'staged').write_text('staged\n')
    _git(a, 'add', 'staged')
    (a / 'untracked').write_text('untracked\n')
    status = _git(a, 'status', '--porcelain')
    head = _sha(a, 'HEAD')

    tx = GitTransaction(a)
    new = tx.commit(head, 'add a file', {'.hop/new.txt': tx.blob('new\n')})

    assert _git(a, 'status', '--porcelain') == status
    assert _sha(a, 'HEAD') == head
    assert _git(a, 'show', f'{new}:.hop/new.txt') == 'new'
    assert _git(a, 'show', f'{new}:README') == 'readme'
    assert _sha(a, f'{new}^') == head


def test_a_commit_that_changes_nothing_is_none(two_clones):
    _, clones = two_clones
    tx = GitTransaction(clones['a'])
    head = _sha(clones['a'], 'HEAD')
    readme = tx.entries(head)['README']
    assert tx.commit(head, 'nothing', {'README': readme}) is None


def test_a_path_is_removed_with_none(two_clones):
    _, clones = two_clones
    tx = GitTransaction(clones['a'])
    new = tx.commit(_sha(clones['a'], 'HEAD'), 'rm', {'README': None})
    assert tx.entries(new) == {}


def test_publish_pushes_everything_and_the_local_refs_follow(two_clones):
    origin, clones = two_clones
    a = clones['a']
    tx = GitTransaction(a)
    main = tx.local_sha('main')
    new_main = tx.commit(main, 'release file', {'.hop/r.toml': tx.blob('[patches]\n')})
    new_other = tx.commit(tx.local_sha('other'), 'sync', {'.hop/r.toml': tx.blob('[patches]\n')})
    tx.update('main', new_main)
    tx.update('other', new_other)
    tx.create('ho-release/1.0.0', new_main)
    tx.publish(end_on='ho-release/1.0.0')

    for branch, sha in (('main', new_main), ('other', new_other), ('ho-release/1.0.0', new_main)):
        assert _sha(origin, f'refs/heads/{branch}') == sha
        assert _sha(a, f'refs/heads/{branch}') == sha
        assert _sha(a, f'refs/remotes/origin/{branch}') == sha
    assert _git(a, 'symbolic-ref', '--short', 'HEAD') == 'ho-release/1.0.0'
    assert _git(a, 'status', '--porcelain') == ''
    assert (a / '.hop' / 'r.toml').read_text() == '[patches]\n'
    assert _git(a, 'rev-parse', '--abbrev-ref', 'ho-release/1.0.0@{upstream}') == 'origin/ho-release/1.0.0'


def test_the_branch_checked_out_moves_with_its_working_tree(two_clones):
    _, clones = two_clones
    a = clones['a']
    tx = GitTransaction(a)
    new_main = tx.commit(tx.local_sha('main'), 'file', {'f': tx.blob('f\n')})
    tx.update('main', new_main)
    tx.publish()
    assert _git(a, 'symbolic-ref', '--short', 'HEAD') == 'main'
    assert _git(a, 'status', '--porcelain') == ''
    assert (a / 'f').read_text() == 'f\n'


def test_a_lease_that_fails_publishes_nothing(two_clones):
    """Someone pushed `other` between the fetch and the push."""
    origin, clones = two_clones
    a, b = clones['a'], clones['b']
    origin_before = {ref: _sha(origin, ref) for ref in ('refs/heads/main', 'refs/heads/other')}
    tx = GitTransaction(a)
    new_main = tx.commit(tx.local_sha('main'), 'm', {'m': tx.blob('m\n')})
    new_other = tx.commit(tx.local_sha('other'), 'o', {'o': tx.blob('o\n')})
    tx.update('main', new_main)
    tx.update('other', new_other)
    tx.create('ho-release/1.0.0', new_main)

    _git(b, 'checkout', '-q', 'other')
    _git(b, 'commit', '-q', '--allow-empty', '-m', 'meanwhile')
    _git(b, 'push', '-q', 'origin', 'other')
    pushed_by_b = _sha(b, 'HEAD')
    local_before = {ref: _sha(a, ref) for ref in ('refs/heads/main', 'refs/heads/other')}

    with pytest.raises(PushRefusedError) as refused:
        tx.publish(end_on='ho-release/1.0.0')
    assert refused.value.stale
    assert 'someone pushed' in str(refused.value)
    assert _sha(origin, 'refs/heads/main') == origin_before['refs/heads/main']
    assert _sha(origin, 'refs/heads/other') == pushed_by_b
    assert _sha(origin, 'refs/heads/ho-release/1.0.0') is None
    assert {ref: _sha(a, ref) for ref in local_before} == local_before
    assert _sha(a, 'refs/heads/ho-release/1.0.0') is None
    assert _git(a, 'symbolic-ref', '--short', 'HEAD') == 'main'


def test_a_branch_to_create_that_exists_publishes_nothing(two_clones):
    origin, clones = two_clones
    a, b = clones['a'], clones['b']
    tx = GitTransaction(a)
    new_main = tx.commit(tx.local_sha('main'), 'm', {'m': tx.blob('m\n')})
    tx.update('main', new_main)
    tx.create('ho-release/1.0.0', new_main)
    _git(b, 'push', '-q', 'origin', 'main:refs/heads/ho-release/1.0.0')

    with pytest.raises(PushRefusedError) as refused:
        tx.publish()
    assert refused.value.stale
    assert _sha(origin, 'refs/heads/main') != new_main


def test_a_hook_refusing_one_ref_publishes_nothing(two_clones):
    origin, clones = two_clones
    a = clones['a']
    hook = origin / 'hooks' / 'pre-receive'
    hook.write_text('#!/bin/sh\nwhile read old new ref; do\n'
                    '  [ "$ref" = refs/heads/other ] && { echo "other is protected" >&2; exit 1; }\n'
                    'done\nexit 0\n')
    hook.chmod(0o755)
    before = {ref: _sha(origin, ref) for ref in ('refs/heads/main', 'refs/heads/other')}
    tx = GitTransaction(a)
    tx.update('main', tx.commit(tx.local_sha('main'), 'm', {'m': tx.blob('m\n')}))
    tx.update('other', tx.commit(tx.local_sha('other'), 'o', {'o': tx.blob('o\n')}))

    with pytest.raises(PushRefusedError) as refused:
        tx.publish()
    assert not refused.value.stale
    assert {ref: _sha(origin, ref) for ref in before} == before
    assert _sha(a, 'refs/heads/main') == before['refs/heads/main']


def test_a_crash_after_the_push_leaves_the_clone_only_behind(two_clones, monkeypatch):
    """The local update never ran: a fetch and a fast-forward catch up."""
    origin, clones = two_clones
    a = clones['a']
    tx = GitTransaction(a)
    new_main = tx.commit(tx.local_sha('main'), 'm', {'m': tx.blob('m\n')})
    tx.update('main', new_main)
    real_run = tx._run

    def crash_after_push(*args, **kwargs):
        if args and args[0] == 'update-ref':
            raise KeyboardInterrupt
        return real_run(*args, **kwargs)
    monkeypatch.setattr(tx, '_run', crash_after_push)
    with pytest.raises(KeyboardInterrupt):
        tx.publish()

    assert _sha(origin, 'refs/heads/main') == new_main
    _git(a, 'checkout', '-q', 'main')  # the next command starts on its branch
    _git(a, 'pull', '-q', '--ff-only')
    assert _sha(a, 'refs/heads/main') == new_main
    assert _git(a, 'status', '--porcelain') == ''


def test_delete_removes_the_branch_on_both_sides(two_clones):
    origin, clones = two_clones
    a = clones['a']
    tx = GitTransaction(a)
    tx.delete('other')
    tx.publish()
    assert _sha(origin, 'refs/heads/other') is None
    assert _sha(a, 'refs/heads/other') is None
    assert _sha(a, 'refs/remotes/origin/other') is None


def test_before_push_can_refuse(two_clones):
    origin, clones = two_clones
    a = clones['a']

    def refuse():
        raise RuntimeError('mirror')
    tx = GitTransaction(a, before_push=refuse)
    tx.update('main', tx.commit(tx.local_sha('main'), 'm', {'m': tx.blob('m\n')}))
    before = _sha(origin, 'refs/heads/main')
    with pytest.raises(RuntimeError):
        tx.publish()
    assert _sha(origin, 'refs/heads/main') == before


def test_the_commits_are_signed_when_git_commit_would_sign_them(two_clones, monkeypatch):
    _, clones = two_clones
    a = clones['a']
    for key in ('GIT_CONFIG_COUNT', 'GIT_CONFIG_KEY_0', 'GIT_CONFIG_VALUE_0'):
        monkeypatch.delenv(key, raising=False)  # tests/conftest.py turns signing off
    _git(a, 'config', 'commit.gpgsign', 'true')
    _git(a, 'config', 'gpg.program', 'false')  # signing fails: proves it is tried
    tx = GitTransaction(a)
    with pytest.raises(git_transaction.GitTransactionError, match='commit-tree'):
        tx.commit(tx.local_sha('main'), 'm', {'m': tx.blob('m\n')})


def test_an_old_git_is_refused(monkeypatch):
    monkeypatch.setattr(git_transaction, 'git_version', lambda: (2, 37, 1))
    with pytest.raises(GitTooOldError, match='2.38'):
        git_transaction.check_git_version()


def test_the_version_of_git_is_read():
    class Out:
        stdout = 'git version 2.39.5 (Apple Git-154)\n'
    assert git_transaction.git_version(lambda *a, **k: Out()) == (2, 39, 5)


# ── tags (#94) ───────────────────────────────────────────────────────────

def test_a_tag_is_published_with_the_branches(two_clones):
    origin, clones = two_clones
    a = clones['a']
    tx = GitTransaction(str(a))
    main = tx.local_sha('main')
    _git(a, 'tag', '-a', '-m', 'Patch 7 reserved', 'ho-patch/7', main)
    tag = _sha(a, 'refs/tags/ho-patch/7')
    tx.create_tag('ho-patch/7', tag)
    tx.create('ho-patch/7-x', tx.commit(main, 'patch', {'P/README': tx.blob('x\n')}))
    tx.publish()
    assert _sha(origin, 'refs/tags/ho-patch/7') == tag
    assert _sha(origin, 'refs/heads/ho-patch/7-x') is not None
    assert _sha(a, 'refs/tags/ho-patch/7') == tag
    # No remote-tracking ref, no upstream for a tag.
    assert _sha(a, 'refs/remotes/origin/ho-patch/7') is None


def test_a_tag_taken_by_another_clone_publishes_nothing(two_clones):
    """The tag is the reservation of a number: the second clone to take it
    publishes nothing at all, not even its branch."""
    origin, clones = two_clones
    a, b = clones['a'], clones['b']
    _git(b, 'tag', '-a', '-m', 'taken', 'ho-patch/7')
    _git(b, 'push', '-q', 'origin', 'ho-patch/7')

    tx = GitTransaction(str(a))
    main = tx.local_sha('main')
    _git(a, 'tag', '-a', '-m', 'mine', 'ho-patch/7', main)
    tx.create_tag('ho-patch/7', _sha(a, 'refs/tags/ho-patch/7'))
    tx.create('ho-patch/7-x', tx.commit(main, 'patch', {'P/README': tx.blob('x\n')}))
    with pytest.raises(PushRefusedError) as refused:
        tx.publish()
    assert any(ref == 'refs/tags/ho-patch/7' for ref, _ in refused.value.refused)
    assert _sha(origin, 'refs/heads/ho-patch/7-x') is None
    assert _sha(a, 'refs/heads/ho-patch/7-x') is None



# ── after the push (the clone could not follow) ──────────────────────────

def test_a_local_failure_after_the_push_is_no_transaction_error(two_clones):
    """The origin has everything: the error must not be taken for a
    refusal (GitTransactionError: nothing published, roll back)."""
    origin, clones = two_clones
    a = clones['a']
    _git(a, 'checkout', '-q', 'main')
    tx = GitTransaction(str(a))
    main = tx.local_sha('main')
    new = tx.commit(main, 'next', {'N': tx.blob('n\n')})
    tx.update('main', new)
    (a / '.git' / 'refs' / 'heads' / 'main.lock').write_text('')  # update-ref fails
    with pytest.raises(LocalUpdateError) as failed:
        tx.publish(end_on='main')
    assert not isinstance(failed.value, GitTransactionError)
    assert 'Published on the origin' in str(failed.value)
    assert _sha(origin, 'refs/heads/main') == new
    # The clone is as it was: on main, behind the origin.
    assert _git(a, 'symbolic-ref', '--short', 'HEAD') == 'main'
    assert _sha(a, 'main') == main


# ── cherry_pick (#97) ────────────────────────────────────────────────────

def _cherry_setup(two_clones):
    """main: README. base: + F=a. side (from base): G added by 'Someone',
    then F=c. onto (from main): F=b."""
    _, clones = two_clones
    a = clones['a']
    tx = GitTransaction(str(a))
    main = tx.local_sha('main')
    base = tx.commit(main, 'base', {'F': tx.blob('a\n')})
    g = tx.commit_tree(tx._tree_with(base, {'G': tx.blob('g\n')}), base, 'add G', env={
        'GIT_AUTHOR_NAME': 'Someone', 'GIT_AUTHOR_EMAIL': 'someone@example.org',
        'GIT_AUTHOR_DATE': '1700000000 +0100'})
    f = tx.commit(g, 'F is c', {'F': tx.blob('c\n')})
    onto = tx.commit(main, 'F is b', {'F': tx.blob('b\n')})
    return a, tx, g, f, onto


def test_cherry_pick_replays_a_commit_and_keeps_its_author(two_clones):
    a, tx, g, _, onto = _cherry_setup(two_clones)
    new = tx.cherry_pick(g, onto)
    assert _git(a, 'rev-parse', f'{new}^') == onto
    assert _git(a, 'show', f'{new}:G') == 'g'
    assert _git(a, 'show', f'{new}:F') == 'b'
    assert _git(a, 'log', '-1', '--format=%an <%ae> %ad %s', '--date=raw', new) == \
        'Someone <someone@example.org> 1700000000 +0100 add G'
    # The working tree and the index are untouched.
    assert _git(a, 'status', '--porcelain') == ''


def test_cherry_pick_of_a_change_already_there_gives_onto(two_clones):
    a, tx, g, _, onto = _cherry_setup(two_clones)
    once = tx.cherry_pick(g, onto)
    assert tx.cherry_pick(g, once) == once


def test_cherry_pick_conflict_without_resolve_raises(two_clones):
    a, tx, _, f, onto = _cherry_setup(two_clones)
    with pytest.raises(CherryPickConflictError) as conflict:
        tx.cherry_pick(f, onto)
    assert conflict.value.paths == ['F']
    assert isinstance(conflict.value, GitTransactionError)


def test_cherry_pick_conflict_is_resolved(two_clones):
    a, tx, _, f, onto = _cherry_setup(two_clones)
    seen = {}

    def resolve(path, stages):
        seen[path] = sorted(stages)
        return stages[3]  # the side of the commit replayed

    new = tx.cherry_pick(f, onto, resolve)
    assert seen == {'F': [1, 2, 3]}
    assert _git(a, 'show', f'{new}:F') == 'c'
    assert _git(a, 'rev-parse', f'{new}^') == onto
