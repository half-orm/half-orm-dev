"""
Tests for PatchManager.create_patch() integration and edge cases.

Focused on testing:
- Complete workflow (validation → creation → checkout)
- Integration between all components
- Edge cases and error scenarios
- Cleanup on failure
"""

import pytest
from pathlib import Path
from unittest.mock import Mock, patch, call
from git.exc import GitCommandError

from half_orm_dev.patch_manager import PatchManager, PatchManagerError, PatchStructureError


class TestCreatePatchIntegration:
    """Test complete workflow and integration scenarios."""

    def test_create_patch_stops_on_validation_error(self, patch_manager, mock_hgit_complete):
        """Test that workflow stops at validation errors."""
        patch_mgr, repo, temp_dir, patches_dir = patch_manager

        # Mock HGit with invalid context (wrong branch)
        repo.hgit = mock_hgit_complete
        repo.hgit.branch = "ho-prod"

        # Should fail at validation
        with pytest.raises(PatchManagerError, match="Must be on ho-release/X.Y.Z branch to create patch."):
            patch_mgr.create_patch("456-user-auth")

        # Git operations should NOT be called
        mock_hgit_complete.checkout.assert_not_called()

        # Directory should NOT be created
        expected_dir = patches_dir / "456-user-auth"
        assert not expected_dir.exists()

    def test_create_patch_cleanup_on_directory_creation_failure(self, patch_manager):
        """Test cleanup when directory creation fails after branch creation."""
        patch_mgr, repo, temp_dir, patches_dir = patch_manager

        # Mock HGit for valid context
        mock_hgit = Mock()
        mock_hgit.branch = "ho-prod"
        mock_hgit.repos_is_clean.return_value = True
        mock_hgit.checkout = Mock()
        repo.hgit = mock_hgit

        # Make patches_dir read-only to cause creation failure
        patches_dir.chmod(0o444)

        try:
            # Should fail on directory creation
            with pytest.raises(PatchManagerError):
                patch_mgr.create_patch("456-user-auth")

            # Branch should be deleted (cleanup)
            # This would require checking git branch deletion was called
            # Implementation detail: depends on cleanup strategy

        finally:
            # Restore permissions
            patches_dir.chmod(0o755)

    def test_create_patch_very_long_patch_id(self, patch_manager):
        """Test handling of very long patch IDs."""
        patch_mgr, repo, temp_dir, patches_dir = patch_manager

        # Mock HGit for valid context
        mock_hgit = Mock()
        mock_hgit.branch = "ho-prod"
        mock_hgit.repos_is_clean.return_value = True
        mock_hgit.checkout = Mock()
        repo.hgit = mock_hgit

        # Very long but valid patch ID
        long_id = "456-" + "-".join(["word"] * 50)  # Very long ID

        # Should handle long IDs (or raise appropriate error if too long)
        try:
            result = patch_mgr.create_patch(long_id)
            # If accepted, verify it works
            assert result['patch_id'] == long_id
        except PatchManagerError:
            # If rejected, that's also valid behavior
            pass

    def test_create_patch_idempotency_check(self, patch_manager, mock_hgit_complete):
        """Test that create_patch is not idempotent (fails on duplicate)."""
        patch_mgr, repo, temp_dir, patches_dir = patch_manager

        # Mock HGit for valid context
        repo.hgit = mock_hgit_complete

        # Create patch first time
        result1 = patch_mgr.create_patch("456-user-auth")
        assert result1['patch_id'] == "456-user-auth"

        # Reset to ho-prod
        mock_hgit_complete.branch = "ho-prod"

        # Second attempt should fail (not idempotent)
        with pytest.raises(PatchManagerError):
            patch_mgr.create_patch("456-user-auth")

