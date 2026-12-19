"""
Tests for ReleaseManager.upgrade_production() - Basic scenarios.

Focused on testing:
- Backup creation
- Production environment validation
- Single version upgrade
- Already up-to-date scenario
- Basic error handling
"""

import pytest
from pathlib import Path
from unittest.mock import Mock, call, patch, ANY
from half_orm_dev.production import Production
from half_orm_dev.release_manager import ReleaseManager, ReleaseManagerError


# ============================================================================
# FIXTURES
# ============================================================================

@pytest.fixture
def release_manager_for_upgrade(tmp_path):
    """
    Setup ReleaseManager with production upgrade configuration.

    Provides:
    - Releases directory with production release files
    - Backups directory for backup creation
    - Mocked Repo with database at version 1.3.5
    - Mocked HGit on ho-prod branch
    """
    # Create directories
    releases_dir = tmp_path / ".hop" / "releases"
    releases_dir.mkdir(parents=True, exist_ok=True)

    backups_dir = tmp_path / ".hop" / "backups"
    backups_dir.mkdir(parents=True, exist_ok=True)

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
    mock_database.model = Mock()
    mock_database.model.execute_query = Mock(return_value=[])
    mock_database.model.get_relation_class.return_value.return_value = []
    mock_database.has_createdb_privilege = Mock(return_value=False)
    mock_repo.database = mock_database

    # Mock HGit
    mock_hgit = Mock()
    mock_hgit.branch = "ho-prod-1.3.5"
    mock_hgit.repos_is_clean = Mock(return_value=True)
    mock_hgit.fetch_tags = Mock()
    mock_hgit.read_file_at_ref = Mock(return_value="")

    # Mock tags for releases - IMPORTANT: tag.name doit être string
    mock_tag_136 = Mock()
    mock_tag_136.name = "v1.3.6"  # String, pas Mock
    mock_tag_137 = Mock()
    mock_tag_137.name = "v1.3.7"  # String, pas Mock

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

    return release_mgr, mock_repo, tmp_path, releases_dir, backups_dir


@pytest.fixture
def release_manager_for_snapshot(release_manager_for_upgrade):
    """Variant of release_manager_for_upgrade with CREATEDB privilege available."""
    release_mgr, mock_repo, tmp_path, releases_dir, backups_dir = release_manager_for_upgrade
    mock_repo.database.has_createdb_privilege = Mock(return_value=True)
    mock_repo.database.terminate_active_connections = Mock(return_value=1)
    mock_repo.database.list_snapshots = Mock(return_value=[])
    mock_repo.database.create_snapshot = Mock()
    mock_repo.database.drop_snapshot = Mock()
    return release_mgr, mock_repo, tmp_path, releases_dir, backups_dir


# ============================================================================
# BACKUP CREATION TESTS
# ============================================================================

class TestUpgradeProductionBackup:
    """Test backup creation during upgrade."""

    def test_creates_backup_before_upgrade(self, release_manager_for_upgrade):
        """Test backup is created before any changes."""
        release_mgr, mock_repo, tmp_path, _, backups_dir = release_manager_for_upgrade

        # Execute upgrade
        result = release_mgr.upgrade_production()

        # Backup path should be returned
        assert result['backup_created'] is not None
        assert result['backup_created'].name == "1.3.5.sql"

        # Note: actual file won't exist because pg_dump is mocked
        # But pg_dump should be called with correct path
        mock_repo.database.execute_pg_command.assert_any_call(
            'pg_dump',
            'test_db',
            '-f', str(backups_dir / "1.3.5.sql")
        )

    def test_backup_created_before_validation(self, release_manager_for_upgrade):
        """Test backup happens even if validation would fail later."""
        release_mgr, mock_repo, tmp_path, _, backups_dir = release_manager_for_upgrade

        # Make patch application fail AFTER backup
        mock_repo.patch_manager.apply_patch_files.side_effect = Exception("Patch failed")

        # Execute upgrade (will fail on patch application)
        with pytest.raises(ReleaseManagerError):
            release_mgr.upgrade_production()

        # pg_dump should still have been called (backup created first)
        pg_dump_calls = [
            call for call in mock_repo.database.execute_pg_command.call_args_list
            if 'pg_dump' in str(call)
        ]
        assert len(pg_dump_calls) > 0

    def test_backup_with_force_overwrites_existing(self, release_manager_for_upgrade):
        """Test force=True overwrites existing backup without prompt."""
        release_mgr, mock_repo, tmp_path, _, backups_dir = release_manager_for_upgrade

        # Create existing backup
        existing_backup = backups_dir / "1.3.5.sql"
        existing_backup.write_text("OLD BACKUP")

        # Execute upgrade with force
        result = release_mgr.upgrade_production(force_backup=True)

        # Should overwrite without error
        assert result['backup_created'] == existing_backup

    def test_backup_prompts_if_exists_without_force(self, release_manager_for_upgrade):
        """Test prompts user if backup exists and force=False."""
        release_mgr, mock_repo, tmp_path, _, backups_dir = release_manager_for_upgrade

        # Create existing backup
        existing_backup = backups_dir / "1.3.5.sql"
        existing_backup.write_text("OLD BACKUP")

        # Mock user input decline
        with patch('builtins.input', return_value='n'):
            with pytest.raises(ReleaseManagerError, match="already exists"):
                release_mgr.upgrade_production(force_backup=False)

    def test_skip_backup_option(self, release_manager_for_upgrade):
        """Test skip_backup=True skips backup creation."""
        release_mgr, mock_repo, tmp_path, _, backups_dir = release_manager_for_upgrade

        # Execute upgrade with skip_backup
        result = release_mgr.upgrade_production(skip_backup=True)

        # No backup should be created
        assert result['backup_created'] is None

        # pg_dump should not be called
        pg_dump_calls = [
            call for call in mock_repo.database.execute_pg_command.call_args_list
            if 'pg_dump' in str(call)
        ]
        assert len(pg_dump_calls) == 0


# ============================================================================
# VALIDATION TESTS
# ============================================================================

class TestUpgradeProductionValidation:
    """Test production environment validation."""

    def test_validates_ho_prod_branch(self, release_manager_for_upgrade):
        """Test validates current branch is ho-prod."""
        release_mgr, mock_repo, _, _, _ = release_manager_for_upgrade

        # Change to wrong branch
        mock_repo.hgit.branch = "ho-patch/456-test"

        # Should fail validation
        with pytest.raises(ReleaseManagerError, match="ho-prod-X.Y.Z"):
            release_mgr.upgrade_production(skip_backup=True)

    def test_validates_clean_repository(self, release_manager_for_upgrade):
        """Test validates repository has no uncommitted changes."""
        release_mgr, mock_repo, _, _, _ = release_manager_for_upgrade

        # Make repository dirty
        mock_repo.hgit.repos_is_clean.return_value = False

        # Should fail validation
        with pytest.raises(ReleaseManagerError, match="uncommitted changes"):
            release_mgr.upgrade_production(skip_backup=True)


# ============================================================================
# SINGLE VERSION UPGRADE TESTS
# ============================================================================

class TestUpgradeProductionSingleVersion:
    """Test single version upgrade."""

    def test_upgrades_single_version(self, release_manager_for_upgrade):
        """Test upgrades from 1.3.5 to 1.3.6."""
        release_mgr, mock_repo, tmp_path, _, _ = release_manager_for_upgrade

        # Remove 1.3.7 to have only one upgrade
        (tmp_path /  ".hop" / "releases" / "1.3.7.txt").unlink()

        # Update tags to only have v1.3.6
        mock_tag = Mock()
        mock_tag.name = "v1.3.6"  # String, pas Mock()
        mock_repo.hgit._HGit__git_repo.tags = [mock_tag]

        # Execute upgrade
        result = release_mgr.upgrade_production(skip_backup=True)

        # Should upgrade to 1.3.6
        assert result['status'] == 'success'
        assert result['current_version'] == '1.3.5'
        assert result['releases_applied'] == ['1.3.6']
        assert result['final_version'] == '1.3.6'

    def test_applies_patches_in_order(self, release_manager_for_upgrade):
        """Test patches applied in correct order."""
        release_mgr, mock_repo, tmp_path, _, _ = release_manager_for_upgrade

        # Single version
        (tmp_path /  ".hop" / "releases" / "1.3.7.txt").unlink()

        mock_tag = Mock()
        mock_tag.name = "v1.3.6"
        mock_repo.hgit._HGit__git_repo.tags = [mock_tag]

        # Execute upgrade
        result = release_mgr.upgrade_production(skip_backup=True)

        # Should apply patches in order
        assert result['patches_applied'] == {
            '1.3.6': ['456-user-auth', '789-security']
        }

        # Verify apply_patch_files called for each patch
        assert mock_repo.patch_manager.apply_patch_files.call_count == 2
        calls = mock_repo.patch_manager.apply_patch_files.call_args_list
        assert calls[0][0][0] == '456-user-auth'
        assert calls[1][0][0] == '789-security'

    def test_updates_database_version(self, release_manager_for_upgrade):
        """Test database version updated after release."""
        release_mgr, mock_repo, tmp_path, _, _ = release_manager_for_upgrade

        # Single version
        (tmp_path /  ".hop" / "releases" / "1.3.7.txt").unlink()

        mock_tag = Mock()
        mock_tag.name = "v1.3.6"
        mock_repo.hgit._HGit__git_repo.tags = [mock_tag]

        # Execute upgrade
        release_mgr.upgrade_production(skip_backup=True)

        # Should update version to 1.3.6
        mock_repo.database.register_release.assert_called_once_with(1, 3, 6)


    def test_upgrades_to_a_hotfix(self, release_manager_for_upgrade):
        """A hotfix X.Y.Z.postN is applied and recorded with pre_release 'post' (#68)."""
        release_mgr, mock_repo, tmp_path, releases_dir, _ = release_manager_for_upgrade
        (releases_dir / "1.3.6.txt").unlink()
        (releases_dir / "1.3.7.txt").unlink()
        (releases_dir / "1.3.5.post1.txt").write_text("42-fix\n")
        mock_tag = Mock()
        mock_tag.name = "v1.3.5.post1"
        mock_repo.hgit._HGit__git_repo.tags = [mock_tag]

        release_mgr.upgrade_production(skip_backup=True)

        mock_repo.patch_manager.apply_patch_files.assert_called_once_with(
            "42-fix", mock_repo.model)
        mock_repo.database.register_release.assert_called_once_with(
            1, 3, 5, pre_release='post', pre_release_num='1')

    def test_candidate_applies_only_what_the_database_lacks(self, release_manager_for_upgrade):
        """From 1.3.6-rc1 to 1.3.6-rc2, the patches of rc1 are not applied again (#69)."""
        release_mgr, mock_repo, tmp_path, releases_dir, _ = release_manager_for_upgrade
        (releases_dir / "1.3.6-rc1.txt").write_text("456-user-auth:abc\n")
        (releases_dir / "1.3.6-rc2.txt").write_text("456-user-auth:abc\n789-security:def\n")
        mock_repo.database.last_release_s = "1.3.6-rc1"

        applied = release_mgr.production._apply_release_to_production("1.3.6-rc2")

        assert applied == ["789-security"]
        mock_repo.database.register_release.assert_called_once_with(
            1, 3, 6, pre_release='rc', pre_release_num='2')

    def test_release_after_its_candidate(self, release_manager_for_upgrade):
        """From 1.3.6-rc1 to 1.3.6, only the patches added since rc1 (#69)."""
        release_mgr, mock_repo, tmp_path, releases_dir, _ = release_manager_for_upgrade
        (releases_dir / "1.3.6-rc1.txt").write_text("456-user-auth:abc\n")
        mock_repo.database.last_release_s = "1.3.6-rc1"

        assert release_mgr.production._apply_release_to_production("1.3.6") == ["789-security"]

    def test_from_dump_refused_on_production(self, release_manager_for_upgrade, tmp_path):
        """Only a staging server replaces its database with a dump (#69)."""
        release_mgr, mock_repo, _, _, _ = release_manager_for_upgrade
        mock_repo.staging = False
        dump = tmp_path / "prod.sql"
        dump.write_text("-- dump\n")

        with pytest.raises(ReleaseManagerError, match="staging servers only"):
            release_mgr.replace_staging_database(dump)
        mock_repo._replace_database_contents.assert_not_called()

    def test_half_orm_meta_updated_before_applying(self, release_manager_for_upgrade):
        """The production database gets the half_orm_meta updates first (#68)."""
        release_mgr, mock_repo, _, _, _ = release_manager_for_upgrade
        calls = []
        mock_repo.database.update_half_orm_meta.side_effect = lambda: calls.append('meta')
        mock_repo.patch_manager.apply_patch_files.side_effect = lambda *a: calls.append('patch')

        release_mgr.upgrade_production(skip_backup=True)

        assert calls[0] == 'meta' and 'patch' in calls

    def test_hotfix_already_applied_is_up_to_date(self, release_manager_for_upgrade):
        """At 1.3.5.post1, the tag v1.3.5.post1 is not applied again (#68)."""
        release_mgr, mock_repo, _, releases_dir, _ = release_manager_for_upgrade
        (releases_dir / "1.3.6.txt").unlink()
        (releases_dir / "1.3.7.txt").unlink()
        mock_repo.database.last_release_s = "1.3.5.post1"
        mock_tag = Mock()
        mock_tag.name = "v1.3.5.post1"
        mock_repo.hgit._HGit__git_repo.tags = [mock_tag]

        result = release_mgr.upgrade_production(skip_backup=True)

        assert result['releases_applied'] == []
        mock_repo.database.register_release.assert_not_called()


# ============================================================================
# UP-TO-DATE SCENARIO TESTS
# ============================================================================

class TestUpgradeProductionUpToDate:
    """Test already up-to-date scenario."""

    def test_already_up_to_date(self, release_manager_for_upgrade):
        """Test when production is already at latest version."""
        release_mgr, mock_repo, _, _, _ = release_manager_for_upgrade

        # Set database to latest version
        mock_repo.database.last_release_s = "1.3.7"

        # Execute upgrade
        result = release_mgr.upgrade_production(skip_backup=True)

        # Should report up to date
        assert result['status'] == 'success'
        assert result['releases_applied'] == []
        assert 'already at latest' in result['message'].lower()

    def test_up_to_date_no_backup_created(self, release_manager_for_upgrade):
        """No backup created when already up to date — nothing to protect against."""
        release_mgr, mock_repo, _, _, backups_dir = release_manager_for_upgrade

        # Set database to latest version
        mock_repo.database.last_release_s = "1.3.7"

        result = release_mgr.upgrade_production()

        assert result['backup_created'] is None
        assert result['releases_applied'] == []


# ============================================================================
# SNAPSHOT TESTS
# ============================================================================

class TestUpgradeProductionSnapshot:
    """Test snapshot-based backup (CREATE DATABASE ... TEMPLATE)."""

    def test_snapshot_used_when_createdb_available(self, release_manager_for_snapshot):
        """Test snapshot path taken when CREATEDB privilege is available."""
        release_mgr, mock_repo, _, _, _ = release_manager_for_snapshot

        result = release_mgr.upgrade_production()

        mock_repo.database.create_snapshot.assert_called_once()
        assert result['snapshot_used'] == "test_db_hop_snap_1_3_5"
        assert result['backup_created'] is None

    def test_snapshot_name_format(self, release_manager_for_snapshot):
        """Test snapshot name is {db}_hop_snap_{version_with_underscores}."""
        release_mgr, mock_repo, _, _, _ = release_manager_for_snapshot

        release_mgr.upgrade_production()

        snap_name = mock_repo.database.create_snapshot.call_args[0][0]
        assert snap_name == "test_db_hop_snap_1_3_5"

    def test_connections_terminated_before_snapshot(self, release_manager_for_snapshot):
        """Test active connections are terminated before snapshot creation."""
        release_mgr, mock_repo, _, _, _ = release_manager_for_snapshot
        call_order = []
        mock_repo.database.terminate_active_connections.side_effect = lambda: call_order.append('terminate')
        mock_repo.database.create_snapshot.side_effect = lambda n: call_order.append('snapshot')

        release_mgr.upgrade_production()

        assert call_order.index('terminate') < call_order.index('snapshot')

    def test_reconnect_after_snapshot(self, release_manager_for_snapshot):
        """Test model reconnects after connections are terminated."""
        release_mgr, mock_repo, _, _, _ = release_manager_for_snapshot

        release_mgr.upgrade_production()

        mock_repo.database._Database__model.reconnect.assert_called_with(reload=True)

    def test_snapshot_kept_for_rollback_on_success(self, release_manager_for_snapshot):
        """Test snapshot is kept after a successful upgrade (needed for rollback)."""
        release_mgr, mock_repo, _, _, _ = release_manager_for_snapshot

        release_mgr.upgrade_production()

        mock_repo.database.drop_snapshot.assert_not_called()

    def test_snapshot_not_dropped_on_failure(self, release_manager_for_snapshot):
        """Test snapshot is kept when upgrade fails (needed for rollback)."""
        release_mgr, mock_repo, _, _, _ = release_manager_for_snapshot
        mock_repo.patch_manager.apply_patch_files.side_effect = Exception("SQL error")

        with pytest.raises(Exception):
            release_mgr.upgrade_production()

        mock_repo.database.drop_snapshot.assert_not_called()

    def test_force_drops_existing_snapshot_first(self, release_manager_for_snapshot):
        """Test force_backup=True drops any existing snapshot before creating new one."""
        release_mgr, mock_repo, _, _, _ = release_manager_for_snapshot
        call_order = []
        mock_repo.database.drop_snapshot.side_effect = lambda n: call_order.append('drop')
        mock_repo.database.create_snapshot.side_effect = lambda n: call_order.append('create')

        release_mgr.upgrade_production(force_backup=True)

        assert 'drop' in call_order
        assert call_order.index('drop') < call_order.index('create')

    def test_fallback_to_pg_dump_without_createdb(self, release_manager_for_upgrade):
        """Test falls back to pg_dump when CREATEDB privilege is absent."""
        release_mgr, mock_repo, _, _, _ = release_manager_for_upgrade
        # has_createdb_privilege already returns False in this fixture

        result = release_mgr.upgrade_production()

        assert result['snapshot_used'] is None
        assert result['backup_created'] is not None
        mock_repo.database.execute_pg_command.assert_any_call(
            'pg_dump', 'test_db', '-f', ANY
        )


# ============================================================================
# TOOL VERSION OF THE RELEASES APPLIED
# ============================================================================

class TestUpgradeProductionToolVersion:
    """A release made with another half_orm_dev is refused before anything
    is written. The check itself: test_release_manager_upgrade_tool_version."""

    @pytest.mark.parametrize('dry_run', [False, True])
    def test_refused_before_snapshot_backup_or_report(
            self, release_manager_for_snapshot, monkeypatch, dry_run):
        release_mgr, mock_repo, *_ = release_manager_for_snapshot
        monkeypatch.setattr(
            Production, '_release_hop_version', lambda self, version: '0.0.1')

        with pytest.raises(ReleaseManagerError, match='Nothing was applied'):
            release_mgr.upgrade_production(dry_run=dry_run)

        mock_repo.database.create_snapshot.assert_not_called()
        mock_repo.database.terminate_active_connections.assert_not_called()
        mock_repo.database.execute_pg_command.assert_not_called()
