"""
Sync with the origin under the lock (#70).

- Repo.sync_with_origin(): fast-forwards and creates the ho-* branches
  (HGit.sync_active_branches), refuses what needs the developer, fails when
  the origin cannot be reached, then checks the installed half_orm_dev;
- with_dynamic_branch_lock: local checks before the lock, sync after it,
  then the method.
"""

from unittest.mock import Mock, patch

import pytest

from half_orm_dev.decorators import with_dynamic_branch_lock
from half_orm_dev.origin_sync import OriginSync
from half_orm_dev.repo import OutdatedHalfORMDevError, Repo, RepoError


def _repo(sync_result, required='2.0.0a6', installed='2.0.0a6'):
    repo = Mock(spec=Repo)
    repo.state_is_shared = False  # before 2.1: .hop/ on every branch
    repo.base_dir = '/nowhere'
    repo.hgit = Mock()
    repo.hgit.sync_active_branches.return_value = {
        'synced': [], 'created': [], 'skipped': [], 'errors': [],
        'current_branch': 'ho-release/0.1.0', **sync_result}
    repo.compare_versions = lambda a, b: Repo.compare_versions(repo, a, b)
    repo.origin_sync = sync = OriginSync(repo)
    for name in ('dead_patch_branches', '_dead_patch_branches_after_fetch',
                 '_report_dead_patch_branches'):
        setattr(sync, name, Mock())
    config = Mock(hop_version=required)
    patches = [
        patch('half_orm_dev.origin_sync.Config', return_value=config),
        patch('half_orm_dev.origin_sync.hop_version', return_value=installed),
    ]
    return repo, patches


def _sync(repo, patches):
    with patches[0], patches[1]:
        repo.origin_sync.sync_with_origin()


class TestSyncWithOrigin:

    def test_up_to_date_or_fast_forwarded_branches_pass(self):
        repo, patches = _repo({
            'synced': ['ho-release/0.1.0'], 'created': ['ho-patch/2-b'],
            'skipped': [('ho-prod', 'already_synced'),
                        ('ho-patch/1-a', 'ahead')]})
        _sync(repo, patches)
        repo.hgit.sync_active_branches.assert_called_once()
        # What the origin and this clone say is merged is not brought back (#82).
        assert (repo.hgit.sync_active_branches.call_args.kwargs['dead_branches']
                == repo.origin_sync._dead_patch_branches_after_fetch)
        dead = lambda: OriginSync._dead_patch_branches_after_fetch(repo.origin_sync)
        repo.origin_sync.dead_patch_branches.side_effect = lambda ref=None: (
            {'ho-patch/1-a': 'in release 0.1.0'} if ref else
            {'ho-patch/1-a': 'merged into release 0.2.0', 'ho-patch/2-b': 'in release 0.1.0'})
        assert dead() == {'ho-patch/1-a': 'in release 0.1.0',
                          'ho-patch/2-b': 'in release 0.1.0'}
        repo.origin_sync.dead_patch_branches.assert_any_call('origin/ho-prod')

    def test_dead_branches_on_the_origin_are_reported(self, capsys):
        repo, patches = _repo({
            'skipped': [('ho-patch/2-b', 'dead: in release 0.1.0')]})
        del repo.origin_sync._report_dead_patch_branches  # the real one
        _sync(repo, patches)
        err = capsys.readouterr().err
        assert 'ho-patch/2-b (in release 0.1.0)' in err
        assert 'half_orm dev check' in err
        # Once per process.
        repo.origin_sync._report_dead_patch_branches(
            {'skipped': [('ho-patch/2-b', 'dead: in release 0.1.0')]})
        assert capsys.readouterr().err == ''

    @pytest.mark.parametrize('branch,status,expected', [
        ('ho-prod', 'ahead', 'ho-prod is ahead of origin/ho-prod'),
        ('ho-release/0.1.0', 'ahead', 'ho-release/0.1.0 is ahead of origin/ho-release/0.1.0'),
        ('ho-release/0.1.0', 'diverged', 'ho-release/0.1.0 has diverged from origin/ho-release/0.1.0'),
        ('ho-patch/1-a', 'diverged', 'ho-patch/1-a has diverged from origin/ho-patch/1-a'),
    ])
    def test_refuses_what_needs_the_developer(self, branch, status, expected):
        repo, patches = _repo({'skipped': [(branch, status)]})
        with pytest.raises(RepoError, match=expected) as info:
            _sync(repo, patches)
        assert 'nothing was changed' in str(info.value)
        assert 'git branch keep-<branch> <branch>' in str(info.value)

    @pytest.mark.parametrize('branch', ['ho-staged/1-a', 'ho-detached/2-b'])
    def test_frozen_branches_are_not_checked(self, branch):
        repo, patches = _repo({'skipped': [(branch, 'diverged')]})
        _sync(repo, patches)

    def test_every_problem_is_listed(self):
        repo, patches = _repo({
            'skipped': [('ho-prod', 'ahead'), ('ho-patch/1-a', 'diverged')],
            'errors': [('ho-release/0.1.0', 'not a fast-forward')]})
        with pytest.raises(RepoError) as info:
            _sync(repo, patches)
        message = str(info.value)
        assert 'ho-prod is ahead' in message
        assert 'ho-patch/1-a has diverged' in message
        assert 'ho-release/0.1.0 could not be brought up to date' in message

    def test_unreachable_origin_fails(self):
        repo, patches = _repo({'errors': [('fetch', 'Could not resolve host')]})
        with pytest.raises(RepoError, match='Cannot reach the origin'):
            _sync(repo, patches)

    def test_outdated_half_orm_dev_after_the_sync(self):
        repo, patches = _repo({}, required='2.0.0a7', installed='2.0.0a6')
        with pytest.raises(OutdatedHalfORMDevError):
            _sync(repo, patches)


class TestLockOrder:

    def test_checks_lock_sync_then_method(self, tmp_path):
        calls = []
        repo = Mock()
        repo.state_is_shared = False  # before 2.1: .hop/ on every branch
        repo.base_dir = str(tmp_path)
        (tmp_path / '.git').mkdir()
        repo.check_ready_to_change_origin.side_effect = lambda: calls.append('check')
        repo.drop_leftover_recovery_refs.side_effect = lambda: calls.append('drop refs')
        repo.hgit.acquire_branch_lock.side_effect = (
            lambda *a, **k: calls.append('lock') or 'lock-ho-prod-1')
        repo.sync_with_origin.side_effect = lambda: calls.append('sync')
        repo.sync_hop_to_active_branches.return_value = {'errors': []}
        repo.hgit.release_branch_lock.side_effect = lambda tag: calls.append('release')

        class Manager:
            _repo = repo

            @with_dynamic_branch_lock(lambda self: 'ho-prod')
            def change(self):
                calls.append('method')

        Manager().change()

        # Leftover recovery refs dropped once no sync is known to be pending,
        # before this command writes its own (#81).
        assert calls == ['check', 'drop refs', 'lock', 'sync', 'method', 'release']

    def test_lock_released_when_the_sync_refuses(self, tmp_path):
        repo = Mock()
        repo.state_is_shared = False  # before 2.1: .hop/ on every branch
        repo.base_dir = str(tmp_path)
        (tmp_path / '.git').mkdir()
        repo.hgit.acquire_branch_lock.return_value = 'lock-ho-prod-1'
        repo.sync_with_origin.side_effect = RepoError('ho-prod is ahead')
        method = Mock()

        class Manager:
            _repo = repo

            @with_dynamic_branch_lock(lambda self: 'ho-prod')
            def change(self):
                method()

        with pytest.raises(RepoError):
            Manager().change()
        method.assert_not_called()
        repo.hgit.release_branch_lock.assert_called_once_with('lock-ho-prod-1')
