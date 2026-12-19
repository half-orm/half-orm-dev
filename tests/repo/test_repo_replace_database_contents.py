"""
Tests for Repo._replace_database_contents(): restoring is atomic.

Dropping the schemas through the Model, then loading files with psql, used
to be separate steps: a file that failed to load left a database without
any schema -- not even half_orm_meta, on which half_orm dev no longer
started. The drops and the files now run as one psql transaction.
"""

import os
from pathlib import Path
from unittest.mock import Mock

import pytest

from half_orm_dev.errors import RepoError
from half_orm_dev.schema_restore import SchemaRestore

DROPS = ['DROP SCHEMA IF EXISTS "public" CASCADE', 'CREATE SCHEMA public']


@pytest.fixture
def repo(tmp_path):
    """A mocked repo with the real _replace_database_contents bound, and the
    script psql was given recorded (the temporary file is gone afterwards)."""
    repo = Mock()
    repo.database_name = 'test_database'
    restore = SchemaRestore(repo)
    restore._reset_schemas_statements = Mock(return_value=list(DROPS))
    repo._replace_database_contents = restore._replace_database_contents

    repo.scripts = []

    def execute_pg_command(*args, **kwargs):
        script = Path(args[args.index('-f') + 1])
        repo.scripts.append((args, script, script.read_text()))
    repo.database.execute_pg_command = Mock(side_effect=execute_pg_command)
    return repo


def _sql(tmp_path, name, content):
    path = tmp_path / name
    path.write_text(content)
    return path


class TestReplaceDatabaseContents:

    def test_one_psql_transaction_stopping_at_the_first_error(self, repo, tmp_path):
        schema = _sql(tmp_path, 'schema-1.0.0.sql', 'CREATE TABLE t (id int);')

        repo._replace_database_contents([schema])

        assert len(repo.scripts) == 1
        args, _, _ = repo.scripts[0]
        assert args[0] == 'psql'
        assert '-1' in args
        assert 'ON_ERROR_STOP=1' in args
        assert '-X' in args  # no ~/.psqlrc
        assert args[args.index('-d') + 1] == 'test_database'

    def test_drops_come_first_then_the_files_in_order(self, repo, tmp_path):
        schema = _sql(tmp_path, 'schema-1.0.0.sql', 'CREATE TABLE t (id int);')
        data = _sql(tmp_path, 'data-1.0.0.sql', 'INSERT INTO t VALUES (1);')

        repo._replace_database_contents([schema, data])

        _, _, script = repo.scripts[0]
        positions = [script.index(text) for text in (
            'DROP SCHEMA IF EXISTS "public" CASCADE;',
            'CREATE SCHEMA public;',
            'CREATE TABLE t (id int);',
            'INSERT INTO t VALUES (1);',
        )]
        assert positions == sorted(positions)

    def test_a_file_without_final_newline_does_not_merge_with_the_next(self, repo, tmp_path):
        schema = _sql(tmp_path, 'schema-1.0.0.sql', 'CREATE TABLE t (id int);')
        data = _sql(tmp_path, 'data-1.0.0.sql', 'INSERT INTO t VALUES (1);')

        repo._replace_database_contents([schema, data])

        _, _, script = repo.scripts[0]
        assert 'CREATE TABLE t (id int);\n' in script

    def test_reloads_the_model_after_success(self, repo, tmp_path):
        repo._replace_database_contents([_sql(tmp_path, 's.sql', 'SELECT 1;')])

        repo.model.reconnect.assert_called_once_with(reload=True)

    def test_failure_says_the_database_is_unchanged(self, repo, tmp_path):
        repo.database.execute_pg_command.side_effect = Exception("psql: syntax error")

        with pytest.raises(RepoError, match=r"schema-1\.0\.0\.sql \+ data-1\.0\.0\.sql; it was left unchanged"):
            repo._replace_database_contents([
                _sql(tmp_path, 'schema-1.0.0.sql', 'x'),
                _sql(tmp_path, 'data-1.0.0.sql', 'y')])

        repo.model.reconnect.assert_not_called()

    def test_temporary_script_is_removed(self, repo, tmp_path):
        repo._replace_database_contents([_sql(tmp_path, 's.sql', 'SELECT 1;')])
        _, script, _ = repo.scripts[0]
        assert not script.exists()

    def test_temporary_script_is_removed_on_failure(self, repo, tmp_path):
        seen = []

        def fail(*args, **kwargs):
            seen.append(Path(args[args.index('-f') + 1]))
            raise Exception("psql: syntax error")
        repo.database.execute_pg_command.side_effect = fail

        with pytest.raises(RepoError):
            repo._replace_database_contents([_sql(tmp_path, 's.sql', 'x')])

        assert seen and not seen[0].exists()


    def test_unexpected_error_is_a_repo_error(self, repo, tmp_path):
        """A file that cannot be read, for instance."""
        with pytest.raises(RepoError, match="Database restoration failed"):
            repo._replace_database_contents([tmp_path / 'missing.sql'])

        repo.database.execute_pg_command.assert_not_called()


class TestResetSchemasStatementsQuoting:

    def test_double_quote_in_a_schema_name_is_escaped(self):
        repo = Mock()
        repo.model.execute_query = Mock(return_value=[{'nspname': 'we"ird'}])

        statements = SchemaRestore(repo)._reset_schemas_statements()

        assert 'DROP SCHEMA IF EXISTS "we""ird" CASCADE' in statements
