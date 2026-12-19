"""
Tests for PatchManager.detach_patch() method.

Tests the workflow of detaching a candidate patch from its release:
1. Validate patch exists and is a candidate (not staged)
2. Remove patch from TOML file
3. Move directory to Patches/detached/
4. Keep git branch (for future reattachment)
5. Commit and sync changes
"""

import pytest
from pathlib import Path
from unittest.mock import Mock, patch

from half_orm_dev.patch_manager import PatchManager, PatchManagerError
from half_orm_dev.repo import Repo
from half_orm_dev.release_file import ReleaseFile


@pytest.fixture
def patch_manager_for_detach(tmp_path):
    """Create PatchManager with mocked Repo for detach testing."""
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

    # Create candidate patch directory
    patch_candidate_dir = patches_dir / '123-feature'
    patch_candidate_dir.mkdir()
    (patch_candidate_dir / '01_schema.sql').write_text('CREATE TABLE test (id INT);')

    # Create staged patch directory
    patch_staged_dir = staged_dir / '456-staged'
    patch_staged_dir.mkdir()
    (patch_staged_dir / '01_schema.sql').write_text('CREATE TABLE staged (id INT);')

    # Create detached patch directory
    patch_detached_dir = detached_dir / '789-orphan'
    patch_detached_dir.mkdir()

    # Create config
    config_file = hop_dir / 'config'
    config_file.write_text('[halfORM]\nhop_version = "0.17.0"\n')

    # Create release file with patches
    release_file = ReleaseFile('0.17.0', releases_dir)
    release_file.create_empty()
    release_file.add_patch('123-feature')
    release_file.add_patch('456-staged')
    release_file.move_to_staged('456-staged', 'commit456')

    # Mock Repo
    repo = Mock(spec=Repo)
    repo.base_dir = str(base_dir)
    repo.releases_dir = str(releases_dir)

    # Mock HGit
    repo.hgit = Mock()
    repo.hgit.branch = 'ho-release/0.17.0'
    repo.hgit.add = Mock()
    repo.hgit.mv = Mock()
    repo.hgit.commit = Mock()
    # The patch branch exists only on origin (not checked out in this clone)
    repo.hgit.fetch_from_origin = Mock()
    repo.hgit.branch_exists = Mock(return_value=False)
    repo.hgit.get_remote_branches = Mock(return_value=['origin/ho-patch/123-feature'])
    repo.hgit.rename_branch_with_remote = Mock()

    # Mock commit_and_sync
    repo.commit_and_sync_to_active_branches = Mock()

    # Create PatchManager
    pm = PatchManager(repo)

    return pm, repo, tmp_path, releases_dir, patches_dir


class TestDetachPatch:
    """Test PatchManager.detach_patch() method."""

    def test_detach_refuses_diverged_branch_before_any_change(self, patch_manager_for_detach):
        """A patch branch that diverged from origin cannot be renamed safely:
        nothing is changed."""
        pm, repo, tmp_path, releases_dir, patches_dir = patch_manager_for_detach
        repo.hgit.branch_exists = Mock(return_value=True)
        repo.hgit.is_branch_synced = Mock(return_value=(False, 'diverged'))

        with pytest.raises(PatchManagerError, match='diverged'):
            pm.detach_patch('123-feature')

        repo.commit_and_sync_to_active_branches.assert_not_called()
        repo.hgit.rename_branch_with_remote.assert_not_called()
        assert (patches_dir / '123-feature').exists()
        assert '123-feature' in ReleaseFile('0.17.0', releases_dir).get_patches()

    def test_detach_staged_patch_fails(self, patch_manager_for_detach):
        """Test that detaching a staged patch raises error."""
        pm, repo, tmp_path, releases_dir, patches_dir = patch_manager_for_detach

        with pytest.raises(PatchManagerError, match="Cannot detach staged"):
            pm.detach_patch('456-staged')

    def test_detach_detached_patch_fails(self, patch_manager_for_detach):
        """Test that detaching an already detached patch raises error."""
        pm, repo, tmp_path, releases_dir, patches_dir = patch_manager_for_detach

        # Manually mark as detached in status map
        pm._patch_status_map = {
            '789-orphan': {'status': 'detached', 'version': None}
        }

        with pytest.raises(PatchManagerError, match="already detached"):
            pm.detach_patch('789-orphan')

    def test_detach_nonexistent_patch_fails(self, patch_manager_for_detach):
        """Test that detaching unknown patch raises error."""
        pm, repo, tmp_path, releases_dir, patches_dir = patch_manager_for_detach

        with pytest.raises(PatchManagerError, match="not found"):
            pm.detach_patch('999-unknown')

class TestDetachExistingDestination:
    """#62: git mv into an existing Patches/detached/<id> nested the directory."""

    def test_detach_refuses_existing_detached_copy(self, patch_manager_for_detach):
        pm, repo, tmp_path, releases_dir, patches_dir = patch_manager_for_detach
        (patches_dir / 'detached' / '123-feature').mkdir()
        toml_before = (releases_dir / '0.17.0-patches.toml').read_text()

        with pytest.raises(PatchManagerError, match="two directories") as e:
            pm.detach_patch('123-feature')

        assert 'Patches/123-feature' in str(e.value)
        assert 'Patches/detached/123-feature' in str(e.value)
        assert 'Nothing was changed' in str(e.value)
        repo.hgit.mv.assert_not_called()
        repo.commit_and_sync_to_active_branches.assert_not_called()
        assert (releases_dir / '0.17.0-patches.toml').read_text() == toml_before


def test_move_into_existing_directory_refused(patch_manager_for_detach):
    """#62: `git mv` into an existing directory nests the source in it."""
    pm, repo, tmp_path, releases_dir, patches_dir = patch_manager_for_detach

    with pytest.raises(PatchManagerError, match="two directories"):
        pm._move_patch_directory(
            '456-staged', patches_dir / '123-feature', patches_dir / 'staged' / '456-staged')

    repo.hgit.mv.assert_not_called()
