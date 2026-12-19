"""
Tests for PatchManager.attach_patch() method.

Tests the workflow of reattaching an detached patch to a release:
1. Validate patch exists and is detached
2. Validate target release exists
3. Add patch to TOML as candidate
4. Move directory from Patches/detached/ to Patches/
5. Commit and sync changes
"""

import pytest
from pathlib import Path
from unittest.mock import Mock, patch

from half_orm_dev.patch_manager import PatchManager, PatchManagerError
from half_orm_dev.repo import Repo
from half_orm_dev.release_file import ReleaseFile


@pytest.fixture
def patch_manager_for_attach(tmp_path):
    """Create PatchManager with mocked Repo for attach testing."""
    # Create directory structure
    base_dir = tmp_path
    hop_dir = base_dir / '.hop'
    hop_dir.mkdir()
    releases_dir = hop_dir / 'releases'
    releases_dir.mkdir()
    patches_dir = base_dir / 'Patches'
    patches_dir.mkdir()
    detached_dir = patches_dir / 'detached'
    detached_dir.mkdir()
    staged_dir = patches_dir / 'staged'
    staged_dir.mkdir()

    # Create detached patch directory
    patch_detached_dir = detached_dir / '123-feature'
    patch_detached_dir.mkdir()
    (patch_detached_dir / '01_schema.sql').write_text('CREATE TABLE test (id INT);')

    # Create candidate patch directory
    patch_candidate_dir = patches_dir / '456-active'
    patch_candidate_dir.mkdir()

    # Create staged patch directory
    patch_staged_dir = staged_dir / '789-staged'
    patch_staged_dir.mkdir()

    # Create config
    config_file = hop_dir / 'config'
    config_file.write_text('[halfORM]\nhop_version = "0.17.0"\n')

    # Create release file with existing patches
    release_file = ReleaseFile('0.17.0', releases_dir)
    release_file.create_empty()
    release_file.add_patch('456-active')
    release_file.add_patch('789-staged')
    release_file.move_to_staged('789-staged', 'commit789')

    # Mock Repo
    repo = Mock(spec=Repo)
    repo.base_dir = str(base_dir)
    repo.releases_dir = str(releases_dir)
    # What attach-patch publishes: end to end (test_detached_patch_branch.py).

    # Mock HGit
    repo.hgit = Mock()
    repo.hgit.branch = 'ho-release/0.17.0'
    repo.hgit.add = Mock()
    repo.hgit.mv = Mock()
    repo.hgit.commit = Mock()
    # The patch branch exists only on origin (not checked out in this clone)
    repo.hgit.fetch_from_origin = Mock()
    repo.hgit.branch_exists = Mock(return_value=False)
    repo.hgit.get_remote_branches = Mock(return_value=['origin/ho-detached/123-feature'])
    repo.hgit.rename_branch_with_remote = Mock()

    # Mock commit_and_sync
    repo.commit_and_sync_to_active_branches = Mock()

    # Create PatchManager
    pm = PatchManager(repo)

    return pm, repo, tmp_path, releases_dir, patches_dir


class TestAttachPatch:
    """Test PatchManager.attach_patch() method."""

    def test_attach_without_any_branch_fails(self, patch_manager_for_attach):
        pm, repo, *_ = patch_manager_for_attach
        repo.hgit.get_remote_branches.return_value = []

        with pytest.raises(PatchManagerError, match='No branch'):
            pm.attach_patch('123-feature', '0.17.0')
        repo.commit_and_sync_to_active_branches.assert_not_called()

    @pytest.mark.parametrize('status', ['ahead', 'diverged'])
    def test_attach_refuses_detached_branch_not_identical_to_origin(
            self, patch_manager_for_attach, status):
        """Commits on the frozen branch, or a rewrite, are never attached
        blindly: nothing is changed."""
        pm, repo, tmp_path, releases_dir, patches_dir = patch_manager_for_attach
        repo.hgit.branch_exists = Mock(return_value=True)
        repo.hgit.get_remote_branches.return_value = ['origin/ho-detached/123-feature']
        repo.hgit.is_branch_synced = Mock(return_value=(False, status))

        with pytest.raises(PatchManagerError, match=status):
            pm.attach_patch('123-feature', '0.17.0')

        repo.commit_and_sync_to_active_branches.assert_not_called()
        repo.hgit.rename_branch_with_remote.assert_not_called()
        assert '123-feature' not in ReleaseFile('0.17.0', releases_dir).get_patches()

    def test_attach_candidate_patch_fails(self, patch_manager_for_attach):
        """Test that attaching a candidate patch raises error."""
        pm, repo, tmp_path, releases_dir, patches_dir = patch_manager_for_attach

        with pytest.raises(PatchManagerError, match="already a candidate"):
            pm.attach_patch('456-active', '0.17.0')

    def test_attach_staged_patch_fails(self, patch_manager_for_attach):
        """Test that attaching a staged patch raises error."""
        pm, repo, tmp_path, releases_dir, patches_dir = patch_manager_for_attach

        with pytest.raises(PatchManagerError, match="Cannot attach staged"):
            pm.attach_patch('789-staged', '0.17.0')

    def test_attach_nonexistent_patch_fails(self, patch_manager_for_attach):
        """Test that attaching unknown patch raises error."""
        pm, repo, tmp_path, releases_dir, patches_dir = patch_manager_for_attach

        with pytest.raises(PatchManagerError, match="not found"):
            pm.attach_patch('999-unknown', '0.17.0')

    def test_attach_invalid_release_fails(self, patch_manager_for_attach):
        """Test that attaching to nonexistent release raises error."""
        pm, repo, tmp_path, releases_dir, patches_dir = patch_manager_for_attach

        with pytest.raises(PatchManagerError, match="Release .* not found"):
            pm.attach_patch('123-feature', '9.9.9')


class TestAttachExistingDestination:
    """#62: git mv into an existing Patches/<id> nested the directory."""

    def test_attach_refuses_existing_root_copy(self, patch_manager_for_attach):
        pm, repo, tmp_path, releases_dir, patches_dir = patch_manager_for_attach
        (patches_dir / '123-feature').mkdir()
        toml_before = (releases_dir / '0.17.0-patches.toml').read_text()

        with pytest.raises(PatchManagerError, match="two directories") as e:
            pm.attach_patch('123-feature', '0.17.0')

        assert 'Patches/detached/123-feature' in str(e.value)
        repo.hgit.mv.assert_not_called()
        repo.commit_and_sync_to_active_branches.assert_not_called()
        assert (releases_dir / '0.17.0-patches.toml').read_text() == toml_before
