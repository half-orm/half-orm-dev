"""
HopState (#92): .hop/ is the worktree of the orphan branch ho-state.
Real repositories: a bare origin with ho-prod and ho-state, two clones.
"""

import os
import subprocess

import pytest

from half_orm_dev.git_transaction import GitTransaction, PushRefusedError
from half_orm_dev.hop_state import BRANCH, HopState, HopStateError


def _git(cwd, *args, check=True):
    result = subprocess.run(['git', *args], cwd=cwd, capture_output=True, text=True)
    if check and result.returncode:
        raise AssertionError(result.stderr)
    return result.stdout.strip()


def _clone(tmp_path, origin, name):
    _git(tmp_path, 'clone', '-q', str(origin), name)
    clone = tmp_path / name
    for key, value in (('user.email', 't@example.com'), ('user.name', 'T'),
                       ('commit.gpgsign', 'false')):
        _git(clone, 'config', key, value)
    return clone


@pytest.fixture
def origin(tmp_path):
    """A bare origin: ho-prod (code, .hop/ ignored) and ho-state (the state)."""
    origin = tmp_path / 'origin.git'
    _git(tmp_path, 'init', '-q', '--bare', '-b', 'ho-prod', str(origin))
    seed = _clone(tmp_path, origin, 'seed')
    (seed / '.gitignore').write_text('/.hop/\n')
    (seed / 'code.py').write_text('x = 1\n')
    _git(seed, 'add', '.')
    _git(seed, 'commit', '-q', '-m', 'code')
    _git(seed, 'push', '-q', 'origin', 'HEAD:ho-prod')
    tx = GitTransaction(seed)
    state = tx.commit(None, 'state', HopState.initial_changes(tx, {
        'config': '[halfORM]\nhop_version = 2.1.0-a1\n',
        'releases/0.1.0-patches.toml': '[patches]\n'}))
    tx.create(BRANCH, state)
    tx.publish()
    return origin


@pytest.fixture
def clone(tmp_path, origin):
    a = _clone(tmp_path, origin, 'a')
    HopState(a).setup()
    return a


def test_setup_checks_out_ho_state_at_hop(clone):
    state = HopState(clone)
    assert state.is_worktree()
    assert (clone / '.hop' / 'releases' / '0.1.0-patches.toml').read_text() == '[patches]\n'
    assert (clone / '.hop' / 'config').exists()
    assert _git(clone, 'status', '--porcelain') == ''


def test_git_refuses_to_switch_to_ho_state(clone):
    result = subprocess.run(['git', 'switch', BRANCH], cwd=clone, capture_output=True, text=True)
    assert result.returncode != 0
    assert '.hop' in result.stderr


def test_setup_keeps_the_local_files_and_replaces_the_rest(tmp_path, origin):
    b = _clone(tmp_path, origin, 'b')
    hop = b / '.hop'
    (hop / 'backups').mkdir(parents=True)
    (hop / 'backups' / 'dump.sql').write_text('dump\n')
    (hop / 'local_config').write_text('[local]\n')
    (hop / 'releases').mkdir()
    (hop / 'releases' / 'old.txt').write_text('left by 2.0\n')

    HopState(b).setup()

    assert HopState(b).is_worktree()
    assert (hop / 'backups' / 'dump.sql').read_text() == 'dump\n'
    assert (hop / 'local_config').read_text() == '[local]\n'
    assert not (hop / 'releases' / 'old.txt').exists()
    assert _git(hop, 'status', '--porcelain') == ''


def test_setup_without_ho_state_says_to_migrate(tmp_path):
    origin = tmp_path / 'empty.git'
    _git(tmp_path, 'init', '-q', '--bare', str(origin))
    c = _clone(tmp_path, origin, 'c')
    with pytest.raises(HopStateError, match='migrate'):
        HopState(c).setup()


def test_setup_again_after_hop_was_removed(clone):
    import shutil
    shutil.rmtree(clone / '.hop')
    HopState(clone).setup()
    assert HopState(clone).is_worktree()


def test_publish_commits_the_changes_on_ho_state(clone, origin):
    (clone / '.hop' / 'releases' / '0.2.0-patches.toml').write_text('[patches]\n')
    (clone / '.hop' / 'releases' / '0.1.0-patches.toml').unlink()
    state = HopState(clone)

    commit = state.publish('release create 0.2.0')

    assert _git(origin, 'rev-parse', f'refs/heads/{BRANCH}') == commit
    assert _git(origin, 'log', '-1', '--format=%s', BRANCH) == 'release create 0.2.0'
    assert _git(origin, 'ls-tree', '--name-only', '-r', BRANCH, 'releases') == \
        'releases/0.2.0-patches.toml'
    assert not state.has_changes()
    assert _git(clone / '.hop', 'rev-parse', 'HEAD') == commit


def test_nothing_to_publish(clone, origin):
    before = _git(origin, 'rev-parse', BRANCH)
    assert HopState(clone).publish('nothing') is None
    assert _git(origin, 'rev-parse', BRANCH) == before


def test_local_files_are_not_published(clone, origin):
    (clone / '.hop' / 'local_config').write_text('[local]\n')
    (clone / '.hop' / 'backups').mkdir()
    (clone / '.hop' / 'backups' / 'x.sql').write_text('x\n')
    assert not HopState(clone).has_changes()


def test_a_refused_publish_brings_hop_back_to_the_origin(tmp_path, clone, origin):
    other = _clone(tmp_path, origin, 'other')
    HopState(other).setup()
    (other / '.hop' / 'releases' / '0.3.0-patches.toml').write_text('[patches]\n')
    HopState(other).publish('release create 0.3.0 (other)')

    (clone / '.hop' / 'releases' / '0.2.0-patches.toml').write_text('[patches]\n')
    with pytest.raises(PushRefusedError):
        HopState(clone).publish('release create 0.2.0')

    assert not (clone / '.hop' / 'releases' / '0.2.0-patches.toml').exists()
    assert not HopState(clone).has_changes()


def test_refresh_drops_what_a_command_left_and_follows_the_origin(tmp_path, clone, origin):
    other = _clone(tmp_path, origin, 'other')
    HopState(other).setup()
    (other / '.hop' / 'releases' / '0.3.0-patches.toml').write_text('[patches]\n')
    pushed = HopState(other).publish('release create 0.3.0')
    (clone / '.hop' / 'releases' / 'left.toml').write_text('left\n')
    (clone / '.hop' / 'config').write_text('changed\n')
    (clone / '.hop' / 'local_config').write_text('[local]\n')

    _git(clone, 'fetch', '-q')
    HopState(clone).refresh()

    assert _git(clone / '.hop', 'rev-parse', 'HEAD') == pushed
    assert not (clone / '.hop' / 'releases' / 'left.toml').exists()
    assert (clone / '.hop' / 'releases' / '0.3.0-patches.toml').exists()
    assert (clone / '.hop' / 'config').read_text().startswith('[halfORM]')
    assert (clone / '.hop' / 'local_config').read_text() == '[local]\n'


def test_add_to_joins_the_push_of_a_command(clone, origin):
    """ho-state and a code branch in one atomic push."""
    (clone / '.hop' / 'releases' / '0.2.0-patches.toml').write_text('[patches]\n')
    tx = GitTransaction(clone)
    prod = tx.local_sha('ho-prod')
    tx.create('ho-release/0.2.0', prod)
    state_commit = HopState(clone).add_to(tx, 'release create 0.2.0')
    tx.publish(end_on='ho-release/0.2.0')
    assert _git(origin, 'rev-parse', 'ho-release/0.2.0') == prod
    assert _git(origin, 'rev-parse', BRANCH) == state_commit
    assert not HopState(clone).has_changes()
    assert _git(clone, 'status', '--porcelain') == ''


def test_the_code_branches_do_not_see_hop(clone):
    (clone / '.hop' / 'releases' / 'x.toml').write_text('x\n')
    assert _git(clone, 'status', '--porcelain') == ''
    assert os.path.isfile(clone / '.hop' / '.git')


def test_create_from_directory(tmp_path):
    """A new project: ho-state made of the files of .hop/, the local ones aside."""
    origin = tmp_path / 'new.git'
    _git(tmp_path, 'init', '-q', '--bare', '-b', 'ho-prod', str(origin))
    p = _clone(tmp_path, origin, 'p')
    (p / '.gitignore').write_text('/.hop/\n')
    _git(p, 'add', '.')
    _git(p, 'commit', '-q', '-m', 'init')
    _git(p, 'push', '-q', 'origin', 'HEAD:ho-prod')
    hop = p / '.hop'
    (hop / 'model').mkdir(parents=True)
    (hop / 'model' / 'schema-0.0.0.sql').write_text('-- schema\n')
    os.symlink('schema-0.0.0.sql', hop / 'model' / 'schema.sql')
    (hop / 'config').write_text('[halfORM]\n')
    (hop / 'local_config').write_text('[local]\n')

    HopState(p).create_from_directory('init')

    assert HopState(p).is_worktree()
    names = _git(origin, 'ls-tree', '-r', '--name-only', BRANCH).splitlines()
    assert sorted(names) == ['.gitignore', 'README.md', 'config',
                             'model/schema-0.0.0.sql', 'model/schema.sql']
    assert _git(origin, 'ls-tree', BRANCH, 'model/schema.sql').startswith('120000')
    assert os.path.islink(hop / 'model' / 'schema.sql')
    assert (hop / 'local_config').read_text() == '[local]\n'
    assert _git(hop, 'status', '--porcelain') == ''
