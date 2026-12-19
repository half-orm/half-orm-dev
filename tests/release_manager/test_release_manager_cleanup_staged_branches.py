"""
Tests for the deletion of the branches of the patches in production:
ho-staged/<id>, and a ho-patch/<id> left behind (#82). Their IDs are those of
X.Y.Z.txt: X.Y.Z-patches.toml is gone once the release is promoted.
"""

import pytest
from pathlib import Path
from unittest.mock import Mock, call

from half_orm_dev.release_manager import ReleaseManager


# ---------------------------------------------------------------------------
# Fixture
# ---------------------------------------------------------------------------

@pytest.fixture
def release_mgr_cleanup(tmp_path):
    """Minimal ReleaseManager wired for the cleanup tests."""
    releases_dir = tmp_path / ".hop" / "releases"
    releases_dir.mkdir(parents=True, exist_ok=True)

    mock_repo = Mock()
    mock_repo.name = "test_repo"
    mock_repo.base_dir = tmp_path
    mock_repo.releases_dir = str(releases_dir)
    mock_repo.model_dir = str(tmp_path / ".hop" / "model")
    mock_repo.allow_rc = False

    mock_hgit = Mock()
    mock_hgit.branch_exists.return_value = True
    mock_hgit.delete_local_branch = Mock()
    mock_hgit.delete_remote_branch = Mock()
    mock_hgit.delete_branch = Mock()
    mock_repo.hgit = mock_hgit

    mgr = ReleaseManager(mock_repo)
    return mgr, mock_repo, mock_hgit, releases_dir


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------

class TestCleanupOrphanedStagedBranches:
    """cleanup_orphaned_staged_branches() deletes ho-staged/* whose patch is
    already in production (ID listed in any .txt file in releases/).

    This sweeps branches that survived a failed or interrupted production
    promotion, or were left over from old releases.
    """

    def test_no_txt_files_nothing_deleted(self, release_mgr_cleanup):
        """No .txt files → no orphan detection possible → nothing deleted."""
        mgr, _, mock_hgit, _ = release_mgr_cleanup
        mock_hgit._HGit__git_repo.branches = []
        mgr.cleanup_orphaned_staged_branches()
        mock_hgit.delete_local_branch.assert_not_called()
        mock_hgit.delete_remote_branch.assert_not_called()

    def test_staged_branch_in_txt_is_deleted(self, release_mgr_cleanup):
        """A ho-staged/* branch whose ID is in a .txt file must be deleted."""
        mgr, _, mock_hgit, releases_dir = release_mgr_cleanup
        (releases_dir / "0.2.0.txt").write_text("42-foo\n99-bar\n")

        # Simulate two ho-staged branches present locally
        branch_42 = Mock(); branch_42.name = 'ho-staged/42-foo'
        branch_99 = Mock(); branch_99.name = 'ho-staged/99-bar'
        mock_hgit._HGit__git_repo.branches = [branch_42, branch_99]
        mock_hgit.branch_exists.return_value = True

        mgr.cleanup_orphaned_staged_branches()

        mock_hgit.delete_local_branch.assert_any_call('ho-staged/42-foo')
        mock_hgit.delete_local_branch.assert_any_call('ho-staged/99-bar')
        mock_hgit.delete_remote_branch.assert_any_call('ho-staged/42-foo')
        mock_hgit.delete_remote_branch.assert_any_call('ho-staged/99-bar')

    def test_staged_branch_in_toml_only_is_kept(self, release_mgr_cleanup):
        """A ho-staged/* branch still in a .toml (not yet in prod) is kept."""
        mgr, _, mock_hgit, releases_dir = release_mgr_cleanup
        # Only a TOML, no .txt
        (releases_dir / "0.3.0-patches.toml").write_text(
            '[patches]\n"55-live" = {status = "staged", merge_commit = "abc"}\n'
        )

        branch_55 = Mock(); branch_55.name = 'ho-staged/55-live'
        mock_hgit._HGit__git_repo.branches = [branch_55]

        mgr.cleanup_orphaned_staged_branches()

        mock_hgit.delete_local_branch.assert_not_called()
        mock_hgit.delete_remote_branch.assert_not_called()

    def test_non_staged_branches_not_touched(self, release_mgr_cleanup):
        """ho-patch/* and ho-release/* branches are never touched."""
        mgr, _, mock_hgit, releases_dir = release_mgr_cleanup
        (releases_dir / "0.2.0.txt").write_text("42-foo\n")

        patch_branch = Mock(); patch_branch.name = 'ho-patch/42-foo'
        release_branch = Mock(); release_branch.name = 'ho-release/0.2.0'
        mock_hgit._HGit__git_repo.branches = [patch_branch, release_branch]

        mgr.cleanup_orphaned_staged_branches()

        mock_hgit.delete_local_branch.assert_not_called()

    def test_multiple_txt_files_all_scanned(self, release_mgr_cleanup):
        """Patch IDs from all .txt files are collected before deciding."""
        mgr, _, mock_hgit, releases_dir = release_mgr_cleanup
        (releases_dir / "0.1.0.txt").write_text("10-alpha\n")
        (releases_dir / "0.2.0.txt").write_text("20-beta\n")

        branch_10 = Mock(); branch_10.name = 'ho-staged/10-alpha'
        branch_20 = Mock(); branch_20.name = 'ho-staged/20-beta'
        mock_hgit._HGit__git_repo.branches = [branch_10, branch_20]
        mock_hgit.branch_exists.return_value = True

        mgr.cleanup_orphaned_staged_branches()

        mock_hgit.delete_local_branch.assert_any_call('ho-staged/10-alpha')
        mock_hgit.delete_local_branch.assert_any_call('ho-staged/20-beta')

class TestCleanupLeftoverPatchBranches:
    """A ho-patch/X left for a promoted patch is deleted with the release (#82)."""

    def test_the_branches_of_the_release_go_in_the_push_where_they_exist(
        self, release_mgr_cleanup
    ):
        mgr, repo, _, releases_dir = release_mgr_cleanup
        (releases_dir / "0.2.0.txt").write_text("2-feature\n\n3-other\n4-gone\n")
        local = {'ho-prod', 'ho-release/0.2.0', 'ho-staged/2-feature', 'ho-patch/2-feature'}
        on_origin = {'ho-prod', 'ho-release/0.2.0', 'ho-patch/2-feature', 'ho-patch/3-other'}
        tx = repo.transaction.return_value
        tx.local_sha.side_effect = lambda b: 'sha' if b in local else None
        tx.remote_sha.side_effect = lambda b: 'sha' if b in on_origin else None

        ended = mgr.promotion._promote_publish(
            'v0.2.0', 'Production release', 'prod', 'ho-release/0.2.0', [], '0.2.0')

        assert [c.args[0] for c in tx.delete.call_args_list] == [
            'ho-release/0.2.0', 'ho-patch/2-feature', 'ho-patch/3-other']
        # Deleted in this clone afterwards: those it has only.
        assert set(ended) == {'ho-release/0.2.0', 'ho-staged/2-feature',
                              'ho-patch/2-feature', 'ho-patch/3-other'}

    def test_current_branch_is_not_deleted(self, release_mgr_cleanup):
        mgr, _, mock_hgit, _ = release_mgr_cleanup
        mock_hgit.branch = 'ho-patch/2-feature'

        deleted, errors = mgr.delete_patch_branches(['ho-patch/2-feature'])

        assert deleted == []
        assert errors[0][0] == 'ho-patch/2-feature'
        assert 'current branch' in errors[0][1]
        mock_hgit.delete_branch.assert_not_called()
