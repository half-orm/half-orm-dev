"""
Tests for ReleaseManager hotfix workflow.

Focused on testing:
- reopen_for_hotfix(): Reopening production versions
- promote_to_hotfix(): Promoting hotfix to production
- _get_latest_label_number(): Calc, "hotfix"ulating next hotfix number
- HOTFIX marker in candidates.txt
"""

import pytest
from pathlib import Path
from unittest.mock import Mock, MagicMock, call

from half_orm_dev.release_manager import ReleaseManager, ReleaseManagerError


class TestReopenForHotfix:
    """Test reopen_for_hotfix() method."""

    @pytest.fixture
    def release_manager_with_tag(self, tmp_path):
        """Create ReleaseManager with mocked Git operations."""
        mock_repo = Mock()
        mock_repo.state_is_shared = False
        mock_repo.base_dir = str(tmp_path)

        # Create releases/ directory
        releases_dir = tmp_path / ".hop" / "releases"
        releases_dir.mkdir(parents=True, exist_ok=True)
        mock_repo.releases_dir = str(releases_dir)

        # Create model/schema-1.3.5.sql and symlink in .hop/model
        model_dir = tmp_path / ".hop" / "model"
        model_dir.mkdir(parents=True, exist_ok=True)
        mock_repo.model_dir = str(model_dir)

        schema_versioned = model_dir / "schema-1.3.5.sql"
        schema_versioned.write_text("-- VERSION: 1.3.5\n")
        schema_file = model_dir / "schema.sql"
        schema_file.symlink_to("schema-1.3.5.sql")

        # Mock HGit
        mock_hgit = Mock()
        mock_hgit.get_local_branches.return_value = []
        mock_hgit.tag_exists.return_value = True
        mock_hgit.branch_exists.return_value = False
        mock_hgit.list_tags.return_value = ["v1.3.5", "v1.3.4", "v1.3.3"]
        mock_repo.hgit = mock_hgit

        release_mgr = ReleaseManager(mock_repo)

        return release_mgr, releases_dir, mock_hgit, mock_repo

    def test_reopen_current_production_version(self, release_manager_with_tag):
        """Test reopening current production version (no version parameter)."""
        release_mgr, releases_dir, mock_hgit, mock_repo = release_manager_with_tag

        # Call without version parameter
        result = release_mgr.reopen_for_hotfix()

        # Verify correct version detected
        assert result['version'] == "1.3.5"
        assert result['branch'] == "ho-release/1.3.5"

        # Verify Git operations
        mock_hgit.tag_exists.assert_called_once_with("v1.3.5")
        mock_hgit.create_branch_from_tag.assert_called_once_with("ho-release/1.3.5", "v1.3.5")
        mock_hgit.push_branch.assert_called()
        mock_hgit.checkout.assert_called_with("ho-release/1.3.5")
        mock_repo.commit_and_sync_to_active_branches.assert_called_once()

        # Verify TOML file created
        toml_file = releases_dir / "1.3.5-patches.toml"
        assert toml_file.exists()

        # Verify file contains HOTFIX marker (as a comment or special section)
        # Note: The new TOML format should have an empty patches section
        from half_orm_dev.release_file import ReleaseFile
        release_file = ReleaseFile("1.3.5", releases_dir)
        patches = release_file.get_patches()
        assert len(patches) == 0  # No patches yet

    def test_reopen_after_a_hotfix(self, release_manager_with_tag):
        """After a hotfix, production is X.Y.Z.postN: X.Y.Z is reopened from vX.Y.Z.postN (#67)."""
        release_mgr, _, mock_hgit, mock_repo = release_manager_with_tag
        model_dir = Path(mock_repo.model_dir)
        (model_dir / "schema-1.3.5.post1.sql").write_text("-- 1.3.5.post1\n")
        (model_dir / "schema.sql").unlink()
        (model_dir / "schema.sql").symlink_to("schema-1.3.5.post1.sql")

        result = release_mgr.reopen_for_hotfix()

        assert result['branch'] == "ho-release/1.3.5"
        mock_hgit.tag_exists.assert_called_once_with("v1.3.5.post1")
        mock_hgit.create_branch_from_tag.assert_called_once_with(
            "ho-release/1.3.5", "v1.3.5.post1")

    def test_reopen_specific_version(self, release_manager_with_tag):
        """Test reopening specific version."""
        release_mgr, releases_dir, mock_hgit, _ = release_manager_with_tag

        # Mock tag exists for 1.3.4
        mock_hgit.tag_exists.return_value = True

        result = release_mgr.reopen_for_hotfix()

        # Verify correct version used
        assert result['version'] == "1.3.5"
        assert result['branch'] == "ho-release/1.3.5"

        # Verify tag checked
        mock_hgit.tag_exists.assert_called_with("v1.3.5")

        # Verify TOML file created
        toml_file = releases_dir / "1.3.5-patches.toml"
        assert toml_file.exists()

        # Verify empty patches
        from half_orm_dev.release_file import ReleaseFile
        release_file = ReleaseFile("1.3.5", releases_dir)
        patches = release_file.get_patches()
        assert len(patches) == 0

    def test_reopen_tag_does_not_exist(self, release_manager_with_tag):
        """Test error when production tag doesn't exist."""
        release_mgr, _, mock_hgit, _ = release_manager_with_tag

        # Tag doesn't exist
        mock_hgit.tag_exists.return_value = False
        mock_hgit.list_tags.return_value = ["v1.3.4", "v1.3.3"]

        with pytest.raises(ReleaseManagerError, match="Production tag v1.3.5 does not exist"):
            release_mgr.reopen_for_hotfix()

    def test_reopen_deletes_existing_branch(self, release_manager_with_tag):
        """Test deletes existing ho-release/X.Y.Z branch if exists."""
        release_mgr, releases_dir, mock_hgit, _ = release_manager_with_tag

        # Branch already exists
        mock_hgit.branch_exists.return_value = True

        result = release_mgr.reopen_for_hotfix()

        # Verify branch deletion
        mock_hgit.delete_branch.assert_called_once_with("ho-release/1.3.5", force=True)
        mock_hgit.delete_remote_branch.assert_called_once_with("ho-release/1.3.5")

        # Verify new branch created
        mock_hgit.create_branch_from_tag.assert_called_once_with("ho-release/1.3.5", "v1.3.5")

    def test_reopen_commit_message(self, release_manager_with_tag):
        """Test commit message format."""
        release_mgr, _, mock_hgit, mock_repo = release_manager_with_tag

        release_mgr.reopen_for_hotfix()

        # Verify commit message
        mock_repo.commit_and_sync_to_active_branches.assert_called_once()

    def test_reopen_return_values(self, release_manager_with_tag):
        """Test return dictionary structure."""
        release_mgr, releases_dir, _, _ = release_manager_with_tag

        result = release_mgr.reopen_for_hotfix()

        # Verify all return keys present
        assert 'version' in result
        assert 'branch' in result
        assert 'patches_file' in result

        # Verify values
        assert result['version'] == "1.3.5"
        assert result['branch'] == "ho-release/1.3.5"
        assert "1.3.5-patches.toml" in result['patches_file']


class TestPromoteToHotfix:
    """promote_to_hotfix(): the prod workflow (_promote) with X.Y.Z.postN."""

    @pytest.fixture
    def release_manager_hotfix_ready(self, tmp_path):
        """1.3.5 in production, reopened by `release hotfix`, one staged patch."""
        mock_repo = Mock()
        mock_repo.state_is_shared = False
        mock_repo.base_dir = str(tmp_path)
        model_dir = tmp_path / ".hop" / "model"
        model_dir.mkdir(parents=True)
        (model_dir / "schema-1.3.5.sql").write_text("-- 1.3.5\n")
        (model_dir / "schema.sql").symlink_to("schema-1.3.5.sql")
        mock_repo.model_dir = str(model_dir)

        releases_dir = tmp_path / ".hop" / "releases"
        releases_dir.mkdir(parents=True, exist_ok=True)
        mock_repo.releases_dir = str(releases_dir)

        from half_orm_dev.release_file import ReleaseFile
        release_file = ReleaseFile("1.3.5", releases_dir)
        release_file.create_empty()
        release_file.add_patch("42-fix")
        release_file.move_to_staged("42-fix", "commit42")

        mock_hgit = Mock()
        mock_hgit.get_local_branches.return_value = []
        mock_hgit.get_remote_branches.return_value = []
        mock_hgit.branch = "ho-release/1.3.5"
        mock_hgit._HGit__git_repo.tags = []
        mock_repo.hgit = mock_hgit

        release_mgr = ReleaseManager(mock_repo)
        release_mgr._apply_release_patches = Mock()

        return release_mgr, releases_dir, mock_hgit

    def test_promote_first_hotfix(self, release_manager_hotfix_ready):
        release_mgr, releases_dir, mock_hgit = release_manager_hotfix_ready

        result = release_mgr.promote_to_hotfix()

        assert result['version'] == "1.3.5"
        assert result['hotfix_tag'] == "v1.3.5.post1"
        assert result['branch'] == "ho-release/1.3.5"
        mock_hgit.merge.assert_called_once_with("ho-release/1.3.5", no_commit=True)
        mock_hgit.create_tag.assert_called_once_with("v1.3.5.post1", "Hotfix release %1.3.5.post1")
        mock_hgit.push_tag.assert_called_once_with("v1.3.5.post1")
        mock_hgit.commit.assert_any_call("-m", "[HOP] Promote hotfix %1.3.5.post1 to production")
        assert (releases_dir / "1.3.5.post1.txt").read_text() == "42-fix\n"
        assert not (releases_dir / "1.3.5-patches.toml").exists()

    def test_promote_writes_the_schema_of_the_hotfix(self, release_manager_hotfix_ready):
        """The hotfix is the new production: schema-X.Y.Z.postN.sql (#67)."""
        release_mgr, _, _ = release_manager_hotfix_ready
        database = release_mgr._repo.database

        release_mgr.promote_to_hotfix()

        database._generate_schema_sql.assert_called_once()
        assert database._generate_schema_sql.call_args.args[0] == "1.3.5.post1"

    def test_promote_records_the_hotfix_and_its_production_branch(self, release_manager_hotfix_ready):
        """The database records X.Y.Z.postN, ho-prod-X.Y.Z.postN is created (#68)."""
        release_mgr, _, mock_hgit = release_manager_hotfix_ready

        result = release_mgr.promote_to_hotfix()

        release_mgr._repo.database.register_release.assert_called_once_with(
            1, 3, 5, pre_release='post', pre_release_num='1')
        mock_hgit.create_branch_from_tag.assert_called_once_with(
            "ho-prod-1.3.5.post1", "v1.3.5.post1")
        mock_hgit.push_branch.assert_any_call("ho-prod-1.3.5.post1")
        assert result['prod_branch'] == "ho-prod-1.3.5.post1"

    def test_promote_second_hotfix(self, release_manager_hotfix_ready):
        release_mgr, releases_dir, mock_hgit = release_manager_hotfix_ready
        (releases_dir / "1.3.5.post1.txt").touch()

        result = release_mgr.promote_to_hotfix()

        assert result['hotfix_tag'] == "v1.3.5.post2"
        mock_hgit.create_tag.assert_called_once_with("v1.3.5.post2", "Hotfix release %1.3.5.post2")

    def test_promote_error_no_hotfix_in_progress(self, release_manager_hotfix_ready):
        """Without the TOML of the production version, there is no hotfix to promote."""
        release_mgr, releases_dir, _ = release_manager_hotfix_ready
        (releases_dir / "1.3.5-patches.toml").unlink()

        with pytest.raises(ReleaseManagerError, match="No hotfix in progress"):
            release_mgr.promote_to_hotfix()

    def test_promote_error_candidates_not_empty(self, release_manager_hotfix_ready):
        release_mgr, releases_dir, _ = release_manager_hotfix_ready
        from half_orm_dev.release_file import ReleaseFile
        release_file = ReleaseFile("1.3.5", releases_dir)
        release_file.add_patch("patch-001")
        release_file.add_patch("patch-002")

        with pytest.raises(ReleaseManagerError, match="Cannot promote hotfix: 2 candidate patch"):
            release_mgr.promote_to_hotfix()

    def test_promote_applies_the_patches_of_the_hotfix_only(self, release_manager_hotfix_ready):
        """The RCs of X.Y.Z are in production already: hotfix=True skips them."""
        release_mgr, _, _ = release_manager_hotfix_ready

        release_mgr.promote_to_hotfix()

        release_mgr._apply_release_patches.assert_called_once_with("1.3.5", hotfix=True)

    def test_promote_prod_ignores_the_hotfix_in_progress(self, release_manager_hotfix_ready):
        """With 1.3.5 reopened and 1.4.0 in preparation, promote prod promotes 1.4.0."""
        release_mgr, releases_dir, _ = release_manager_hotfix_ready
        from half_orm_dev.release_file import ReleaseFile
        ReleaseFile("1.4.0", releases_dir).create_empty()

        assert release_mgr._detect_version_to_promote('prod') == "1.4.0"
        assert release_mgr._detect_version_to_promote('rc') == "1.4.0"
        assert release_mgr._detect_version_to_promote('hotfix') == "1.3.5"


class TestDetermineHotfixNumber:
    """Test _get_latest_label_number() metho, "hotfix"d."""

    @pytest.fixture
    def release_manager_basic(self, tmp_path):
        """Create basic ReleaseManager."""
        mock_repo = Mock()
        mock_repo.state_is_shared = False
        mock_repo.base_dir = str(tmp_path)
        mock_repo.model_dir = str(tmp_path / ".hop" / "model")

        # Create releases/ directory
        releases_dir = tmp_path / ".hop" / "releases"
        releases_dir.mkdir(parents=True, exist_ok=True)
        mock_repo.releases_dir = releases_dir

        # Mock HGit
        mock_hgit = Mock()
        mock_hgit.get_local_branches.return_value = []
        mock_repo.hgit = mock_hgit

        release_mgr = ReleaseManager(mock_repo)

        return release_mgr, mock_hgit, mock_repo

    def test_no_existing_hotfix_returns_one(self, release_manager_basic):
        """Test returns 1 when no hotfix exists for version."""
        release_mgr, mock_hgit, mock_repo = release_manager_basic

        # No hotfix tags
        mock_hgit.list_tags.return_value = ["v1.3.5", "v1.3.4"]

        hotfix_num = release_mgr._get_latest_label_number("1.3.5", "post")

        assert hotfix_num == 1

    def test_hotfix1_exists_returns_two(self, release_manager_basic):
        """Test returns 2 when hotfix1 exists."""
        release_mgr, mock_hgit, mock_repo = release_manager_basic

        mock_hgit.list_tags.return_value = ["v1.3.5", "v1.3.5.post1"]
        (mock_repo.releases_dir / "1.3.5.post1.txt").touch()

        hotfix_num = release_mgr._get_latest_label_number("1.3.5", "post")

        assert hotfix_num == 2

    def test_multiple_hotfixes_returns_max_plus_one(self, release_manager_basic):
        """Test returns max hotfix number + 1."""
        release_mgr, mock_hgit, mock_repo = release_manager_basic

        mock_hgit.list_tags.return_value = [
            "v1.3.5",
            "v1.3.5.post1",
            "v1.3.5.post2",
            "v1.3.5.post3"
        ]
        (mock_repo.releases_dir / "1.3.5.post3.txt").touch()

        hotfix_num = release_mgr._get_latest_label_number("1.3.5", "post")

        assert hotfix_num == 4

    def test_ignores_different_version_hotfixes(self, release_manager_basic):
        """Test ignores hotfix tags of different versions."""
        release_mgr, mock_hgit, mock_repo = release_manager_basic

        (mock_repo.releases_dir / "1.3.4.post1.txt").touch()
        (mock_repo.releases_dir / "1.3.4.post2.txt").touch()
        (mock_repo.releases_dir / "1.4.0.post1.txt").touch()
        (mock_repo.releases_dir / "1.3.5.txt").touch()

        hotfix_num = release_mgr._get_latest_label_number("1.3.5", "post")

        # Should return 1 (other versions ignored)
        assert hotfix_num == 1

    def test_handles_double_digit_hotfix_numbers(self, release_manager_basic):
        """Test handles hotfix numbers >= 10."""
        release_mgr, mock_hgit, mock_repo = release_manager_basic

        _ = [(mock_repo.releases_dir / f"1.3.5.post{i}.txt").touch() for i in range(1, 15)]

        hotfix_num = release_mgr._get_latest_label_number("1.3.5", "post")

        assert hotfix_num == 15

    def test_ignores_non_hotfix_files(self, release_manager_basic):
        """Test ignores RC and other files."""
        release_mgr, mock_hgit, mock_repo = release_manager_basic

        (mock_repo.releases_dir / "1.3.5.txt").touch()
        (mock_repo.releases_dir / "1.3.5-rc1.txt").touch()
        (mock_repo.releases_dir / "1.3.5-rc2.txt").touch()
        (mock_repo.releases_dir / "1.3.4.txt").touch()

        hotfix_num = release_mgr._get_latest_label_number("1.3.5", "post")

        # Should return 1 (no hotfixes found)
        assert hotfix_num == 1

    def test_different_versions_independent(self, release_manager_basic):
        """Test hotfix numbering is independent per version."""
        release_mgr, mock_hgit, mock_repo = release_manager_basic

        # Version 1.3.5 has hotfix1, hotfix2
        # Version 1.4.0 has hotfix1
        mock_hgit.list_tags.return_value = [
            "v1.3.5.post1",
            "v1.3.5.post2",
            "v1.4.0.post1"
        ]

        # Check 1.3.5 → should be 3
        (mock_repo.releases_dir / "1.3.5.post1.txt").touch()
        (mock_repo.releases_dir / "1.3.5.post2.txt").touch()
        (mock_repo.releases_dir / "1.4.0.post1.txt").touch()
        assert release_mgr._get_latest_label_number("1.3.5", "post") == 3

        # Mock different tag list for 1.4.0
        mock_hgit.list_tags.return_value = [
            "v1.3.5.post1",
            "v1.3.5.post2",
            "v1.4.0.post1"
        ]

        # Check 1.4.0 → should be 2
        assert release_mgr._get_latest_label_number("1.4.0", "post") == 2

        # Check new version → should be 1
        assert release_mgr._get_latest_label_number("1.5.0", "post") == 1


class TestHotfixTomlFile:
    """Test TOML file creation for hotfix releases."""

    @pytest.fixture
    def release_manager_with_tag(self, tmp_path):
        """Create ReleaseManager for testing TOML file."""
        mock_repo = Mock()
        mock_repo.state_is_shared = False
        mock_repo.base_dir = str(tmp_path)

        # Create releases/ directory
        releases_dir = tmp_path / ".hop" / "releases"
        releases_dir.mkdir(parents=True, exist_ok=True)
        mock_repo.releases_dir = str(releases_dir)

        # Create model/schema-1.3.5.sql and symlink in .hop/model
        model_dir = tmp_path / ".hop" / "model"
        model_dir.mkdir(parents=True, exist_ok=True)
        mock_repo.model_dir = str(model_dir)

        schema_versioned = model_dir / "schema-1.3.5.sql"
        schema_versioned.write_text("-- VERSION: 1.3.5\n")
        schema_file = model_dir / "schema.sql"
        schema_file.symlink_to("schema-1.3.5.sql")

        # Mock HGit
        mock_hgit = Mock()
        mock_hgit.get_local_branches.return_value = []
        mock_hgit.tag_exists.return_value = True
        mock_hgit.branch_exists.return_value = False
        mock_repo.hgit = mock_hgit

        release_mgr = ReleaseManager(mock_repo)

        return release_mgr, releases_dir

    def test_toml_file_created(self, release_manager_with_tag):
        """Test TOML patches file is created for hotfix."""
        release_mgr, releases_dir = release_manager_with_tag

        release_mgr.reopen_for_hotfix()

        toml_file = releases_dir / "1.3.5-patches.toml"
        assert toml_file.exists()

    def test_toml_file_empty_patches(self, release_manager_with_tag):
        """Test TOML file has empty patches section initially."""
        release_mgr, releases_dir = release_manager_with_tag

        release_mgr.reopen_for_hotfix()

        from half_orm_dev.release_file import ReleaseFile
        release_file = ReleaseFile("1.3.5", releases_dir)
        patches = release_file.get_patches()

        # Verify no patches initially
        assert len(patches) == 0

    def test_hotfix_indicated_by_branch_not_marker(self, release_manager_with_tag):
        """Test hotfix is distinguished by ho-release/X.Y.Z branch, not a marker."""
        release_mgr, releases_dir = release_manager_with_tag

        result = release_mgr.reopen_for_hotfix()

        # Hotfix development is indicated by being on ho-release/X.Y.Z branch
        assert result['branch'] == "ho-release/1.3.5"

        # No special marker needed in TOML file
        from half_orm_dev.release_file import ReleaseFile
        release_file = ReleaseFile("1.3.5", releases_dir)

        # Just an empty patches list, no marker
        assert release_file.get_patches() == []
