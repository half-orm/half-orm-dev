"""
Tests for PatchManager remote validation and patch ID reservation.

Focused on testing:
- _validate_has_remote(): Remote configuration validation
- _push_branch_to_reserve_id(): Branch push for ID reservation
- Integration with create_patch() workflow
"""

import pytest
from pathlib import Path
from unittest.mock import Mock, patch, call
from git.exc import GitCommandError

from half_orm_dev.patch_manager import PatchManager, PatchManagerError


class TestPatchManagerRemoteValidation:
    """Test remote validation and patch ID reservation."""

    def test_validate_has_remote_success(self, patch_manager):
        """Test validation passes when remote is configured."""
        patch_mgr, repo, temp_dir, patches_dir = patch_manager

        # Mock HGit to return True for has_remote
        mock_hgit = Mock()
        mock_hgit.has_remote.return_value = True
        repo.hgit = mock_hgit

        # Should not raise any exception
        patch_mgr.patch_create._validate_has_remote()

    def test_validate_has_remote_no_remote(self, patch_manager):
        """Test validation fails when no remote configured."""
        patch_mgr, repo, temp_dir, patches_dir = patch_manager

        # Mock HGit to return False for has_remote
        mock_hgit = Mock()
        mock_hgit.has_remote.return_value = False
        repo.hgit = mock_hgit

        # Should raise PatchManagerError with clear message
        with pytest.raises(PatchManagerError, match="No git remote configured"):
            patch_mgr.patch_create._validate_has_remote()

        # Error message should mention global uniqueness
        with pytest.raises(PatchManagerError, match="globally unique"):
            patch_mgr.patch_create._validate_has_remote()

        # Error message should suggest solution
        with pytest.raises(PatchManagerError, match="git remote add origin"):
            patch_mgr.patch_create._validate_has_remote()

    def test_create_patch_validates_remote_before_branch_creation(self, patch_manager, mock_hgit_complete):
        """Test that remote validation happens before branch creation."""
        patch_mgr, repo, temp_dir, patches_dir = patch_manager

        # Mock HGit with no remote
        mock_hgit_complete.repos_is_clean.return_value = True
        mock_hgit_complete.has_remote.return_value = False  # No remote
        repo.hgit = mock_hgit_complete

        # Should fail on remote validation before creating branch
        with pytest.raises(PatchManagerError, match="No git remote configured"):
            patch_mgr.create_patch("456")

        # Branch creation should NOT be called
        assert not mock_hgit_complete.checkout.called

    def test_create_patch_validation_order_with_remote(self, patch_manager, mock_hgit_complete):
        """Test validation order includes remote check."""
        patch_mgr, repo, temp_dir, patches_dir = patch_manager

        # Mock HGit: wrong branch, dirty repo, no remote
        mock_hgit_complete.branch = "main"
        mock_hgit_complete.repos_is_clean.return_value = False
        mock_hgit_complete.has_remote.return_value = False
        repo.hgit = mock_hgit_complete

        # Should fail on branch validation first
        with pytest.raises(PatchManagerError, match="Must be on ho-release/X.Y.Z branch to create patch."):
            patch_mgr.create_patch("456")

