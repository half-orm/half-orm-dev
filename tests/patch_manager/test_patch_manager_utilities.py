"""
Tests pour les méthodes utilitaires de PatchManager.

Module de test focalisé sur les méthodes utilitaires simples comme
get_patch_directory_path et delete_patch_directory.
"""

import pytest
from pathlib import Path

from half_orm_dev.patch_manager import (
    PatchManager,
    PatchManagerError
)


class TestGetPatchDirectoryPath:
    """Test patch directory path operations."""

    def test_get_patch_directory_path_valid_id(self, patch_manager):
        """Test getting path for valid patch ID."""
        patch_mgr, repo, temp_dir, patches_dir = patch_manager

        path = patch_mgr.get_patch_directory_path("456-user-auth")

        expected_path = patches_dir / "456-user-auth"
        assert path == expected_path
        assert isinstance(path, Path)

    def test_get_patch_directory_path_numeric_id(self, patch_manager):
        """Test getting path for numeric patch ID."""
        patch_mgr, repo, temp_dir, patches_dir = patch_manager

        path = patch_mgr.get_patch_directory_path("456")

        expected_path = patches_dir / "456"
        assert path == expected_path

    def test_get_patch_directory_path_complex_id(self, patch_manager):
        """Test getting path for complex patch ID with multiple hyphens."""
        patch_mgr, repo, temp_dir, patches_dir = patch_manager

        path = patch_mgr.get_patch_directory_path("456-user-auth-system")

        expected_path = patches_dir / "456-user-auth-system"
        assert path == expected_path

    def test_get_patch_directory_path_does_not_validate_existence(self, patch_manager):
        """Test that method doesn't validate directory existence."""
        patch_mgr, repo, temp_dir, patches_dir = patch_manager

        # Should return path even for nonexistent patch
        path = patch_mgr.get_patch_directory_path("nonexistent")

        expected_path = patches_dir / "nonexistent"
        assert path == expected_path
        assert not path.exists()  # Doesn't exist but method still returns path

    def test_get_patch_directory_path_empty_id(self, patch_manager):
        """Test getting path for empty patch ID."""
        patch_mgr, repo, temp_dir, patches_dir = patch_manager

        path = patch_mgr.get_patch_directory_path("")

        # Should return path to Patches directory itself
        expected_path = patches_dir / ""
        assert path == expected_path

    def test_get_patch_directory_path_whitespace_handling(self, patch_manager):
        """Test path generation handles whitespace correctly."""
        patch_mgr, repo, temp_dir, patches_dir = patch_manager

        # Should handle patch IDs with leading/trailing whitespace
        path = patch_mgr.get_patch_directory_path("  456-user-auth  ")

        # Path should be normalized (whitespace stripped)
        expected_path = patches_dir / "456-user-auth"
        assert path == expected_path


class TestUtilitieIntegration:
    """Test integration between utility methods."""

    def test_path_creates_valid_directories(self, patch_manager):
        """Test get_patch_directory_path returns valid paths for directory creation."""
        patch_mgr, repo, temp_dir, patches_dir = patch_manager

        # Create some patches using get_patch_directory_path
        patch_ids = ["123-first", "456-second", "789-third"]
        for patch_id in patch_ids:
            patch_path = patch_mgr.get_patch_directory_path(patch_id)
            patch_path.mkdir()
            (patch_path / "README.md").write_text(f"# {patch_id}")

        # Each patch should have valid path
        for patch_id in patch_ids:
            path = patch_mgr.get_patch_directory_path(patch_id)
            assert path.exists()
            assert path.is_dir()

    def test_path_normalization_consistency(self, patch_manager):
        """Test that path methods handle normalization consistently."""
        patch_mgr, repo, temp_dir, patches_dir = patch_manager

        # Test various forms of the same patch ID
        patch_id_variants = [
            "456-user-auth",
            " 456-user-auth ",
            "456-user-auth\n",
            "456-user-auth\t"
        ]

        # All variants should produce same path
        paths = [patch_mgr.get_patch_directory_path(pid) for pid in patch_id_variants]
        normalized_paths = [p.resolve() for p in paths]

        # All normalized paths should be identical
        assert len(set(str(p) for p in normalized_paths)) == 1

    def test_error_consistency_across_methods(self, patch_manager):
        """Test that error handling is consistent across utility methods."""
        patch_mgr, repo, temp_dir, patches_dir = patch_manager

        invalid_patch_ids = ["", "invalid@patch", "../../../etc", None]

        for invalid_id in invalid_patch_ids:
            if invalid_id is None:
                continue

            # Methods should raise similar errors for invalid IDs
            try:
                patch_mgr.get_patch_directory_path(invalid_id)
            except Exception as e1:
                try:
                    patch_mgr.delete_patch_directory(invalid_id, confirm=True)
                except Exception as e2:
                    # Error types should be consistent
                    assert type(e1) == type(e2) or issubclass(type(e1), PatchManagerError)
