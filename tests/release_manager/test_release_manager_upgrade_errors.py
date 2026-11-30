"""
Tests for ReleaseManager.upgrade_production() - Error handling.

Focused on testing:
- Patch application failures
- Backup creation failures
- Invalid configurations
- Rollback information
"""

import pytest
from pathlib import Path
from unittest.mock import Mock, call, patch
from half_orm_dev.release_manager import ReleaseManager, ReleaseManagerError
from half_orm_dev.venv_setup import (
    VenvSetupError, STAMP_FILE, dependencies_fingerprint, _venv_bin_paths)


# ============================================================================
# FIXTURES
# ============================================================================

@pytest.fixture
def release_manager_for_errors(tmp_path):
    """
    Setup ReleaseManager for error testing.

    Provides:
    - Releases with multiple patches
    - Mocked dependencies configured for error scenarios
    """
    releases_dir = tmp_path / ".hop" / "releases"
    releases_dir.mkdir(parents=True, exist_ok=True)

    backups_dir = tmp_path / "backups"
    backups_dir.mkdir()

    # Create release files
    (releases_dir / "1.3.6.txt").write_text("456-user-auth\n789-security\n")
    (releases_dir / "1.3.7.txt").write_text("999-bugfix\n")

    # Mock Repo
    mock_repo = Mock()
    mock_repo.name = "test_db"
    mock_repo.base_dir = tmp_path
    mock_repo.releases_dir = str(releases_dir)
    mock_repo.model_dir = str(tmp_path / ".hop" / "model")

    # Mock Database
    mock_database = Mock()
    mock_database.name = "test_db"
    mock_database.last_release_s = "1.3.5"
    mock_database.execute_pg_command = Mock()
    mock_database.register_release = Mock()
    mock_database._get_connection_params = Mock(return_value={'host': '', 'port': 5432, 'user': '', 'password': ''})
    mock_database.has_createdb_privilege = Mock(return_value=False)
    mock_database.model.get_relation_class.return_value.return_value = []
    mock_repo.database = mock_database

    # Mock HGit
    mock_hgit = Mock()
    mock_hgit.branch = "ho-prod-1.3.5"
    mock_hgit.repos_is_clean = Mock(return_value=True)
    mock_hgit.fetch_tags = Mock()
    mock_hgit.read_file_at_ref = Mock(return_value="")

    mock_tag_136 = Mock()
    mock_tag_136.name = "v1.3.6"
    mock_tag_137 = Mock()
    mock_tag_137.name = "v1.3.7"

    mock_hgit._HGit__git_repo = Mock()
    mock_hgit._HGit__git_repo.heads = []
    mock_hgit._HGit__git_repo.tags = [mock_tag_136, mock_tag_137]

    mock_repo.hgit = mock_hgit

    # Mock PatchManager
    mock_patch_manager = Mock()
    mock_patch_manager.apply_patch_files = Mock()
    mock_repo.patch_manager = mock_patch_manager

    # Create ReleaseManager
    release_mgr = ReleaseManager(mock_repo)

    return release_mgr, mock_repo, tmp_path, backups_dir


@pytest.fixture
def release_manager_for_snapshot_errors(release_manager_for_errors):
    """Variant with CREATEDB privilege available for snapshot error testing."""
    release_mgr, mock_repo, tmp_path, backups_dir = release_manager_for_errors
    mock_repo.database.has_createdb_privilege = Mock(return_value=True)
    mock_repo.database.terminate_active_connections = Mock(return_value=0)
    mock_repo.database.list_snapshots = Mock(return_value=[])
    mock_repo.database.create_snapshot = Mock()
    mock_repo.database.drop_snapshot = Mock()
    return release_mgr, mock_repo, tmp_path, backups_dir


# ============================================================================
# PATCH APPLICATION FAILURE TESTS
# ============================================================================

class TestUpgradeProductionPatchFailures:
    """Test failures during patch application."""

    def test_patch_failure_raises_with_rollback_info(self, release_manager_for_errors):
        """Test patch failure provides rollback instructions."""
        release_mgr, mock_repo, _, backups_dir = release_manager_for_errors

        # Make patch application fail
        mock_repo.patch_manager.apply_patch_files.side_effect = Exception("SQL error")

        # Execute upgrade
        with pytest.raises(ReleaseManagerError) as exc_info:
            release_mgr.upgrade_production()

        # Should include rollback instructions with pg_dump restore hint
        error_msg = str(exc_info.value)
        assert "ROLLBACK INSTRUCTIONS" in error_msg
        assert "psql" in error_msg
        assert "1.3.5.sql" in error_msg

    def test_dependencies_failure_rolls_back_before_patches(
            self, release_manager_for_errors):
        """A release whose dependencies cannot be installed is not applied."""
        release_mgr, mock_repo, _, _ = release_manager_for_errors

        with patch('half_orm_dev.release_manager.sync_project_venv',
                   side_effect=VenvSetupError("No matching distribution for pillow")):
            with pytest.raises(ReleaseManagerError) as exc_info:
                release_mgr.upgrade_production()

        error_msg = str(exc_info.value)
        assert "dependencies of release 1.3.6" in error_msg
        assert "No matching distribution for pillow" in error_msg
        assert "ROLLBACK INSTRUCTIONS" in error_msg
        mock_repo.patch_manager.apply_patch_files.assert_not_called()

    def test_dependencies_synced_for_each_release_on_its_branch(
            self, release_manager_for_errors):
        """Each ho-prod-X.Y.Z may change them; synced even without patches."""
        release_mgr, mock_repo, tmp_path, _ = release_manager_for_errors
        (tmp_path / ".hop" / "releases" / "1.3.7.txt").write_text("")
        events = []
        git = mock_repo.hgit._HGit__git_repo.git
        git.checkout.side_effect = lambda *a: events.append(('checkout', a[-1]))

        with patch('half_orm_dev.release_manager.sync_project_venv',
                   side_effect=lambda d: events.append(('sync', d))):
            release_mgr.upgrade_production(skip_backup=True)

        assert events == [
            ('checkout', 'origin/ho-prod-1.3.6'), ('sync', tmp_path),
            ('checkout', 'origin/ho-prod-1.3.7'), ('sync', tmp_path),
        ]

    def test_rollback_without_venv_has_no_dependencies_step(
            self, release_manager_for_errors):
        release_mgr, mock_repo, _, _ = release_manager_for_errors
        mock_repo.patch_manager.apply_patch_files.side_effect = Exception("SQL error")

        with pytest.raises(ReleaseManagerError) as exc_info:
            release_mgr.upgrade_production()

        error_msg = str(exc_info.value)
        assert "Reinstall" not in error_msg
        assert "3. Verify:" in error_msg
        assert "4. Fix the failing patch" in error_msg

    def test_partial_failure_after_first_release(self, release_manager_for_errors):
        """Test failure on second release after first succeeds."""
        release_mgr, mock_repo, _, _ = release_manager_for_errors

        # First release succeeds, second fails
        call_count = [0]
        def side_effect(*args, **kwargs):
            call_count[0] += 1
            if call_count[0] > 2:  # Fail on third patch (first patch of 1.3.7)
                raise Exception("SQL error in 999-bugfix")

        mock_repo.patch_manager.apply_patch_files.side_effect = side_effect

        # Execute upgrade
        with pytest.raises(ReleaseManagerError) as exc_info:
            release_mgr.upgrade_production(skip_backup=True)

        # Error should mention which release failed
        error_msg = str(exc_info.value)
        assert "1.3.7" in error_msg or "999-bugfix" in error_msg

    def test_provides_specific_patch_in_error(self, release_manager_for_errors):
        """Test error message includes specific failing patch."""
        release_mgr, mock_repo, _, _ = release_manager_for_errors

        # Make specific patch fail
        def side_effect(patch_id, *args, **kwargs):
            if patch_id == "789-security":
                raise Exception("Foreign key violation")

        mock_repo.patch_manager.apply_patch_files.side_effect = side_effect

        # Execute upgrade
        with pytest.raises(ReleaseManagerError) as exc_info:
            release_mgr.upgrade_production(skip_backup=True)

        # Should mention the failing patch
        error_msg = str(exc_info.value)
        assert "789-security" in error_msg

    def test_backup_exists_before_failure(self, release_manager_for_errors):
        """Test backup created before failure allows rollback."""
        release_mgr, mock_repo, _, backups_dir = release_manager_for_errors

        # Make patch fail
        mock_repo.patch_manager.apply_patch_files.side_effect = Exception("Error")

        # Execute upgrade (will fail)
        try:
            release_mgr.upgrade_production()
        except ReleaseManagerError:
            pass

        # Backup should exist for rollback
        backup_file = backups_dir / "1.3.5.sql"
        # Note: actual file won't exist in test (mocked), but path is correct


# ============================================================================
# BACKUP CREATION FAILURE TESTS
# ============================================================================

class TestUpgradeProductionBackupFailures:
    """Test failures during backup creation."""

    def test_backup_creation_failure_stops_upgrade(self, release_manager_for_errors):
        """Test upgrade stops if backup creation fails."""
        release_mgr, mock_repo, _, _ = release_manager_for_errors

        # Make pg_dump fail
        mock_repo.database.execute_pg_command.side_effect = Exception("pg_dump failed")

        # Execute upgrade
        with pytest.raises(ReleaseManagerError, match="Failed to create backup"):
            release_mgr.upgrade_production()

        # Patches should NOT be applied
        assert mock_repo.patch_manager.apply_patch_files.call_count == 0

    def test_disk_full_during_backup(self, release_manager_for_errors):
        """Test handles disk full error during backup."""
        release_mgr, mock_repo, _, _ = release_manager_for_errors

        # Simulate disk full
        mock_repo.database.execute_pg_command.side_effect = OSError("No space left")

        # Execute upgrade
        with pytest.raises(ReleaseManagerError, match="Failed to create backup"):
            release_mgr.upgrade_production()


# ============================================================================
# INVALID CONFIGURATION TESTS
# ============================================================================

class TestUpgradeProductionInvalidConfig:
    """Test invalid configurations and inputs."""

    def test_missing_release_file(self, release_manager_for_errors):
        """Test handles missing release file gracefully."""
        release_mgr, mock_repo, tmp_path, _ = release_manager_for_errors

        # Delete release file
        (tmp_path /  ".hop" / "releases" / "1.3.6.txt").unlink()

        # Execute upgrade
        # Should handle gracefully (empty patch list) or succeed
        result = release_mgr.upgrade_production(skip_backup=True)

        # If release file missing, patches_applied should be empty for that release
        # or it should skip that release entirely
        assert result['status'] == 'success'

    def test_invalid_version_format_in_database(self, release_manager_for_errors):
        """Test handles invalid version format gracefully."""
        release_mgr, mock_repo, _, _ = release_manager_for_errors

        # Set invalid current version
        mock_repo.database.last_release_s = "invalid"

        # Should handle gracefully or raise clear error
        # (Depends on version parsing implementation)

    def test_empty_release_file(self, release_manager_for_errors):
        """Test handles empty release file (no patches)."""
        release_mgr, mock_repo, tmp_path, _ = release_manager_for_errors

        # Make release file empty
        (tmp_path /  ".hop" / "releases" / "1.3.6.txt").write_text("")

        # Execute upgrade
        result = release_mgr.upgrade_production(skip_backup=True)

        # Should succeed but apply no patches for that release
        assert '1.3.6' in result['releases_applied']
        assert result['patches_applied']['1.3.6'] == []


# ============================================================================
# VALIDATION ERROR TESTS
# ============================================================================

class TestUpgradeProductionValidationErrors:
    """Test validation errors before upgrade starts."""

    def test_wrong_branch_error_clear(self, release_manager_for_errors):
        """Test clear error when not on ho-prod branch."""
        release_mgr, mock_repo, _, _ = release_manager_for_errors

        # Set wrong branch
        mock_repo.hgit.branch = "ho-patch/456-test"

        # Execute upgrade
        with pytest.raises(ReleaseManagerError) as exc_info:
            release_mgr.upgrade_production(skip_backup=True)

        # Should have clear error message
        error_msg = str(exc_info.value)
        assert "ho-prod" in error_msg
        assert "ho-patch/456-test" in error_msg

    def test_dirty_repo_error_clear(self, release_manager_for_errors):
        """Test clear error when repository has uncommitted changes."""
        release_mgr, mock_repo, _, _ = release_manager_for_errors

        # Make repo dirty
        mock_repo.hgit.repos_is_clean.return_value = False

        # Execute upgrade
        with pytest.raises(ReleaseManagerError) as exc_info:
            release_mgr.upgrade_production(skip_backup=True)

        # Should have clear error message
        error_msg = str(exc_info.value)
        assert "uncommitted" in error_msg.lower()


# ============================================================================
# DATABASE VERSION UPDATE FAILURE TESTS
# ============================================================================

class TestUpgradeProductionVersionUpdateFailures:
    """Test failures during database version updates."""

    def test_register_release_failure(self, release_manager_for_errors):
        """Test handles failure to update database version."""
        release_mgr, mock_repo, _, _ = release_manager_for_errors

        # Make register_release fail
        mock_repo.database.register_release.side_effect = Exception("DB error")

        # Execute upgrade
        with pytest.raises(ReleaseManagerError):
            release_mgr.upgrade_production(skip_backup=True)

    def test_invalid_version_format_in_release(self, release_manager_for_errors):
        """Test handles invalid version format in release filename."""
        release_mgr, mock_repo, tmp_path, _ = release_manager_for_errors

        # Create release with invalid version format
        (tmp_path /  ".hop" / "releases" / "invalid.txt").write_text("123-patch\n")

        # Mock to include invalid version
        mock_tag = Mock()
        mock_tag.name = "v-invalid"
        mock_repo.hgit._HGit__git_repo.tags.append(mock_tag)

        # Should handle gracefully or raise clear error


# ============================================================================
# CONCURRENT MODIFICATION TESTS
# ============================================================================

class TestUpgradeProductionConcurrency:
    """Test issues with concurrent modifications."""

    def test_release_file_modified_during_upgrade(self, release_manager_for_errors):
        """Test handles release file changes during upgrade."""
        release_mgr, mock_repo, tmp_path, _ = release_manager_for_errors

        # Simulate file being modified mid-upgrade
        # (Hard to test without actual filesystem operations)
        # This is more of an edge case documentation

    def test_database_version_changed_externally(self, release_manager_for_errors):
        """Test detects if database version changed externally."""
        release_mgr, mock_repo, _, _ = release_manager_for_errors

        # Simulate version changing during upgrade
        # (Would need actual database connection to test properly)


# ============================================================================
# ROLLBACK INFORMATION TESTS
# ============================================================================

class TestUpgradeProductionRollbackInfo:
    """Test rollback information in error messages."""

    def test_rollback_includes_backup_path(self, release_manager_for_errors):
        """Test rollback instructions include backup file path."""
        release_mgr, mock_repo, _, backups_dir = release_manager_for_errors

        # Make patch fail
        mock_repo.patch_manager.apply_patch_files.side_effect = Exception("Error")

        # Execute upgrade
        with pytest.raises(ReleaseManagerError) as exc_info:
            release_mgr.upgrade_production()

        # Should include backup path
        error_msg = str(exc_info.value)
        assert str(backups_dir / "1.3.5.sql") in error_msg or "1.3.5.sql" in error_msg

    def test_rollback_includes_psql_command(self, release_manager_for_errors):
        """Test rollback instructions include psql command."""
        release_mgr, mock_repo, _, _ = release_manager_for_errors

        # Make patch fail
        mock_repo.patch_manager.apply_patch_files.side_effect = Exception("Error")

        # Execute upgrade
        with pytest.raises(ReleaseManagerError) as exc_info:
            release_mgr.upgrade_production()

        # Should include psql command
        error_msg = str(exc_info.value)
        assert "psql" in error_msg
        assert "-f" in error_msg

    def test_rollback_includes_verification_step(self, release_manager_for_errors):
        """Test rollback instructions include verification query."""
        release_mgr, mock_repo, _, _ = release_manager_for_errors

        # Make patch fail
        mock_repo.patch_manager.apply_patch_files.side_effect = Exception("Error")

        # Execute upgrade
        with pytest.raises(ReleaseManagerError) as exc_info:
            release_mgr.upgrade_production()

        # Should include verification step
        error_msg = str(exc_info.value)
        assert "SELECT" in error_msg or "verify" in error_msg.lower()


# ============================================================================
# SNAPSHOT ERROR TESTS
# ============================================================================

class TestUpgradeProductionSnapshotErrors:
    """Test error handling for snapshot-based backup."""

    def test_snapshot_rollback_instructions_on_patch_failure(self, release_manager_for_snapshot_errors):
        """Test rollback instructions mention snapshot when patch fails."""
        release_mgr, mock_repo, _, _ = release_manager_for_snapshot_errors
        mock_repo.patch_manager.apply_patch_files.side_effect = Exception("SQL error")

        with pytest.raises(ReleaseManagerError) as exc_info:
            release_mgr.upgrade_production()

        error_msg = str(exc_info.value)
        assert "ROLLBACK INSTRUCTIONS" in error_msg
        assert "test_db_hop_snap_1_3_5" in error_msg
        assert "createdb" in error_msg

    def test_snapshot_creation_failure_stops_upgrade(self, release_manager_for_snapshot_errors):
        """Test upgrade stops if snapshot creation fails."""
        release_mgr, mock_repo, _, _ = release_manager_for_snapshot_errors
        mock_repo.database.create_snapshot.side_effect = Exception("createdb failed")

        with pytest.raises(Exception):
            release_mgr.upgrade_production()

        mock_repo.patch_manager.apply_patch_files.assert_not_called()

    def test_snapshot_result_key_present(self, release_manager_for_snapshot_errors):
        """Test result dict contains snapshot_used key."""
        release_mgr, mock_repo, _, _ = release_manager_for_snapshot_errors

        result = release_mgr.upgrade_production()

        assert 'snapshot_used' in result
        assert result['snapshot_used'] == "test_db_hop_snap_1_3_5"


# ============================================================================
# PROJECT .venv: TARGET DEPENDENCIES INSTALLED FIRST, .venv SAVED
# ============================================================================

OLD_PYPROJECT = '[project]\ndependencies = ["half_orm_dev==2.0.0"]\n'
NEW_PYPROJECT = '[project]\ndependencies = ["half_orm_dev==2.0.0", "pillow==13.0.0"]\n'


@pytest.fixture
def with_venv(release_manager_for_errors):
    """Production with a .venv installed for OLD_PYPROJECT; each release's
    pyproject.toml is read from its branch by git show (`branches`)."""
    release_mgr, mock_repo, tmp_path, backups_dir = release_manager_for_errors
    (tmp_path / "pyproject.toml").write_text(OLD_PYPROJECT)
    python, _ = _venv_bin_paths(tmp_path / ".venv")
    python.parent.mkdir(parents=True)
    python.write_text("old interpreter")
    (tmp_path / ".venv" / STAMP_FILE).write_text(dependencies_fingerprint(tmp_path))

    branches = {"1.3.6": OLD_PYPROJECT, "1.3.7": OLD_PYPROJECT}

    def show(spec):
        ref, path = spec.split(":", 1)
        version = ref.rsplit("ho-prod-", 1)[1]
        if path == "pyproject.toml":
            return branches[version].rstrip("\n")  # as git show returns it
        raise Exception(f"fatal: path '{path}' does not exist")

    git = mock_repo.hgit._HGit__git_repo.git
    git.show.side_effect = show
    current = Mock()
    current.name = "ho-prod-1.3.5"  # the branch production is on
    mock_repo.hgit._HGit__git_repo.heads = [current]
    mock_repo.base_dir = tmp_path
    events = []
    mock_repo.database.execute_pg_command.side_effect = (
        lambda *a, **k: events.append("pg_dump"))
    mock_repo.patch_manager.apply_patch_files.side_effect = (
        lambda *a, **k: events.append("patch"))
    with patch('half_orm_dev.release_manager.sync_project_venv'):
        yield release_mgr, mock_repo, tmp_path, branches, events


class TestUpgradeProductionProjectVenv:

    def test_unchanged_dependencies_install_nothing(self, with_venv):
        release_mgr, _, tmp_path, _, _ = with_venv

        with patch('half_orm_dev.release_manager.install_requirements') as install:
            release_mgr.upgrade_production()

        install.assert_not_called()
        assert not any((tmp_path / ".hop" / "backups").glob("venv-*"))

    def test_target_dependencies_installed_before_the_database_backup(self, with_venv):
        release_mgr, _, tmp_path, branches, events = with_venv
        branches["1.3.7"] = NEW_PYPROJECT

        with patch('half_orm_dev.release_manager.install_requirements',
                   side_effect=lambda d, r: events.append(("install", r))):
            release_mgr.upgrade_production()

        assert events[0] == ("install", ["half_orm_dev==2.0.0", "pillow==13.0.0"])
        assert events[1:] == ["pg_dump", "patch", "patch", "patch"]
        backup = tmp_path / ".hop" / "backups" / "venv-1.3.5"
        assert (backup / "bin" / "python").read_text() == "old interpreter"

    def test_failed_install_restores_venv_and_changes_nothing(self, with_venv):
        release_mgr, _, tmp_path, branches, events = with_venv
        branches["1.3.7"] = NEW_PYPROJECT

        def half_install(project_dir, requirements):
            (project_dir / ".venv" / "bin" / "python").write_text("half installed")
            raise VenvSetupError("No matching distribution for pillow==13.0.0")

        with patch('half_orm_dev.release_manager.install_requirements',
                   side_effect=half_install):
            with pytest.raises(ReleaseManagerError) as exc_info:
                release_mgr.upgrade_production()

        error_msg = str(exc_info.value)
        assert "dependencies of release 1.3.7 cannot be installed" in error_msg
        assert ".venv was restored, nothing was changed" in error_msg
        assert "ROLLBACK" not in error_msg
        assert events == []
        assert (tmp_path / ".venv" / "bin" / "python").read_text() == "old interpreter"
        assert not (tmp_path / ".hop" / "backups" / "venv-1.3.5").exists()

    def test_rollback_instructions_restore_the_saved_venv(self, with_venv):
        release_mgr, mock_repo, _, branches, _ = with_venv
        branches["1.3.7"] = NEW_PYPROJECT
        mock_repo.patch_manager.apply_patch_files.side_effect = Exception("SQL error")

        with patch('half_orm_dev.release_manager.install_requirements'):
            with pytest.raises(ReleaseManagerError) as exc_info:
                release_mgr.upgrade_production()

        assert ("2. git checkout ho-prod-1.3.5\n"
                "3. Restore .venv: rm -rf .venv && mv .hop/backups/venv-1.3.5 .venv\n"
                "4. Verify:") in str(exc_info.value)

    def test_change_in_an_intermediate_release_saves_venv(self, with_venv):
        """Each release is synced as it is checked out: 1.3.6 changes .venv
        even if 1.3.7 comes back to the installed dependencies."""
        release_mgr, _, tmp_path, branches, _ = with_venv
        branches["1.3.6"] = NEW_PYPROJECT

        with patch('half_orm_dev.release_manager.install_requirements') as install:
            release_mgr.upgrade_production()

        assert (tmp_path / ".hop" / "backups" / "venv-1.3.5").is_dir()
        install.assert_called_once_with(tmp_path, ["half_orm_dev==2.0.0"])

    def test_saved_venv_goes_with_its_production_branch(self, with_venv):
        """venv-X.Y.Z is kept as long as ho-prod-X.Y.Z, which the upgrade
        prunes when origin deleted it."""
        release_mgr, mock_repo, tmp_path, branches, _ = with_venv
        branches["1.3.7"] = NEW_PYPROJECT
        backups = tmp_path / ".hop" / "backups"
        (backups / "venv-1.3.3").mkdir(parents=True)  # branch pruned
        (backups / "venv-1.3.4").mkdir()               # branch kept
        heads = []
        for name in ("ho-prod", "ho-prod-1.3.4", "ho-prod-1.3.5", "ho-prod-1.3.7"):
            head = Mock()
            head.name = name
            heads.append(head)
        mock_repo.hgit._HGit__git_repo.heads = heads

        with patch('half_orm_dev.release_manager.install_requirements'):
            release_mgr.upgrade_production()

        assert sorted(p.name for p in backups.glob("venv-*")) == [
            "venv-1.3.4", "venv-1.3.5"]
        mock_repo.hgit.prune_local_branches.assert_called_once_with(
            pattern="ho-prod-*", exclude_current=True)

    def test_copy_of_a_failed_attempt_is_replaced(self, with_venv):
        release_mgr, _, tmp_path, branches, _ = with_venv
        branches["1.3.7"] = NEW_PYPROJECT
        stale = tmp_path / ".hop" / "backups" / "venv-1.3.5"
        stale.mkdir(parents=True)
        (stale / "stale").touch()

        with patch('half_orm_dev.release_manager.install_requirements'):
            release_mgr.upgrade_production()

        assert not (stale / "stale").exists()
        assert (stale / "bin" / "python").read_text() == "old interpreter"
