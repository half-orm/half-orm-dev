"""
Tests for PatchManager.select_release_for_new_patch() (#60).

`patch create` used to require a ho-release/X.Y.Z branch. From any other
branch it now offers the release of the current patch branch, lists the
releases in progress, or offers to create one; --release and --new-release
choose up front, and are required without a terminal.
"""

from unittest.mock import Mock

import pytest

from half_orm_dev.patch_manager import PatchManagerError


@pytest.fixture
def mgr(patch_manager, monkeypatch):
    """PatchManager on branch ho-prod, with git and the network mocked."""
    patch_mgr, repo, _, _ = patch_manager
    repo.hgit = Mock()
    repo.hgit.branch = 'ho-prod'
    repo.sync_and_validate_ho_prod = Mock()
    repo.release_manager = Mock()
    repo.release_manager.releases_in_preparation.return_value = []
    repo.release_manager.create_release.side_effect = lambda level: {
        'version': {'patch': '1.0.1', 'minor': '1.1.0', 'major': '2.0.0'}[level],
        'branch': 'ho-release/x',
    }
    for name in ('_validate_repo_clean', '_validate_has_remote',
                 '_check_patch_id_available', '_fetch_from_remote'):
        monkeypatch.setattr(patch_mgr.patch_create, name, Mock())
    monkeypatch.setattr(patch_mgr, 'get_patch_status_map', Mock(return_value={}))
    return patch_mgr, repo


@pytest.fixture
def answers(monkeypatch):
    """Script the answers to click.confirm and click.prompt, in order."""
    asked = []

    def script(*replies):
        replies = list(replies)

        def answer(text, *args, **kwargs):
            asked.append(text)
            return replies.pop(0)

        monkeypatch.setattr('half_orm_dev.patch_create.click.confirm', answer)
        monkeypatch.setattr('half_orm_dev.patch_create.click.prompt', answer)
        return asked

    return script


def _in_progress(repo, *versions):
    repo.release_manager.releases_in_preparation.return_value = list(versions)


class TestOnAReleaseBranch:

    def test_unchanged(self, mgr):
        patch_mgr, repo = mgr
        repo.hgit.branch = 'ho-release/1.0.1'
        _in_progress(repo, '1.0.1', '1.1.0')

        assert patch_mgr.select_release_for_new_patch('12-x') == '1.0.1'
        repo.hgit.checkout.assert_not_called()
        repo.release_manager.create_release.assert_not_called()

    def test_option_wins(self, mgr):
        patch_mgr, repo = mgr
        repo.hgit.branch = 'ho-release/1.0.1'
        _in_progress(repo, '1.0.1', '1.1.0')

        assert patch_mgr.select_release_for_new_patch('12-x', release='1.1.0') == '1.1.0'
        repo.hgit.checkout.assert_called_once_with('ho-release/1.1.0')


class TestChecksFirst:

    def test_number_checked_before_any_release_is_created(self, mgr):
        patch_mgr, repo = mgr
        patch_mgr.patch_create._check_patch_id_available.side_effect = PatchManagerError('reserved')

        with pytest.raises(PatchManagerError, match='reserved'):
            patch_mgr.select_release_for_new_patch('12-x', new_release='patch')
        repo.release_manager.create_release.assert_not_called()

    def test_interrupted_operation_blocks_first(self, mgr):
        patch_mgr, repo = mgr
        repo.sync_and_validate_ho_prod.side_effect = RuntimeError("Run 'hop recover'")

        with pytest.raises(RuntimeError, match='hop recover'):
            patch_mgr.select_release_for_new_patch('not-a-valid-id', new_release='patch')
        repo.hgit.checkout.assert_not_called()
        repo.release_manager.create_release.assert_not_called()

    def test_options_are_exclusive(self, mgr):
        patch_mgr, _ = mgr
        with pytest.raises(PatchManagerError, match='mutually exclusive'):
            patch_mgr.select_release_for_new_patch('12-x', release='1.0.1', new_release='patch')


class TestNonInteractive:

    def test_release_option(self, mgr):
        patch_mgr, repo = mgr
        _in_progress(repo, '1.0.1')

        assert patch_mgr.select_release_for_new_patch('12-x', release='1.0.1') == '1.0.1'
        patch_mgr.patch_create._fetch_from_remote.assert_called_once()
        repo.hgit.checkout.assert_called_once_with('ho-release/1.0.1')

    def test_unknown_release(self, mgr):
        patch_mgr, repo = mgr
        _in_progress(repo, '1.0.1')

        with pytest.raises(PatchManagerError, match='1.2.0 is not in progress.*1.0.1'):
            patch_mgr.select_release_for_new_patch('12-x', release='1.2.0')
        repo.hgit.checkout.assert_not_called()

    def test_new_release_option(self, mgr):
        patch_mgr, repo = mgr

        assert patch_mgr.select_release_for_new_patch('12-x', new_release='minor') == '1.1.0'
        repo.release_manager.create_release.assert_called_once_with('minor')

    def test_no_option_names_them(self, mgr):
        patch_mgr, repo = mgr
        _in_progress(repo, '1.0.1')

        with pytest.raises(PatchManagerError) as exc:
            patch_mgr.select_release_for_new_patch('12-x')
        message = str(exc.value)
        assert '--release X.Y.Z' in message and '1.0.1' in message
        assert '--new-release patch|minor|major' in message


class TestInteractive:

    def test_no_release_creates_one(self, mgr, answers):
        patch_mgr, repo = mgr
        answers(True, 'patch')

        assert patch_mgr.select_release_for_new_patch('12-x', interactive=True) == '1.0.1'
        repo.release_manager.create_release.assert_called_once_with('patch')

    def test_no_release_declined(self, mgr, answers):
        patch_mgr, repo = mgr
        answers(False)

        with pytest.raises(PatchManagerError, match='cancelled'):
            patch_mgr.select_release_for_new_patch('12-x', interactive=True)
        repo.release_manager.create_release.assert_not_called()

    def test_one_release(self, mgr, answers):
        patch_mgr, repo = mgr
        _in_progress(repo, '1.0.1')
        answers(True)

        assert patch_mgr.select_release_for_new_patch('12-x', interactive=True) == '1.0.1'
        repo.hgit.checkout.assert_called_once_with('ho-release/1.0.1')

    def test_several_releases(self, mgr, answers):
        patch_mgr, repo = mgr
        _in_progress(repo, '1.0.1', '1.1.0', '2.0.0')
        answers(2)

        assert patch_mgr.select_release_for_new_patch('12-x', interactive=True) == '1.1.0'
        repo.hgit.checkout.assert_called_once_with('ho-release/1.1.0')

    @pytest.mark.parametrize('status', ['candidate', 'staged'])
    def test_patch_branch_release_offered(self, mgr, answers, status):
        patch_mgr, repo = mgr
        repo.hgit.branch = 'ho-patch/7-other'
        patch_mgr.get_patch_status_map.return_value = {
            '7-other': {'status': status, 'version': '1.1.0'}}
        _in_progress(repo, '1.0.1', '1.1.0')
        asked = answers(True)

        assert patch_mgr.select_release_for_new_patch('12-x', interactive=True) == '1.1.0'
        assert '1.1.0' in asked[0] and '7-other' in asked[0]

    def test_patch_branch_offer_declined(self, mgr, answers):
        patch_mgr, repo = mgr
        repo.hgit.branch = 'ho-patch/7-other'
        patch_mgr.get_patch_status_map.return_value = {
            '7-other': {'status': 'candidate', 'version': '1.1.0'}}
        _in_progress(repo, '1.0.1', '1.1.0')
        answers(False, 1)

        assert patch_mgr.select_release_for_new_patch('12-x', interactive=True) == '1.0.1'

    def test_detached_patch_branch_not_offered(self, mgr, answers):
        patch_mgr, repo = mgr
        repo.hgit.branch = 'ho-patch/7-other'
        patch_mgr.get_patch_status_map.return_value = {'7-other': {'status': 'detached'}}
        _in_progress(repo, '1.0.1', '1.1.0')
        asked = answers(2)

        assert patch_mgr.select_release_for_new_patch('12-x', interactive=True) == '1.1.0'
        assert len(asked) == 1
