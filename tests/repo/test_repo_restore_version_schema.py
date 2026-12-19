"""
Tests for Repo.restore_database_from_version_schema().

Focused on restoring the database to the exact published snapshot of a
past version (model/schema-X.Y.Z.sql + model/data-X.Y.Z.sql), as opposed
to restore_database_from_schema() which always targets whatever
model/schema.sql currently points to.
"""

import pytest
from pathlib import Path
from unittest.mock import Mock, patch, call

from half_orm_dev.errors import RepoError
from half_orm_dev.schema_restore import SchemaRestore


@pytest.fixture
def mock_version_restore_environment(temp_repo):
    """
    Setup a temp_repo with a versioned model/ directory
    (schema-X.Y.Z.sql, data-X.Y.Z.sql), and bind the real
    restore_database_from_version_schema method onto the mocked repo.
    """
    repo, temp_dir, patches_dir = temp_repo

    model_dir = Path(temp_dir) / ".hop" / "model"
    model_dir.mkdir(parents=True, exist_ok=True)
    repo.model_dir = str(model_dir)

    restore = SchemaRestore(repo)
    restore._replace_database_contents = repo._replace_database_contents
    repo.restore_database_from_version_schema = restore.restore_database_from_version_schema

    mock_model = Mock()
    mock_model.desc = Mock(return_value=[])
    mock_model.execute_query = Mock()
    mock_model.reconnect = Mock()
    repo.model = mock_model

    mock_execute = Mock()
    repo.database.execute_pg_command = mock_execute

    return repo, model_dir, mock_model, mock_execute


def _restored_files(repo):
    """The files restore_database_from_version_schema handed over, in order."""
    repo._replace_database_contents.assert_called_once()
    return [Path(f) for f in repo._replace_database_contents.call_args.args[0]]


class TestRestoreDatabaseFromVersionSchema:
    def test_missing_schema_file_raises(self, mock_version_restore_environment):
        repo, model_dir, mock_model, mock_execute = mock_version_restore_environment

        with pytest.raises(RepoError, match="schema-0.3.5.sql"):
            repo.restore_database_from_version_schema("0.3.5")

        repo._replace_database_contents.assert_not_called()
        mock_execute.assert_not_called()

    def test_restores_exact_version_not_current_schema(self, mock_version_restore_environment):
        """
        The whole point of this method: given schema-0.3.13.sql AND
        schema-0.3.5.sql both present, asking for "0.3.5" must load
        schema-0.3.5.sql - never silently fall back to a newer version.
        """
        repo, model_dir, mock_model, mock_execute = mock_version_restore_environment

        (model_dir / "schema-0.3.13.sql").write_text("-- current prod schema")
        (model_dir / "schema-0.3.5.sql").write_text("-- old schema")

        repo.restore_database_from_version_schema("0.3.5")

        assert _restored_files(repo) == [model_dir / "schema-0.3.5.sql"]

    def test_loads_matching_data_file(self, mock_version_restore_environment):
        repo, model_dir, mock_model, mock_execute = mock_version_restore_environment

        (model_dir / "schema-0.3.5.sql").write_text("-- schema")
        (model_dir / "data-0.3.5.sql").write_text("-- data")

        repo.restore_database_from_version_schema("0.3.5")

        assert _restored_files(repo) == [
            model_dir / "schema-0.3.5.sql", model_dir / "data-0.3.5.sql"]

    def test_missing_data_file_is_not_an_error(self, mock_version_restore_environment):
        repo, model_dir, mock_model, mock_execute = mock_version_restore_environment

        (model_dir / "schema-0.3.5.sql").write_text("-- schema")

        repo.restore_database_from_version_schema("0.3.5")  # no raise

        assert _restored_files(repo) == [model_dir / "schema-0.3.5.sql"]

    def test_does_not_load_unrelated_version_data_file(self, mock_version_restore_environment):
        """A data-X.Y.Z.sql for a different version must never be picked up."""
        repo, model_dir, mock_model, mock_execute = mock_version_restore_environment

        (model_dir / "schema-0.3.5.sql").write_text("-- schema")
        (model_dir / "data-0.3.13.sql").write_text("-- unrelated version data")

        repo.restore_database_from_version_schema("0.3.5")

        assert _restored_files(repo) == [model_dir / "schema-0.3.5.sql"]

    def test_restore_failure_raises_repo_error(self, mock_version_restore_environment):
        repo, model_dir, mock_model, mock_execute = mock_version_restore_environment

        (model_dir / "schema-0.3.5.sql").write_text("-- schema")
        repo._replace_database_contents.side_effect = RepoError(
            "Failed to restore the database from schema-0.3.5.sql; it was left unchanged")

        with pytest.raises(RepoError, match="left unchanged"):
            repo.restore_database_from_version_schema("0.3.5")
