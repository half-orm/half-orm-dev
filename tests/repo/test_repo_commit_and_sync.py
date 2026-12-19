"""
Repo.commit_and_sync_to_active_branches(): what a migration changed is
published in one atomic push (#94). On real git repositories; the migration
itself, refused or not, is tested end to end (test_migration_atomic.py).
"""
import subprocess
from types import SimpleNamespace
from unittest.mock import Mock

import git
import pytest

from half_orm_dev.git_transaction import GitTransaction
from half_orm_dev.repo import Repo


def _git(cwd, *args):
    return subprocess.run(['git', *args], cwd=cwd, check=True,
                          capture_output=True, text=True).stdout.strip()


def _commit(cwd, path, text, message='change'):
    (cwd / path).parent.mkdir(parents=True, exist_ok=True)
    (cwd / path).write_text(text)
    _git(cwd, 'add', '-A')
    _git(cwd, 'commit', '-q', '-m', message)


BRANCHES = ('ho-release/1.0.0', 'ho-release/2.0.0', 'ho-patch/1-a')


@pytest.fixture
def clone(tmp_path):
    "ho-prod, two releases and a patch branch, all on the origin; on ho-prod."
    origin = tmp_path / 'origin.git'
    _git(tmp_path, 'init', '-q', '--bare', '-b', 'ho-prod', str(origin))
    _git(tmp_path, 'clone', '-q', str(origin), 'a')
    a = tmp_path / 'a'
    for key, value in (('user.email', 't@example.com'), ('user.name', 'T'),
                       ('commit.gpgsign', 'false')):
        _git(a, 'config', key, value)
    _git(a, 'checkout', '-q', '-B', 'ho-prod')
    _commit(a, 'pyproject.toml', 'old\n')
    _git(a, 'push', '-q', '-u', 'origin', 'ho-prod')
    for branch in BRANCHES:
        _git(a, 'branch', branch)
        _git(a, 'push', '-q', '-u', 'origin', branch)
    return a


def _repo(clone, dead=None):
    repo = SimpleNamespace(base_dir=str(clone), hop_state=Mock())
    repo.hop_state.add_to.return_value = None
    git_repo = git.Repo(clone)
    repo.hgit = SimpleNamespace(
        branch=git_repo.active_branch.name, _HGit__git_repo=git_repo,
        add=git_repo.git.add, commit=git_repo.git.commit, update_snapshot=Mock(),
        get_active_branches_status=lambda: {
            'release_branches': [{'name': b} for b in BRANCHES if 'release' in b],
            'patch_branches': [{'name': b} for b in BRANCHES if 'patch' in b]})
    repo.dead_patch_branches = lambda: dead or {}
    repo.transaction = lambda: GitTransaction(clone)
    repo._moved_entries = Repo._moved_entries
    for name in ('hop_sync_targets', 'commit_and_sync_to_active_branches'):
        setattr(repo, name, getattr(Repo, name).__get__(repo))
    return repo


def _on_origin(clone, branch, path):
    return _git(clone.parent / 'origin.git', 'show', f'{branch}:{path}')


def _files(clone, branch):
    return _git(clone.parent / 'origin.git', 'ls-tree', '-r', '--name-only', branch).split()


def test_the_files_reach_ho_prod_and_the_releases(clone):
    _git(clone, 'checkout', '-q', 'ho-patch/1-a')
    (clone / 'pyproject.toml').write_text('new\n')
    repo = _repo(clone)

    result = repo.commit_and_sync_to_active_branches(
        '[HOP] Migration from 1 to 2\n\ndetails', files=['pyproject.toml'])

    for branch in ('ho-prod', *BRANCHES):
        assert _on_origin(clone, branch, 'pyproject.toml') == 'new', branch
        assert _git(clone, 'rev-parse', branch) == _git(clone, 'rev-parse', f'origin/{branch}')
    commits = result['sync_result']['branch_commits']
    assert set(commits) == {'ho-prod', 'ho-release/1.0.0', 'ho-release/2.0.0'}
    assert _git(clone, 'log', '-1', '--format=%s', commits['ho-prod']) == \
        '[HOP] Sync from ho-patch/1-a (Migration from 1 to 2)'
    assert result['commit_hash'] == _git(clone, 'rev-parse', 'HEAD')
    assert _git(clone, 'status', '--porcelain') == ''


def test_no_commit_on_a_patch_branch(clone):
    "#93: it is the developer's only."
    before = _git(clone, 'rev-parse', 'origin/ho-patch/1-a')
    (clone / 'pyproject.toml').write_text('new\n')

    _repo(clone).commit_and_sync_to_active_branches('m', files=['pyproject.toml'])

    assert _git(clone, 'rev-parse', 'ho-patch/1-a') == before
    assert _git(clone.parent / 'origin.git', 'rev-parse', 'ho-patch/1-a') == before


def test_nothing_changed_no_commit(clone):
    before = _git(clone, 'rev-parse', 'HEAD')

    result = _repo(clone).commit_and_sync_to_active_branches('m', files=['pyproject.toml'])

    assert result['commit_hash'] is None
    assert result['sync_result']['branch_commits'] == {}
    assert _git(clone, 'rev-parse', 'HEAD', *BRANCHES).split() == [before] * 4


def test_the_commits_a_migration_left_on_a_branch_are_published(clone):
    "Migrations 1.0.0a35 and a36 commit on each branch without the push."
    _git(clone, 'checkout', '-q', 'ho-release/1.0.0')
    _commit(clone, 'cleaned.txt', 'x\n')
    _git(clone, 'checkout', '-q', 'ho-prod')

    _repo(clone).commit_and_sync_to_active_branches('m', files=['pyproject.toml'])

    assert _on_origin(clone, 'ho-release/1.0.0', 'cleaned.txt') == 'x'


def test_a_diverged_branch_is_left_out_and_reported(clone):
    _git(clone, 'checkout', '-q', 'ho-release/1.0.0')
    _commit(clone, 'theirs.txt', 'x\n')
    _git(clone, 'push', '-q')
    theirs = _git(clone, 'rev-parse', 'HEAD')
    _git(clone, 'reset', '-q', '--hard', 'HEAD^')
    _commit(clone, 'mine.txt', 'x\n')
    mine = _git(clone, 'rev-parse', 'HEAD')
    _git(clone, 'checkout', '-q', 'ho-prod')
    (clone / 'pyproject.toml').write_text('new\n')

    result = _repo(clone).commit_and_sync_to_active_branches('m', files=['pyproject.toml'])

    [error] = result['sync_result']['errors']
    assert 'ho-release/1.0.0' in error and 'diverged' in error
    assert _git(clone, 'rev-parse', 'ho-release/1.0.0') == mine
    assert _git(clone, 'rev-parse', 'origin/ho-release/1.0.0') == theirs
    assert _on_origin(clone, 'ho-release/2.0.0', 'pyproject.toml') == 'new'


def test_a_directory_is_moved_with_the_content_of_each_branch(clone):
    """An entry already at the destination is left where it is, and reported."""
    _git(clone, 'checkout', '-q', 'ho-release/1.0.0')
    _commit(clone, 'Patches/old/1-x/a.sql', 'of 1.0.0\n')
    _commit(clone, 'Patches/old/2-y/b.sql', 'old\n')
    _commit(clone, 'Patches/new/2-y/b.sql', 'new\n')
    _git(clone, 'push', '-q')
    _git(clone, 'checkout', '-q', 'ho-prod')

    result = _repo(clone).commit_and_sync_to_active_branches(
        'm', files=['pyproject.toml'], moved_paths=[('Patches/old', 'Patches/new')])

    assert _on_origin(clone, 'ho-release/1.0.0', 'Patches/new/1-x/a.sql') == 'of 1.0.0'
    files = _files(clone, 'ho-release/1.0.0')
    assert 'Patches/old/1-x/a.sql' not in files
    assert 'Patches/old/2-y/b.sql' in files
    assert _on_origin(clone, 'ho-release/1.0.0', 'Patches/new/2-y/b.sql') == 'new'
    assert result['sync_result']['errors'] == [
        'ho-release/1.0.0: Patches/old/2-y not moved: Patches/new/2-y exists']


class TestHopSyncTargets:

    def test_from_ho_prod_the_releases(self, clone):
        assert _repo(clone).hop_sync_targets('ho-prod') == (
            ['ho-release/1.0.0', 'ho-release/2.0.0'], [])

    def test_from_a_release_not_the_later_ones(self, clone):
        targets, skipped = _repo(clone).hop_sync_targets('ho-release/1.0.0')
        assert targets == ['ho-prod']
        assert skipped == ['ho-release/2.0.0 (version > 1.0.0)']

    def test_the_branch_of_the_patch_moved(self, clone):
        targets, _ = _repo(clone).hop_sync_targets('ho-release/2.0.0', 'ho-patch/1-a')
        assert targets == ['ho-prod', 'ho-release/1.0.0', 'ho-patch/1-a']

    def test_the_branch_of_a_merged_patch_is_left_alone(self, clone):
        "Pushing it would bring it back on every clone (#82)."
        repo = _repo(clone, dead={'ho-patch/1-a': 'merged'})
        targets, skipped = repo.hop_sync_targets('ho-prod', 'ho-patch/1-a')
        assert 'ho-patch/1-a' not in targets
        assert skipped == ['ho-patch/1-a (merged)']

    def test_a_branch_no_longer_on_the_origin_is_left_alone(self, clone):
        repo = _repo(clone)
        repo.hgit.get_active_branches_status = lambda: {
            'release_branches': [{'name': 'ho-release/1.0.0', 'exists_on_remote': False}]}
        assert repo.hop_sync_targets('ho-prod') == ([], [])
