"""
Tests for ReleaseManager._cleanup_old_prod_branches() (#63).

Promote prod keeps the last 3 ho-prod-X.Y.Z branches on the remote. It used
to delete the older ones from the remote only: their local copies stayed on
the machine that promoted, and `check` reported them as stale after every
promotion.
"""

from unittest.mock import Mock

import pytest

from half_orm_dev.release_manager import ReleaseManager


@pytest.fixture
def mgr(tmp_path):
    releases_dir = tmp_path / ".hop" / "releases"
    releases_dir.mkdir(parents=True)
    repo = Mock()
    repo.base_dir = tmp_path
    repo.releases_dir = str(releases_dir)
    repo.model_dir = str(tmp_path / ".hop" / "model")
    return ReleaseManager(repo), repo.hgit


def _deleted_locally(hgit):
    return [c.args[0] for c in hgit.delete_branch.call_args_list]


def test_old_branches_go_locally_too(mgr):
    mgr, hgit = mgr
    hgit.get_remote_branches.return_value = [
        'origin/ho-prod', 'origin/ho-prod-1.0.0', 'origin/ho-prod-1.0.1',
        'origin/ho-prod-1.0.2', 'origin/ho-prod-1.0.3']
    hgit.get_local_branches.return_value = [
        'ho-prod-0.9.9', 'ho-prod-1.0.0', 'ho-prod-1.0.1',
        'ho-prod-1.0.2', 'ho-prod-1.0.3']

    deleted = mgr.promotion._cleanup_old_prod_branches('1.0.3')

    hgit.delete_remote_branch.assert_called_once_with('ho-prod-1.0.0')
    # Copies left behind by earlier promotions go as well.
    assert _deleted_locally(hgit) == ['ho-prod-0.9.9', 'ho-prod-1.0.0']
    assert deleted == ['ho-prod-0.9.9', 'ho-prod-1.0.0']


def test_versions_compared_as_versions(mgr):
    mgr, hgit = mgr
    hgit.get_remote_branches.return_value = [
        'origin/ho-prod-1.0.9', 'origin/ho-prod-1.0.10',
        'origin/ho-prod-1.0.11', 'origin/ho-prod-1.0.12']
    hgit.get_local_branches.return_value = [
        'ho-prod-1.0.9', 'ho-prod-1.0.10', 'ho-prod-1.0.11', 'ho-prod-1.0.12']

    mgr.promotion._cleanup_old_prod_branches('1.0.12')

    assert _deleted_locally(hgit) == ['ho-prod-1.0.9']


def test_nothing_beyond_the_window(mgr):
    mgr, hgit = mgr
    hgit.get_remote_branches.return_value = [
        'origin/ho-prod-1.0.0', 'origin/ho-prod-1.0.1', 'origin/ho-prod-1.0.2']
    hgit.get_local_branches.return_value = ['ho-prod-1.0.0']

    assert mgr.promotion._cleanup_old_prod_branches('1.0.2') == []
    hgit.delete_remote_branch.assert_not_called()
    hgit.delete_branch.assert_not_called()
