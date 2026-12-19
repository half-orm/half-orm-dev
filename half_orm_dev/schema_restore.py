"""
The database rebuilt from a snapshot (schema-X.Y.Z.sql and data-X.Y.Z.sql in
.hop/model/) or from a pg_dump file, in one transaction: on a failure it is
left as it was.
"""

from __future__ import annotations

import os
import re
import shutil

from pathlib import Path
from typing import Optional, Tuple

from half_orm_dev.errors import RepoError
from half_orm_dev.schema_sections import REFRESH_MATERIALIZED_VIEWS, split_at_post_data


def _pg_command_error_detail(e: Exception) -> str:
    """Format a psql/pg_dump failure with its actual stderr, when available.

    str(subprocess.CalledProcessError) only shows the command and exit
    code - the actual SQL error psql printed to stderr (e.g. which
    statement failed and why) is on e.stderr and would otherwise be
    silently dropped from every RepoError raised around a restore.
    """
    stderr = getattr(e, 'stderr', None)
    if stderr:
        return f"{e}\n{stderr.strip() if isinstance(stderr, str) else stderr}"
    return str(e)


class SchemaRestore:
    """Restores the database of a Repo."""

    def __init__(self, repo):
        self._repo = repo

    def _reset_schemas_statements(self) -> list:
        """The statements that drop all user schemas with CASCADE (including
        half_orm_meta), then recreate an empty public schema.

        They are run by _replace_database_contents, in the same transaction
        as the files restored after them.

        Note: Database-level objects persist and are NOT reset:
        - Extensions (will be recreated by schema.sql with IF NOT EXISTS)
        - Foreign Data Wrappers and servers
        - Event triggers
        - Database settings (ALTER DATABASE SET)

        This is by design: these objects are typically configured once
        and should persist across schema resets.
        """
        schemas_to_drop = {'half_orm_meta', 'half_orm_meta.view'}

        # Enumerate schemas from the PostgreSQL catalog rather than from
        # model.desc(), which only lists *relations*: a schema holding
        # no table/view (only functions, types, sequences - or nothing at
        # all) is invisible there, so it would survive the reset and then
        # collide with the CREATE SCHEMA emitted by the file being
        # restored ("schema already exists"), leaving the database in a
        # state that no longer matches the dump.
        cursor = self._repo.model.execute_query(
            "SELECT nspname FROM pg_catalog.pg_namespace "
            "WHERE nspname NOT IN ('pg_catalog', 'information_schema') "
            "AND nspname NOT LIKE 'pg\\_%'"
        )
        for row in cursor:
            schemas_to_drop.add(row['nspname'])

        statements = []
        for schema_name in sorted(schemas_to_drop):
            quoted = schema_name.replace('"', '""')
            statements.append(f'DROP SCHEMA IF EXISTS "{quoted}" CASCADE')

        # Recreate public schema (PostgreSQL standard schema)
        # The public schema is expected to exist by many applications and tools
        if 'public' in schemas_to_drop:
            statements.append('CREATE SCHEMA public')
            statements.append('GRANT ALL ON SCHEMA public TO public')
        return statements

    @staticmethod
    def _append_file(script, sql_file) -> None:
        script.write(f'\n-- {Path(sql_file).name}\n')
        with open(sql_file, encoding='utf-8') as source:
            shutil.copyfileobj(source, script)
        script.write('\n')

    @classmethod
    def _append_snapshot(cls, script, schema_file, data_file) -> None:
        """The published schema and data, in the order of pg_dump: the data
        before the indexes, constraints and triggers, so that the rows are
        restored as they were published (see schema_sections)."""
        before, after = split_at_post_data(Path(schema_file).read_text(encoding='utf-8'))
        script.write(f'\n-- {Path(schema_file).name}\n{before}\n')
        cls._append_file(script, data_file)
        script.write(f'\n-- {Path(schema_file).name}, after the data\n{after}\n')
        script.write(REFRESH_MATERIALIZED_VIEWS)

    def _replace_database_contents(self, sql_files, snapshot: bool = False) -> None:
        """Replace every user schema with what `sql_files` create, atomically.

        The drops and the files run in one psql transaction (`-1`, with
        ON_ERROR_STOP): when any statement fails, PostgreSQL rolls all of
        it back and the database is left as it was. Dropping through the
        Model and then loading with psql used to be separate steps, so a
        file that failed to load left a database with no schema at all --
        not even half_orm_meta, without which half_orm dev does not start.

        The files are concatenated into one script after the drops: psql -f
        through Docker reads a single file (from stdin).

        Args:
            sql_files: the files to load, in this order.
            snapshot: `sql_files` is the schema and the data of a published
                version: the data is loaded inside the schema.

        Raises:
            RepoError: if the restore fails (the database is unchanged), or
                for any unexpected error around it.
        """
        import tempfile

        names = ' + '.join(Path(f).name for f in sql_files)
        script = None
        try:
            statements = self._reset_schemas_statements()
            script = tempfile.NamedTemporaryFile(
                'w', encoding='utf-8', suffix='.sql', prefix='hop-restore-', delete=False)
            with script:
                script.write(''.join(f'{statement};\n' for statement in statements))
                if snapshot:
                    self._append_snapshot(script, *sql_files)
                else:
                    for sql_file in sql_files:
                        self._append_file(script, sql_file)
                # The snapshot carries the half_orm_meta of its time (#68)
                from half_orm_dev.database import HALF_ORM_META_UPDATES
                script.write('\n-- half_orm_meta-updates.sql\n')
                with open(HALF_ORM_META_UPDATES, encoding='utf-8') as source:
                    shutil.copyfileobj(source, script)
                script.write('\n')
            try:
                self._repo.database.execute_pg_command(
                    'psql', '-X', '-1', '-v', 'ON_ERROR_STOP=1',
                    '-d', self._repo.database_name, '-f', script.name
                )
            except Exception as e:
                raise RepoError(
                    f"Failed to restore the database from {names}; it was left "
                    f"unchanged: {_pg_command_error_detail(e)}"
                ) from e
            self._repo.model.reconnect(reload=True)
        except RepoError:
            raise
        except Exception as e:
            raise RepoError(f"Database restoration failed: {e}") from e
        finally:
            if script is not None:
                os.unlink(script.name)

    def restore_database_from_schema(self) -> None:
        """
        Restore database from model/schema.sql and its data snapshot.

        Restores database to clean production state by dropping all user schemas
        and loading the schema structure and its matching data snapshot
        (half_orm_meta bookkeeping + all application data).
        Used for patch development (patch apply).

        Process:
        1. Verify model/schema.sql exists (file or symlink)
        2. Drop all user schemas with CASCADE (no superuser privileges needed)
        3. Load model/schema.sql, with model/data-X.Y.Z.sql (if it exists)
           before its indexes, constraints and triggers
        4. Fill the materialized views
        5. Reload halfORM Model metadata cache

        The method uses DROP SCHEMA CASCADE instead of dropdb/createdb, allowing
        operation without CREATEDB privilege or superuser access. This makes it
        compatible with cloud databases (RDS, Azure) and restricted environments.

        File Resolution:
        - Accepts model/schema.sql as regular file or symlink
        - Symlink typically points to versioned schema-X.Y.Z.sql file
        - Follows symlink automatically during psql execution
        - Deduces version from schema.sql symlink target to find the matching
          model/data-X.Y.Z.sql
        - Missing data file is silently skipped (backward compatibility)

        Error Handling:
        - Raises RepoError if model/schema.sql not found
        - Raises RepoError if schema drop fails
        - Raises RepoError if psql schema/data load fails
        - On any failure the database is left unchanged (one transaction,
          see _replace_database_contents)

        Usage Context:
        - Called by clone_repo workflow (from-scratch installation)
        - Called by apply-patch workflow (Step 1: Database Restoration)
        - Ensures clean state with all reference data before applying patches

        Returns:
            None

        Raises:
            RepoError: If schema file not found
            RepoError: If database restoration fails at any step

        Examples:
            # Restore database from model/schema.sql before applying patch
            repo.restore_database_from_schema()
            # Database now contains: schema + data

            # Typical apply-patch workflow
            repo.restore_database_from_schema()  # Step 1: Clean state + all data
            patch_mgr.apply_patch_files("456-user-auth", repo.model)  # Step 2: Apply patch

            # With versioned files
            # If schema.sql → schema-1.2.3.sql exists, loads data-1.2.3.sql

        Notes:
            - Uses DROP SCHEMA CASCADE - no superuser or CREATEDB privilege required
            - Works on cloud databases (AWS RDS, Azure Database, etc.)
            - Uses Model.reconnect(reload=True) to refresh metadata cache
            - Supports both schema.sql file and schema.sql -> schema-X.Y.Z.sql symlink
            - Data file is optional (backward compatibility)
            - All PostgreSQL commands use repository connection configuration
        """
        # 1. Verify model/schema.sql exists
        schema_path = Path(self._repo.model_dir) / "schema.sql"

        if not schema_path.exists():
            raise RepoError(
                f"Schema file not found: {schema_path}. "
                "Cannot restore database without model/schema.sql."
            )

        # A regular schema.sql (no version to deduce) has no data file.
        data_path, _ = self._deduce_data_path(schema_path)
        self._restore_snapshot(schema_path, data_path)

    def _restore_snapshot(self, schema_path: Path, data_path: Optional[Path]) -> None:
        """Restore a schema snapshot and, when it exists, its data file.

        A missing data file is not an error (backward compatibility: older
        releases published the schema only).
        """
        if data_path is not None and data_path.exists():
            self._replace_database_contents([schema_path, data_path], snapshot=True)
        else:
            self._replace_database_contents([schema_path])

    def restore_database_from_version_schema(self, version: str) -> None:
        """
        Restore database from the published schema/data snapshot of an
        exact past version (model/schema-X.Y.Z.sql), regardless of what
        model/schema.sql currently points to.

        Unlike restore_database_from_schema(), which always targets the
        version model/schema.sql is symlinked to (i.e. the current
        production version), this loads model/schema-{version}.sql
        directly - used by the `restore` CLI command to restore to an
        exact published version instead of silently landing on prod.

        Args:
            version: Exact version string (e.g., "0.3.5") matching an
                existing model/schema-{version}.sql file.

        Raises:
            RepoError: If model/schema-{version}.sql doesn't exist, or if
                restoration fails at any step.
        """
        schema_path = Path(self._repo.model_dir) / f"schema-{version}.sql"

        if not schema_path.exists():
            raise RepoError(
                f"Schema file not found: {schema_path}. "
                f"No published schema snapshot for version {version}."
            )

        self._restore_snapshot(schema_path, Path(self._repo.model_dir) / f"data-{version}.sql")

    def restore_database_from_dump(self, dump_file: Path) -> None:
        """
        Restore database from a pg_dump SQL file.

        Alternative to restore_database_from_schema() for working with
        production data snapshots. Useful for testing patches against
        realistic data.

        Process:
        1. Verify dump file exists
        2. Drop all user schemas with CASCADE
        3. Load dump using psql -f
        4. Reload halfORM Model metadata cache

        Note: Bootstrap scripts are NOT executed since the dump
        already contains the data.

        Args:
            dump_file: Path to SQL dump file (plain text format from pg_dump)

        Raises:
            RepoError: If dump file not found or restoration fails

        Examples:
            # Use production dump for patch development
            repo.restore_database_from_dump(Path("/path/to/prod_dump.sql"))
            patch_mgr.apply_patch_files("456-feature", repo.model)
        """
        dump_path = Path(dump_file)

        if not dump_path.exists():
            raise RepoError(
                f"Dump file not found: {dump_path}. "
                "Please provide a valid pg_dump SQL file."
            )

        # Bootstrap scripts are NOT executed - the dump contains the data
        self._replace_database_contents([dump_path])

    def _deduce_data_path(self, schema_path: Path) -> Tuple[Optional[Path], Optional[str]]:
        """
        Deduce data file path from schema.sql symlink target.

        If schema.sql is a symlink pointing to schema-X.Y.Z.sql,
        returns (Path to data-X.Y.Z.sql, version) in the same directory.
        Always returns a 2-tuple so callers can unconditionally unpack the
        result, even when no version could be deduced.

        Args:
            schema_path: Path to model/schema.sql (may be file or symlink)

        Returns:
            (data_path, version) if version can be deduced, (None, None) otherwise

        Examples:
            # schema.sql → schema-1.2.3.sql
            data_path, version = _deduce_data_path(Path("model/schema.sql"))
            # Returns: (Path("model/data-1.2.3.sql"), "1.2.3")

            # schema.sql is regular file (not symlink)
            data_path, version = _deduce_data_path(Path("model/schema.sql"))
            # Returns: (None, None)
        """
        # Check if schema.sql is a symlink
        if not schema_path.is_symlink():
            return None, None

        # Read symlink target (e.g., "schema-1.2.3.sql")
        try:
            target = Path(os.readlink(schema_path))
        except OSError:
            return None, None

        # Extract version from target filename
        match = re.match(r'schema-(\d+\.\d+\.\d+(?:\.post\d+)?)\.sql$', target.name)
        if not match:
            return None, None

        version = match.group(1)

        # Construct data file path
        data_path = schema_path.parent / f"data-{version}.sql"

        return data_path, version
