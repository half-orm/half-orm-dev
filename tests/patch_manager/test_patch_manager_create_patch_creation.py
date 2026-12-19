"""
Tests for PatchManager.create_patch() creation logic.

Focused on testing creation operations:
- _create_git_branch(): Create ho-patch/xxx branch
- _checkout_branch(): Checkout to new branch
- Patches/xxx/ directory creation
- Return value structure
"""

import pytest
from pathlib import Path
from unittest.mock import Mock, patch
from git.exc import GitCommandError

from half_orm_dev.patch_manager import PatchManager, PatchManagerError


class TestCreatePatchCreation:
    """Test creation logic for create_patch operation."""

    def test_create_patch_returns_correct_structure(self, patch_manager, mock_hgit_complete):
        """Test create_patch returns correct result structure."""
        patch_mgr, repo, temp_dir, patches_dir = patch_manager

        # ✅ Use complete mock
        repo.hgit = mock_hgit_complete

        # Create patch
        result = patch_mgr.create_patch("456-user-auth")

        # Check result structure
        assert 'patch_id' in result
        assert 'branch_name' in result
        assert 'patch_dir' in result
        assert 'on_branch' in result

        assert result['patch_id'] == "456-user-auth"
        assert result['branch_name'] == "ho-patch/456-user-auth"
        assert isinstance(result['patch_dir'], Path)

