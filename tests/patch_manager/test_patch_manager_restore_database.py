"""
Tests for Repo.restore_database_from_schema() method.

Focused on testing database restoration from model/schema.sql including:
- Successful restoration workflow
- Error handling for missing schema file
- PostgreSQL command failures (schema drop, psql)
- Model metadata cache reload
- Symlink vs regular file handling
- Loading the matching data file (model/data-X.Y.Z.sql)
"""

import pytest
from pathlib import Path
from unittest.mock import Mock, patch, call
import subprocess

from half_orm_dev.patch_manager import PatchManager
from half_orm_dev.repo import Repo, RepoError


@pytest.fixture
def mock_restore_environment(patch_manager):
    """
    Setup mock environment for database restoration tests.

    Creates:
    - model/ directory with schema.sql file
    - Mock Model with desc(), execute_query(), and reconnect() methods
    - Mock Database.execute_pg_command()

    Returns:
        Tuple of (patch_mgr, repo, schema_file, mock_model, mock_execute)
    """
    patch_mgr, repo, temp_dir, patches_dir = patch_manager

    # Create model/schema.sql file
    model_dir = Path(temp_dir) / ".hop" / "model"
    model_dir.mkdir(parents=True)
    schema_file = model_dir / "schema.sql"
    schema_file.write_text("CREATE TABLE users (id SERIAL PRIMARY KEY);")
    repo.model_dir = str(model_dir)

    # Mock Model methods
    mock_model = Mock()
    mock_model.desc = Mock(return_value=[
        ('r', ('test_database', 'public', 'users'), [])
    ])
    # Mock execute_query() for DROP SCHEMA
    mock_model.execute_query = Mock()
    # Mock reconnect(reload=True) instead of ping()
    mock_model.reconnect = Mock()
    repo.model = mock_model

    # Mock Database.execute_pg_command
    mock_execute = Mock()
    repo.database.execute_pg_command = mock_execute
    # BootstrapManager uses database.model.get_relation_class — return no executed scripts
    repo.database.model.get_relation_class.return_value.return_value = []

    return patch_mgr, repo, schema_file, mock_model, mock_execute


def _restored_files(repo):
    """The files restore_database_from_schema handed over, in order."""
    repo._replace_database_contents.assert_called_once()
    return [Path(f) for f in repo._replace_database_contents.call_args.args[0]]


def _model_dir(temp_dir):
    model_dir = Path(temp_dir) / ".hop" / "model"
    model_dir.mkdir(parents=True)
    return model_dir


class TestRestoreDatabaseFromSchema:
    """Test database restoration from model/schema.sql.

    The restore itself (drops and loads, in one transaction) is
    _replace_database_contents, tested in tests/repo/test_repo_replace_database_contents.py:
    what is tested here is which files it is given.
    """

    def test_restore_database_success(self, mock_restore_environment):
        """The schema file is handed over for one atomic restore."""
        patch_mgr, repo, schema_file, mock_model, mock_execute = mock_restore_environment

        repo.restore_database_from_schema()

        assert _restored_files(repo) == [schema_file]

    def test_restore_database_schema_file_missing(self, patch_manager):
        """Test restoration fails when model/schema.sql doesn't exist."""
        patch_mgr, repo, temp_dir, patches_dir = patch_manager
        repo.model_dir = str(Path(temp_dir) / ".hop" / "model")

        with pytest.raises(RepoError, match="Schema file not found"):
            repo.restore_database_from_schema()

        repo._replace_database_contents.assert_not_called()

    def test_restore_database_model_dir_missing(self, patch_manager):
        """Test restoration fails when model/ directory doesn't exist."""
        patch_mgr, repo, temp_dir, patches_dir = patch_manager
        repo.model_dir = str(Path(temp_dir) / ".hop" / "model")

        with pytest.raises(RepoError, match="Model.*not found|Schema file not found"):
            repo.restore_database_from_schema()

    def test_restore_failure_raises_repo_error(self, mock_restore_environment):
        """A failed restore is reported, as a RepoError."""
        patch_mgr, repo, schema_file, mock_model, mock_execute = mock_restore_environment
        repo._replace_database_contents.side_effect = RepoError(
            "Failed to restore the database from schema.sql; it was left unchanged")

        with pytest.raises(RepoError, match="left unchanged"):
            repo.restore_database_from_schema()

    def test_restore_database_with_symlink(self, patch_manager):
        """schema.sql as a symlink is handed over as is (psql follows it)."""
        patch_mgr, repo, temp_dir, patches_dir = patch_manager
        model_dir = _model_dir(temp_dir)
        (model_dir / "schema-1.2.3.sql").write_text("CREATE TABLE users (id SERIAL PRIMARY KEY);")
        schema_symlink = model_dir / "schema.sql"
        schema_symlink.symlink_to("schema-1.2.3.sql")
        repo.model_dir = str(model_dir)

        repo.restore_database_from_schema()

        assert _restored_files(repo) == [schema_symlink]

    def test_restore_database_with_regular_file(self, patch_manager):
        """schema.sql as a regular file works too."""
        patch_mgr, repo, temp_dir, patches_dir = patch_manager
        model_dir = _model_dir(temp_dir)
        schema_file = model_dir / "schema.sql"
        schema_file.write_text("CREATE TABLE test (id SERIAL PRIMARY KEY);")
        repo.model_dir = str(model_dir)

        repo.restore_database_from_schema()

        assert _restored_files(repo) == [schema_file]


class TestRestoreDatabaseFromSchemaDataFile:
    """Test which data-X.Y.Z.sql restore_database_from_schema adds."""

    def _versioned_model(self, patch_manager, with_data=True):
        patch_mgr, repo, temp_dir, patches_dir = patch_manager
        # Unmock _deduce_data_path (patch_manager fixture stubs it to (None, None))
        repo._deduce_data_path = Repo._deduce_data_path.__get__(repo, type(repo))
        model_dir = _model_dir(temp_dir)
        (model_dir / "schema-1.0.0.sql").write_text("CREATE TABLE test (id SERIAL);")
        (model_dir / "schema.sql").symlink_to("schema-1.0.0.sql")
        if with_data:
            (model_dir / "data-1.0.0.sql").write_text("INSERT INTO test (id) VALUES (1);")
        repo.model_dir = str(model_dir)
        return repo, model_dir

    def test_loads_matching_data_file(self, patch_manager):
        """The data file matching the schema version follows the schema."""
        repo, model_dir = self._versioned_model(patch_manager)

        repo.restore_database_from_schema()

        assert _restored_files(repo) == [
            model_dir / "schema.sql", model_dir / "data-1.0.0.sql"]

    def test_missing_data_file_is_not_an_error(self, patch_manager):
        repo, model_dir = self._versioned_model(patch_manager, with_data=False)

        repo.restore_database_from_schema()  # must not raise

        assert _restored_files(repo) == [model_dir / "schema.sql"]

    def test_regular_schema_file_skips_data_loading(self, patch_manager):
        """A data file can't be matched without a version symlink."""
        patch_mgr, repo, temp_dir, patches_dir = patch_manager
        repo._deduce_data_path = Repo._deduce_data_path.__get__(repo, type(repo))
        model_dir = _model_dir(temp_dir)
        (model_dir / "schema.sql").write_text("CREATE TABLE test (id SERIAL);")
        (model_dir / "data-1.0.0.sql").write_text("INSERT INTO test (id) VALUES (1);")
        repo.model_dir = str(model_dir)

        repo.restore_database_from_schema()

        assert _restored_files(repo) == [model_dir / "schema.sql"]
