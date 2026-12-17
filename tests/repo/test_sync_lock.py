"""
The sync lock file says who left it and what is left (#80); a command whose
.hop/ sync is incomplete is reported as such.
"""
import json
from unittest.mock import Mock

import git
import pytest

from half_orm_dev import sync_lock
from half_orm_dev.decorators import pop_incomplete_sync, with_dynamic_branch_lock
from half_orm_dev.repo import Repo, RepoError

LOCK_TAG = 'lock-ho-release-0.2.0-1765870920000'


@pytest.fixture(autouse=True)
def _no_incomplete_sync_left():
    pop_incomplete_sync()
    yield
    pop_incomplete_sync()


@pytest.fixture
def git_repo(tmp_path):
    repo = git.Repo.init(tmp_path)
    repo.git.config('user.email', 'test@example.com')
    repo.git.config('user.name', 'Test')
    (tmp_path / 'README').write_text('x\n')
    repo.git.add('README')
    repo.git.commit('-m', 'init')
    repo.git.branch('-M', 'ho-prod')
    return repo


class TestFile:

    def test_lock_file_of_an_earlier_version_is_the_tag(self, tmp_path):
        (tmp_path / '.git').mkdir()
        (tmp_path / '.git' / 'hop-sync-lock').write_text(LOCK_TAG + '\n')

        assert sync_lock.read(str(tmp_path)) == {'tag': LOCK_TAG}

    def test_written_then_read(self, tmp_path):
        (tmp_path / '.git').mkdir()
        info = {'tag': LOCK_TAG, 'command': 'half_orm dev patch merge',
                'started': '2026-12-16 08:42'}

        sync_lock.write(str(tmp_path), info)

        assert sync_lock.read(str(tmp_path)) == info

    def test_no_lock_file(self, tmp_path):
        (tmp_path / '.git').mkdir()
        assert sync_lock.read(str(tmp_path)) is None


class TestDescribe:

    def test_incomplete_sync_names_command_date_branches_and_reasons(self):
        text = sync_lock.describe({
            'tag': LOCK_TAG, 'command': 'half_orm dev patch merge',
            'started': '2026-12-16 08:42',
            'left': [{'branch': 'ho-prod', 'reason': 'push failed: rejected'}],
        })

        assert "'half_orm dev patch merge' on 2026-12-16 08:42 is incomplete" in text
        assert 'The command itself was done' in text
        assert '  - ho-prod: push failed: rejected' in text
        assert "half_orm dev recover" in text
        assert 'crash' not in text

    def test_command_that_did_not_finish(self):
        text = sync_lock.describe({
            'tag': LOCK_TAG, 'command': 'half_orm dev release promote prod',
            'started': '2026-12-16 08:44'})

        assert "'half_orm dev release promote prod' started on 2026-12-16 08:44" in text
        assert LOCK_TAG in text
        assert "half_orm dev recover" in text

    def test_lock_file_of_an_earlier_version(self):
        text = sync_lock.describe({'tag': LOCK_TAG})

        assert 'interrupted' in text
        assert "half_orm dev recover" in text


class TestCheckReadyToChangeOrigin:

    @pytest.fixture
    def repo(self, tmp_path):
        (tmp_path / '.git').mkdir()
        r = Mock(spec=Repo)
        r.state_is_shared = False  # before 2.1: .hop/ on every branch
        r.base_dir = str(tmp_path)
        r.hgit = Mock()
        r.check_ready_to_change_origin = Repo.check_ready_to_change_origin.__get__(r, Repo)
        return r, tmp_path

    def test_says_who_left_the_lock_and_what_is_left(self, repo):
        r, tmp_path = repo
        sync_lock.write(str(tmp_path), {
            'tag': LOCK_TAG, 'command': 'half_orm dev patch merge',
            'started': '2026-12-16 08:42',
            'left': [{'branch': 'ho-prod', 'reason': 'push failed: rejected'}]})

        with pytest.raises(RepoError) as err:
            r.check_ready_to_change_origin()

        assert "'half_orm dev patch merge' on 2026-12-16 08:42" in str(err.value)
        assert 'ho-prod: push failed: rejected' in str(err.value)

    def test_lock_file_of_an_earlier_version_still_blocks(self, repo):
        r, tmp_path = repo
        (tmp_path / '.git' / 'hop-sync-lock').write_text(LOCK_TAG)

        with pytest.raises(RepoError, match="half_orm dev recover"):
            r.check_ready_to_change_origin()


class TestCommandWithIncompleteSync:

    def _manager(self, tmp_path, git_repo, sync):
        repo = Mock()
        repo.state_is_shared = False  # before 2.1: .hop/ on every branch
        repo.base_dir = str(tmp_path)
        repo.hgit._HGit__git_repo = git_repo
        repo.hgit.acquire_branch_lock.return_value = LOCK_TAG
        repo.sync_hop_to_active_branches.side_effect = sync

        class Manager:
            _repo = repo

            @with_dynamic_branch_lock(lambda self: 'ho-release/0.2.0')
            def merge_patch(self):
                return 'merged'

        return Manager(), repo

    def test_lock_kept_with_command_and_branches_left(self, tmp_path, git_repo):
        def push_refused(reason):
            # Phase 1 committed on ho-prod, phase 2 could not push it.
            git_repo.git.update_ref('refs/hop/sync/before/ho-prod', 'HEAD')
            return {'errors': ['ho-prod: push failed: rejected by the origin']}

        manager, repo = self._manager(tmp_path, git_repo, push_refused)

        # The operation itself is done: its result is returned.
        assert manager.merge_patch() == 'merged'

        repo.hgit.release_branch_lock.assert_not_called()
        info = json.loads((tmp_path / '.git' / 'hop-sync-lock').read_text())
        assert info['tag'] == LOCK_TAG
        assert info['command']
        assert info['started']
        assert info['left'] == [
            {'branch': 'ho-prod', 'reason': 'push failed: rejected by the origin'}]
        # The CLI gets it, once, to end the command in error.
        assert pop_incomplete_sync() == info
        assert pop_incomplete_sync() is None

    def test_complete_sync_leaves_nothing(self, tmp_path, git_repo):
        manager, repo = self._manager(
            tmp_path, git_repo, lambda reason: {'errors': []})

        assert manager.merge_patch() == 'merged'

        repo.hgit.release_branch_lock.assert_called_once_with(LOCK_TAG)
        assert not (tmp_path / '.git' / 'hop-sync-lock').exists()
        assert pop_incomplete_sync() is None


class TestRecoveryPlan:

    def test_push_clean_up_missing_or_dead(self, tmp_path, git_repo):
        r = Mock(spec=Repo)
        r.state_is_shared = False  # before 2.1: .hop/ on every branch
        r.base_dir = str(tmp_path)
        r.hgit = Mock()
        r.hgit._HGit__git_repo = git_repo
        r.recovery_plan = Repo.recovery_plan.__get__(r, Repo)
        r.dead_patch_branches = Mock(return_value={'ho-patch/2-merged': 'in release 0.2.0'})

        before = git_repo.head.commit.hexsha
        git_repo.git.branch('ho-release/0.2.0')
        git_repo.git.update_ref('refs/hop/sync/before/ho-release/0.2.0', before)
        git_repo.git.update_ref('refs/hop/sync/before/ho-prod', before)
        git_repo.git.commit('--allow-empty', '-m', '[HOP] Sync .hop/')
        git_repo.git.update_ref('refs/hop/sync/before/ho-patch/9-gone', before)
        git_repo.git.branch('ho-patch/2-merged', before)
        git_repo.git.update_ref('refs/hop/sync/before/ho-patch/2-merged', before)

        assert sorted(r.recovery_plan()) == [
            ('ho-patch/2-merged', 'dead'),
            ('ho-patch/9-gone', 'missing'),
            ('ho-prod', 'push'),
            ('ho-release/0.2.0', 'clean up'),
        ]
