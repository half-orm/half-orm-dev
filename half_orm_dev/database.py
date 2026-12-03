"""Provides the Database class
"""

import getpass
import os
import re
import subprocess
import sys
from configparser import ConfigParser

from pathlib import Path
from psycopg import OperationalError
from half_orm.model import Model, CONF_DIR
from half_orm.model_errors import UnknownRelation
from half_orm import utils
from .utils import HOP_PATH

# Updates of half_orm_meta, idempotent (#68): see the file.
HALF_ORM_META_UPDATES = os.path.join(HOP_PATH, 'patches', 'sql', 'half_orm_meta-updates.sql')

class DatabaseError(Exception):
    pass

class DockerNotAvailableError(Exception):
    """
    Raised when Docker is not installed or not running.

    This exception is raised when attempting to use Docker for PostgreSQL
    operations but Docker is not available on the system.

    Examples:
        Docker not installed:
            DockerNotAvailableError("Docker is not installed on this system")

        Docker daemon not running:
            DockerNotAvailableError("Docker daemon is not running")
    """
    pass


class DockerContainerNotFoundError(Exception):
    """
    Raised when specified Docker container does not exist.

    This exception is raised when a database configuration references a
    Docker container that does not exist on the system.

    Examples:
        Container not found:
            DockerContainerNotFoundError(
                "Docker container 'my_postgres' not found. "
                "Run: docker ps -a to list containers"
            )
    """
    pass


class DockerContainerNotRunningError(Exception):
    """
    Raised when Docker container exists but is not running.

    This exception is raised when a Docker container exists but is in a
    stopped state and cannot execute PostgreSQL commands.

    Examples:
        Container stopped:
            DockerContainerNotRunningError(
                "Docker container 'my_postgres' exists but is not running. "
                "Run: docker start my_postgres"
            )
    """
    pass


class Database:
    """Reads and writes the halfORM connection file
    """

    def __init__(self, repo, get_release=True):
        self.__repo = repo
        self.__model = None
        self.__last_release = None
        # Use database_name for DB connection (may differ from package_name after clone)
        db_name = self.__repo.database_name
        if db_name:
            try:
                self.__model = Model(
                    db_name, with_half_orm_meta=self.__repo.with_half_orm_meta,
                )
                self.__init(db_name, get_release)
            except OperationalError as err:
                if not self.__repo.new:
                    utils.error(err, 1)

    def __call__(self, name):
        return self.__class__(self.__repo)

    def __init(self, name, get_release=True):
        self.__name = name
        if get_release and self.__repo.devel:
            self.__last_release = self.last_release

    @property
    def name(self):
        return self.__name

    @property
    def last_release(self):
        "Returns the last release"
        self.__last_release = next(
            self.__model.get_relation_class('half_orm_meta.view.hop_last_release')().ho_select())
        return self.__last_release

    @property
    def last_release_s(self):
        """The last release: X.Y.Z, X.Y.Z.postN for a hotfix (#68),
        X.Y.Z-rcN for a release candidate (a staging server, #69).
        """
        release = self.last_release
        version = '{major}.{minor}.{patch}'.format(**release)
        if release['pre_release'] == 'post':
            version += f".post{release['pre_release_num']}"
        elif release['pre_release'] == 'rc':
            version += f"-rc{release['pre_release_num']}"
        return version

    def update_half_orm_meta(self):
        """Bring half_orm_meta up to date (half_orm_meta-updates.sql, idempotent).

        Run before `upgrade` in production: the database may predate
        the updates (e.g. a hotfix recorded with pre_release = 'post').
        """
        self.execute_pg_command(
            'psql', '-X', '-1', '-v', 'ON_ERROR_STOP=1', '-q',
            '-d', self.__name, '-f', HALF_ORM_META_UPDATES)
        self.__model.reconnect(reload=True)

    @property
    def model(self):
        "The model (halfORM) of the database"
        return self.__model

    @property
    def state(self):
        "The state (str) of the database"
        res = ['[Database]']
        res.append(f'- name: {self.__name}')
        res.append(f"- user: {self._get_connection_params()['user']}")
        res.append(f"- host: {self._get_connection_params()['host']}")
        port = self._get_connection_params()['port']
        res.append(f"- port: {port or os.environ.get('PGPORT', 5432)}")
        prod = utils.Color.blue(
            True) if self._get_connection_params()['production'] else False
        res.append(f'- production: {prod}')
        if self.__repo.devel:
            res.append(f'- last release: {self.last_release_s}')
        return '\n'.join(res)

    @property
    def production(self):
        "Returns whether the database is tagged in production or not."
        return self.__model._production_mode

    def init(self, name):
        """Called when creating a new repo.
        Tries to read the connection parameters and then connect to
        the database.
        """
        try:
            self.__init(name, get_release=False)
        except FileNotFoundError:
            pass
        return self.__init_db()

    def __init_db(self):
        """Tries to connect to the database. If unsuccessful, creates the
        database and initializes it with half_orm_meta.
        """
        try:
            self.__model = Model(self.__name)
        except OperationalError:
            sys.stderr.write(f"The database '{self.__name}' does not exist.\n")
            create = input('Do you want to create it (Y/n): ') or "y"
            if create.upper() == 'Y':
                self.execute_pg_command('createdb')
            else:
                utils.error(
                    f'Aborting! Please remove {self.__name} directory.\n', exit_code=1)
        self.__model = Model(self.__name)
        if self.__repo.devel:
            try:
                self.__model.get_relation_class('half_orm_meta.hop_release')
            except UnknownRelation:
                hop_init_sql_file = os.path.join(
                    HOP_PATH, 'patches', 'sql', 'half_orm_meta.sql')
                self.execute_pg_command(
                    'psql', '-f', hop_init_sql_file, stdout=subprocess.DEVNULL)
                self.execute_pg_command('psql', '-f', HALF_ORM_META_UPDATES)
                self.__model.reconnect(reload=True)
                self.__last_release = self.register_release(
                    major=0, minor=0, patch=0, changelog='Initial release')
        return self(self.__name)

    def execute_pg_command(self, *command_args, database_name=None):
        """Execute PostgreSQL command with instance's connection parameters."""
        return self._execute_pg_command(
            database_name or self.__name,
            self._get_connection_params(),
            *command_args
        )

    def register_release(self, major, minor, patch, pre_release='', pre_release_num='', changelog=None):
        """
        Register the release into half_orm_meta.hop_release.

        Args:
            major: Major version number
            minor: Minor version number
            patch: Patch version number
            pre_release: Pre-release type ('alpha', 'beta', 'rc', or '' for production)
            pre_release_num: Pre-release number (e.g., '1' for rc1)
            changelog: Optional changelog text
        """
        return self.__model.get_relation_class('half_orm_meta.hop_release')(
            major=major, minor=minor, patch=patch,
            pre_release=pre_release, pre_release_num=pre_release_num,
            changelog=changelog
        ).ho_insert()

    def _generate_schema_sql(self, version: str, model_dir: Path) -> Path:
        """
        Generate versioned schema SQL dump.

        Creates model/schema-{version}.sql with current database structure
        using pg_dump --schema-only. Creates model/data-{version}.sql with
        the complete data snapshot (half_orm_meta bookkeeping + all
        application data) using pg_dump --data-only, so a fresh instance
        restored from these two files is immediately usable - no separate
        script execution needed. Updates model/schema.sql symlink to point
        to the new version.

        This method is used by:
        - init-project: Generate initial schema-0.0.0.sql after database setup
        - deploy-to-prod: Generate schema-X.Y.Z.sql after production deployment

        Version History Strategy:
        - Only production versions are saved (X.Y.Z)
        - Stage and RC versions are NOT saved
        - Hotfixes overwrite the base version (1.3.4-hotfix1 overwrites 1.3.4)
        - Git history preserves old versions if needed

        Args:
            version: Version string (e.g., "0.0.0", "1.3.4", "2.0.0")
            model_dir: Path to model/ directory where schema files are stored

        Returns:
            Path to generated schema file (model/schema-{version}.sql)

        Raises:
            DatabaseError: If pg_dump command fails
            FileNotFoundError: If model_dir does not exist
            PermissionError: If cannot write to model_dir or create symlink
            ValueError: If version format is invalid

        Examples:
            # During init-project - create initial schema
            from pathlib import Path
            model_dir = Path("/project/model")
            schema_path = database._generate_schema_sql("0.0.0", model_dir)
            # → Creates model/schema-0.0.0.sql
            # → Creates model/data-0.0.0.sql
            # → Creates symlink model/schema.sql → schema-0.0.0.sql
            # → Returns Path("/project/model/schema-0.0.0.sql")

            # During deploy-to-prod - save production schema
            schema_path = database._generate_schema_sql("1.3.4", model_dir)
            # → Creates model/schema-1.3.4.sql
            # → Creates model/data-1.3.4.sql
            # → Updates symlink model/schema.sql → schema-1.3.4.sql

        File Structure Created:
            model/
            ├── schema.sql       # Symlink to current version
            ├── schema-0.0.0.sql # Initial version (structure)
            ├── data-0.0.0.sql   # Initial version (half_orm_meta + app data)
            ├── schema-1.0.0.sql # Production version (structure)
            ├── data-1.0.0.sql   # Production version (half_orm_meta + app data)
            ├── schema-1.3.4.sql # Latest production version (current)
            ├── data-1.3.4.sql   # Latest production version (current)
            └── ...

        Notes:
            - Uses pg_dump --schema-only for structure (no data)
            - Uses pg_dump --data-only for data (all tables: half_orm_meta
              bookkeeping and application data alike)
            - Symlink is relative (schema.sql → schema-X.Y.Z.sql)
            - No symlink for data (version deduced from schema.sql)
            - Existing symlink is replaced atomically
            - Version format should be X.Y.Z (semantic versioning)
        """
        # Validate version format (X.Y.Z where X, Y, Z are integers)
        # X.Y.Z, or X.Y.Z.postN for a hotfix (#67)
        version_pattern = r'^\d+\.\d+\.\d+(\.post\d+)?$'
        if not re.match(version_pattern, version):
            raise ValueError(
                f"Invalid version format: '{version}'. "
                f"Expected semantic versioning (X.Y.Z, e.g., '1.3.4')"
            )

        # Validate model_dir exists
        if not model_dir.exists():
            raise FileNotFoundError(
                f"Model directory does not exist: {model_dir}"
            )

        if not model_dir.is_dir():
            raise FileNotFoundError(
                f"Model path exists but is not a directory: {model_dir}"
            )

        # Construct versioned schema file path
        schema_file = model_dir / f"schema-{version}.sql"
        temp_schema_file = model_dir / f".schema-{version}.sql.tmp"

        # Generate schema dump using pg_dump
        try:
            self.execute_pg_command(
                'pg_dump',
                self.__name,
                '--schema-only',
                '--no-owner',
                '-f',
                str(temp_schema_file)
            )

            # Filter out version-specific lines for cross-version compatibility
            content = temp_schema_file.read_text()
            filtered_lines = []
            # SET commands that are version-specific and should be removed
            version_specific_sets = (
                'SET transaction_timeout',  # PG17+
            )
            for line in content.split('\n'):
                # Skip \restrict and \unrestrict lines
                if line.startswith('\\restrict') or line.startswith('\\unrestrict'):
                    continue
                # Skip "-- Dumped from/by" comments (version-specific)
                if line.startswith('-- Dumped from') or line.startswith('-- Dumped by'):
                    continue
                # Skip version-specific SET commands
                if any(line.startswith(s) for s in version_specific_sets):
                    continue
                filtered_lines.append(line)

            schema_file.write_text('\n'.join(filtered_lines))
        except Exception as e:
            raise Exception(f"Failed to generate schema SQL: {e}") from e
        finally:
            # Clean up temporary file
            if temp_schema_file.exists():
                temp_schema_file.unlink()

        self._generate_data_sql(version, model_dir)

        # Create or update symlink
        symlink_path = model_dir / "schema.sql"
        symlink_target = f"schema-{version}.sql"  # Relative path

        try:
            # Remove existing symlink if it exists
            if symlink_path.exists() or symlink_path.is_symlink():
                symlink_path.unlink()

            # Create new symlink (relative)
            symlink_path.symlink_to(symlink_target)

        except PermissionError as e:
            raise PermissionError(
                f"Permission denied: cannot create symlink in {model_dir}"
            ) from e
        except OSError as e:
            raise OSError(
                f"Failed to create symlink {symlink_path} → {symlink_target}: {e}"
            ) from e

        return schema_file

    def _generate_data_sql(self, version: str, model_dir: Path) -> Path:
        """
        Generate model/data-{version}.sql: a full pg_dump --data-only
        snapshot (half_orm_meta bookkeeping + all application data) for
        the given version.

        Extracted out of _generate_schema_sql() so it can also be called
        standalone by the metadata->data migration (which needs to
        backfill this file for a project's already-published current
        version, without touching schema-{version}.sql or the symlink).

        Args:
            version: Version string (e.g., "1.3.4")
            model_dir: Path to model/ directory where the file is written

        Returns:
            Path to the generated data file (model/data-{version}.sql)

        Raises:
            Exception: If pg_dump fails
        """
        data_file = model_dir / f"data-{version}.sql"
        temp_file = model_dir / f".data-{version}.sql.tmp"

        try:
            # Dump to temporary file (no --table= restriction: this file
            # must be a complete, self-contained snapshot for a fresh
            # instance - half_orm_meta bookkeeping and application data
            # alike)
            self.execute_pg_command(
                'pg_dump',
                self.__name,
                '--data-only',
                '-f',
                str(temp_file)
            )

            # Filter to keep only COPY blocks (COPY ... FROM stdin; ... \.)
            # and the SELECT pg_catalog.setval(...) calls pg_dump emits
            # after them - dropping those would leave every serial/identity
            # sequence at its default start value, causing the next INSERT
            # relying on it to collide with rows restored by COPY. Version-
            # specific SET commands are what we actually want to avoid.
            content = temp_file.read_text()
            filtered_lines = []
            in_copy_block = False
            for line in content.split('\n'):
                if line.startswith('COPY '):
                    in_copy_block = True
                if in_copy_block:
                    filtered_lines.append(line)
                if line == '\\.':
                    in_copy_block = False
                    filtered_lines.append('')  # Empty line between blocks
                elif not in_copy_block and line.startswith('SELECT pg_catalog.setval('):
                    filtered_lines.append(line)

            data_file.write_text('\n'.join(filtered_lines))
        except Exception as e:
            raise Exception(f"Failed to generate data SQL: {e}") from e
        finally:
            if temp_file.exists():
                temp_file.unlink()

        return data_file

    @classmethod
    def _save_configuration(cls, database_name, connection_params):
        """
        Save connection parameters to configuration file.

        Args:
            database_name (str): PostgreSQL database name
            connection_params (dict): Complete connection parameters

        Returns:
            str: Path to saved configuration file

        Raises:
            OSError: If configuration directory is not writable
        """
        # from half_orm.model import CONF_DIR

        # Ensure configuration directory exists and is writable
        if not os.path.exists(CONF_DIR):
            os.makedirs(CONF_DIR, exist_ok=True)

        if not os.access(CONF_DIR, os.W_OK):
            raise OSError(f"Configuration directory {CONF_DIR} is not writable")

        # Create configuration file path
        config_file = os.path.join(CONF_DIR, database_name)

        # Create and populate configuration
        config = ConfigParser()
        config.add_section('database')
        config.set('database', 'name', database_name)
        config.set('database', 'user', connection_params['user'])
        config.set('database', 'password', connection_params['password'] or '')
        config.set('database', 'host', connection_params['host'])
        config.set('database', 'port', str(connection_params['port']))
        config.set('database', 'production', str(connection_params['production']))
        config.set('database', 'docker_container', connection_params.get('docker_container', ''))

        # Write configuration file
        with open(config_file, 'w') as f:
            config.write(f)

        return config_file

    @classmethod
    def _check_docker_available(cls) -> bool:
        """
        Check if Docker is available on the system.

        Verifies that Docker is installed and the Docker daemon is running
        by executing 'docker --version'.

        Returns:
            bool: True if Docker is available, False otherwise

        Examples:
            >>> Database._check_docker_available()
            True  # Docker is installed and running

            >>> Database._check_docker_available()
            False  # Docker not installed or daemon not running
        """
        try:
            result = subprocess.run(
                ['docker', '--version'],
                capture_output=True,
                text=True,
                check=True,
                timeout=5
            )
            return result.returncode == 0
        except (subprocess.CalledProcessError, FileNotFoundError, subprocess.TimeoutExpired):
            return False

    @classmethod
    def _check_docker_container_exists(cls, container_name: str) -> bool:
        """
        Check if a Docker container exists (running or stopped).

        Uses 'docker inspect' to verify container existence. This checks
        for containers in any state (running, stopped, paused, etc.).

        Args:
            container_name (str): Name or ID of the Docker container

        Returns:
            bool: True if container exists, False otherwise

        Examples:
            >>> Database._check_docker_container_exists('my_postgres')
            True  # Container exists

            >>> Database._check_docker_container_exists('nonexistent')
            False  # Container does not exist
        """
        try:
            result = subprocess.run(
                ['docker', 'inspect', container_name],
                capture_output=True,
                text=True,
                check=True,
                timeout=5
            )
            return result.returncode == 0
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
            return False

    @classmethod
    def _check_docker_container_running(cls, container_name: str) -> bool:
        """
        Check if a Docker container is currently running.

        Uses 'docker inspect' to check the container's running state.
        Returns False if container doesn't exist or is stopped.

        Args:
            container_name (str): Name or ID of the Docker container

        Returns:
            bool: True if container is running, False otherwise

        Examples:
            >>> Database._check_docker_container_running('my_postgres')
            True  # Container is running

            >>> Database._check_docker_container_running('stopped_container')
            False  # Container exists but is stopped
        """
        try:
            result = subprocess.run(
                ['docker', 'inspect', '-f', '{{.State.Running}}', container_name],
                capture_output=True,
                text=True,
                check=True,
                timeout=5
            )
            # Docker inspect returns "true" or "false" as string
            return result.stdout.strip().lower() == 'true'
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
            return False

    @classmethod
    def _get_docker_container_info(cls, container_name: str) -> dict:
        """
        Get detailed information about a Docker container.

        Retrieves container status, ID, and other relevant information
        using 'docker inspect'. Useful for debugging and error messages.

        Args:
            container_name (str): Name or ID of the Docker container

        Returns:
            dict: Container information with keys:
                - exists (bool): Whether container exists
                - running (bool): Whether container is running
                - status (str): Container status (running, exited, etc.)
                - id (str): Container ID (first 12 chars)
                - name (str): Container name

        Examples:
            >>> info = Database._get_docker_container_info('my_postgres')
            >>> print(info)
            {
                'exists': True,
                'running': True,
                'status': 'running',
                'id': '3f8d9a2b1c4e',
                'name': 'my_postgres'
            }
        """
        info = {
            'exists': False,
            'running': False,
            'status': 'unknown',
            'id': '',
            'name': container_name
        }

        # Check if container exists
        if not cls._check_docker_container_exists(container_name):
            return info

        info['exists'] = True

        try:
            # Get container status
            result = subprocess.run(
                ['docker', 'inspect', '-f', '{{.State.Status}}', container_name],
                capture_output=True,
                text=True,
                check=True,
                timeout=5
            )
            info['status'] = result.stdout.strip()
            info['running'] = info['status'] == 'running'

            # Get container ID
            result = subprocess.run(
                ['docker', 'inspect', '-f', '{{.Id}}', container_name],
                capture_output=True,
                text=True,
                check=True,
                timeout=5
            )
            info['id'] = result.stdout.strip()[:12]  # First 12 chars

        except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
            pass

        return info

    @classmethod
    def _execute_native_pg_command(cls, database_name, connection_params, *command_args):
        """
        Execute PostgreSQL command on native PostgreSQL installation.

        This is the original implementation extracted from _execute_pg_command().
        Executes PostgreSQL commands (psql, createdb, pg_dump, etc.) on a
        native PostgreSQL installation using environment variables.

        Args:
            database_name (str): PostgreSQL database name
            connection_params (dict): Connection parameters (host, port, user, password)
            *command_args: PostgreSQL command and arguments

        Returns:
            subprocess.CompletedProcess: Command execution result

        Raises:
            subprocess.CalledProcessError: If PostgreSQL command fails

        Examples:
            >>> Database._execute_native_pg_command(
            ...     'my_db',
            ...     {'host': 'localhost', 'port': 5432, 'user': 'dev', 'password': 'secret'},
            ...     'createdb', 'my_db'
            ... )
        """
        # Prepare environment variables for PostgreSQL commands
        env = os.environ.copy()
        pg_env_keys = {'user': 'PGUSER', 'host': 'PGHOST', 'port': 'PGPORT', 'password': 'PGPASSWORD'}
        env.update({
            pg_env_keys[k]: str(v)
            for k, v in connection_params.items()
            if k in pg_env_keys and v
        })

        # Execute PostgreSQL command
        result = subprocess.run(
            command_args,
            env=env,
            capture_output=True,
            text=True,
            check=True
        )

        return result


    @classmethod
    def _execute_docker_pg_command(cls, container_name, database_name, connection_params, *command_args):
        """
        Execute PostgreSQL command inside a Docker container.

        Handles Docker-specific challenges:
        - Adds -U option to avoid "role 'root' does not exist" errors
        - Manages psql -f by reading files on host and passing via stdin
        - Manages pg_dump -f by capturing stdout and writing to host

        Args:
            container_name (str): Docker container name
            database_name (str): PostgreSQL database name
            connection_params (dict): Connection parameters (user, password)
            *command_args: PostgreSQL command and arguments

        Returns:
            subprocess.CompletedProcess: Command execution result

        Raises:
            DockerNotAvailableError: If Docker is not installed or not running
            DockerContainerNotFoundError: If container does not exist
            DockerContainerNotRunningError: If container exists but is stopped
            subprocess.CalledProcessError: If PostgreSQL command fails

        Examples:
            # psql -f (reads file on host, passes via stdin)
            >>> Database._execute_docker_pg_command(
            ...     'my_postgres', 'my_db',
            ...     {'user': 'postgres', 'password': 'secret'},
            ...     'psql', '-d', 'my_db', '-f', '/path/to/schema.sql'
            ... )

            # pg_dump -f (captures stdout, writes to host)
            >>> Database._execute_docker_pg_command(
            ...     'my_postgres', 'my_db',
            ...     {'user': 'postgres', 'password': 'secret'},
            ...     'pg_dump', 'my_db', '--schema-only', '-f', '/path/to/dump.sql'
            ... )
        """
        # ═══════════════════════════════════════════════════════════════════
        # STEP 1: Check Docker availability
        # ═══════════════════════════════════════════════════════════════════
        if not cls._check_docker_available():
            raise DockerNotAvailableError(
                "Docker is not installed or not running.\n"
                "Install Docker: https://docs.docker.com/get-docker/"
            )

        # ═══════════════════════════════════════════════════════════════════
        # STEP 2: Check container exists
        # ═══════════════════════════════════════════════════════════════════
        if not cls._check_docker_container_exists(container_name):
            raise DockerContainerNotFoundError(
                f"Docker container '{container_name}' not found.\n"
                f"Run: docker ps -a  # to list all containers\n"
                f"Or create a new PostgreSQL container:\n"
                f"  docker run -d --name {container_name} -e POSTGRES_PASSWORD=postgres postgres:17"
            )

        # ═══════════════════════════════════════════════════════════════════
        # STEP 3: Check container is running
        # ═══════════════════════════════════════════════════════════════════
        if not cls._check_docker_container_running(container_name):
            container_info = cls._get_docker_container_info(container_name)
            raise DockerContainerNotRunningError(
                f"Docker container '{container_name}' exists but is not running.\n"
                f"Status: {container_info['status']}\n"
                f"Run: docker start {container_name}"
            )

        # ═══════════════════════════════════════════════════════════════════
        # STEP 4: Handle file operations (psql -f, pg_dump -f)
        # ═══════════════════════════════════════════════════════════════════
        command_list = list(command_args)
        modified_command = command_list.copy()
        sql_input = None      # For psql -f (stdin)
        output_file = None    # For pg_dump -f (stdout redirect)

        command_name = command_list[0] if len(command_list) > 0 else ''

        # ────────────────────────────────────────────────────────────────────
        # Case 1: psql -f <file> → Read file and pass via stdin
        # ────────────────────────────────────────────────────────────────────
        if command_name == 'psql':
            try:
                f_index = command_list.index('-f')
                if f_index + 1 < len(command_list):
                    host_file_path = command_list[f_index + 1]

                    # Read SQL file content on host
                    with open(host_file_path, 'r', encoding='utf-8') as f:
                        sql_input = f.read()

                    # Remove -f option from command (will use stdin)
                    modified_command = command_list[:f_index] + command_list[f_index+2:]
            except (ValueError, FileNotFoundError, OSError):
                # -f not found or file read failed, use original command
                pass

        # ────────────────────────────────────────────────────────────────────
        # Case 2: pg_dump -f <file> → Remove -f and capture stdout
        # ────────────────────────────────────────────────────────────────────
        elif command_name == 'pg_dump':
            try:
                f_index = command_list.index('-f')
                if f_index + 1 < len(command_list):
                    output_file = command_list[f_index + 1]

                    # Remove -f option (will capture stdout)
                    modified_command = command_list[:f_index] + command_list[f_index+2:]
            except ValueError:
                # -f not found, use original command
                pass

        # ═══════════════════════════════════════════════════════════════════
        # STEP 5: Prepare PostgreSQL command with -U option
        # ═══════════════════════════════════════════════════════════════════
        # CRITICAL: Add -U <user> to avoid "role 'root' does not exist" error
        # docker exec runs as root, but we need PostgreSQL user

        pg_user = connection_params['user']

        if len(modified_command) > 0:
            pg_command = modified_command[0]  # e.g., 'createdb', 'psql', 'pg_dump'
            command_args_rest = modified_command[1:]

            # Insert -U <user> after command name
            final_command = [pg_command, '-U', pg_user] + command_args_rest
        else:
            final_command = modified_command

        # ═══════════════════════════════════════════════════════════════════
        # STEP 6: Prepare Docker exec command
        # ═══════════════════════════════════════════════════════════════════
        docker_cmd = ['docker', 'exec', '-i', container_name] + final_command

        # ═══════════════════════════════════════════════════════════════════
        # STEP 7: Prepare environment variables
        # ═══════════════════════════════════════════════════════════════════
        env = os.environ.copy()

        # Set password if provided (PGPASSWORD for authentication)
        if connection_params.get('password'):
            env['PGPASSWORD'] = connection_params['password']

        # ═══════════════════════════════════════════════════════════════════
        # STEP 8: Execute command with appropriate I/O handling
        # ═══════════════════════════════════════════════════════════════════

        if sql_input:
            # ──────────────────────────────────────────────────────────────
            # psql -f: Pass SQL content via stdin
            # ──────────────────────────────────────────────────────────────
            result = subprocess.run(
                docker_cmd,
                env=env,
                input=sql_input,
                capture_output=True,
                text=True,
                check=True
            )

        elif output_file:
            # ──────────────────────────────────────────────────────────────
            # pg_dump -f: Capture stdout and write to host file
            # ──────────────────────────────────────────────────────────────
            result = subprocess.run(
                docker_cmd,
                env=env,
                capture_output=True,
                text=True,
                check=True
            )

            # Write stdout to output file on host
            with open(output_file, 'w', encoding='utf-8') as f:
                f.write(result.stdout)

        else:
            # ──────────────────────────────────────────────────────────────
            # Standard execution (no file operations)
            # ──────────────────────────────────────────────────────────────
            result = subprocess.run(
                docker_cmd,
                env=env,
                capture_output=True,
                text=True,
                check=True
            )

        return result


    @classmethod
    def _execute_pg_command(cls, database_name, connection_params, *command_args):
        """
        Execute PostgreSQL command with connection parameters (native or Docker).

        Routes command execution to either native PostgreSQL or Docker container
        based on the presence of 'docker_container' in connection_params.

        **Mode Detection**:
        - If docker_container is present and non-empty → Docker mode
        - Otherwise → Native PostgreSQL mode

        Args:
            database_name (str): PostgreSQL database name
            connection_params (dict): Connection parameters including optional docker_container
            *command_args: PostgreSQL command arguments

        Returns:
            subprocess.CompletedProcess: Command execution result

        Raises:
            DockerNotAvailableError: If Docker mode but Docker not available
            DockerContainerNotFoundError: If Docker mode but container not found
            DockerContainerNotRunningError: If Docker mode but container stopped
            subprocess.CalledProcessError: If PostgreSQL command fails

        Examples:
            # Native PostgreSQL (existing behavior)
            >>> Database._execute_pg_command(
            ...     'my_db',
            ...     {'host': 'localhost', 'port': 5432, 'user': 'dev', 'password': 'secret'},
            ...     'createdb', 'my_db'
            ... )

            # Docker PostgreSQL (new behavior)
            >>> Database._execute_pg_command(
            ...     'my_db',
            ...     {'user': 'postgres', 'password': 'secret', 'docker_container': 'my_postgres'},
            ...     'createdb', 'my_db'
            ... )
        """
        # Detect execution mode based on docker_container presence
        docker_container = connection_params.get('docker_container')

        if docker_container:
            # Docker mode: Execute command inside Docker container
            return cls._execute_docker_pg_command(
                docker_container,
                database_name,
                connection_params,
                *command_args
            )
        else:
            # Native mode: Execute command on native PostgreSQL
            return cls._execute_native_pg_command(
                database_name,
                connection_params,
                *command_args
            )

    @classmethod
    def setup_database(cls, database_name, connection_options, create_db=True, add_metadata=False):
        """
        Configure database connection and install half-orm metadata schemas.

        Replaces the interactive __init_db() method with a non-interactive version
        that accepts connection parameters from CLI options or prompts for missing ones.

        **AUTOMATIC METADATA INSTALLATION**: If create_db=True, metadata is automatically
        installed for the newly created database (add_metadata becomes True automatically).

        Args:
            database_name (str): PostgreSQL database name
            connection_options (dict): Connection parameters from CLI
                - host (str): PostgreSQL host (default: localhost)
                - port (int): PostgreSQL port (default: 5432)
                - user (str): Database user (default: $USER)
                - password (str): Database password (prompts if None)
                - production (bool): Production environment flag
            create_db (bool): Create database if it doesn't exist
            add_metadata (bool): Add half_orm_meta schemas to existing database
                            (automatically True if create_db=True)

        Returns:
            str: Path to saved configuration file

        Raises:
            DatabaseConnectionError: If connection to PostgreSQL fails
            DatabaseCreationError: If database creation fails
            MetadataInstallationError: If metadata schema installation fails

        Process Flow:
            1. Parameter Collection: Use provided options or prompt for missing ones
            2. Connection Test: Verify PostgreSQL connection with provided credentials
            3. Database Setup: Create database if create_db=True, or connect to existing
            4. Metadata Installation: Add half_orm_meta and half_orm_meta.view schemas
            - Automatically installed for newly created databases (create_db=True)
            - Manually requested for existing databases (add_metadata=True)
            5. Configuration Save: Store connection parameters in configuration file
            6. Initial Release: Register version 0.0.0 in metadata

        Examples:
            # Create new database - metadata automatically installed
            Database.setup_database(
                database_name="my_blog_db",
                connection_options={'host': 'localhost', 'user': 'dev', 'password': 'secret'},
                create_db=True  # add_metadata becomes True automatically
            )

            # Add metadata to existing database manually
            Database.setup_database(
                database_name="legacy_db",
                connection_options={'host': 'prod.db.com', 'user': 'admin'},
                create_db=False,
                add_metadata=True  # Explicit metadata installation
            )

            # Connect to existing database without metadata (sync-only mode)
            Database.setup_database(
                database_name="readonly_db",
                connection_options={'host': 'localhost'},
                create_db=False,
                add_metadata=False  # No metadata - sync-only mode
            )
        """
        # Step 1: Validate input parameters
        cls._validate_parameters(database_name, connection_options)

        # Step 2: Collect connection parameters
        complete_params = cls._collect_connection_params(database_name, connection_options)

        # Step 3: Save configuration to file
        config_file = cls._save_configuration(database_name, complete_params)

        # Step 4: Test database connection (create if needed)
        database_created = False  # Track if we created a new database

        try:
            model = Model(database_name)
        except OperationalError:
            if create_db:
                # Create database using PostgreSQL createdb command
                cls._execute_pg_command(database_name, complete_params, 'createdb', database_name)
                database_created = True  # Mark that we created the database
                # Retry connection after creation
                model = Model(database_name)
            else:
                raise OperationalError(f"Database '{database_name}' does not exist and create_db=False")

        # Step 5: Install metadata if requested OR if database was newly created
        # AUTOMATIC BEHAVIOR: newly created databases automatically get metadata
        should_install_metadata = add_metadata or database_created

        if should_install_metadata:
            try:
                model.get_relation_class('half_orm_meta.hop_release')
                # Metadata already exists - skip installation
            except UnknownRelation:
                # Install metadata schemas
                hop_init_sql_file = os.path.join(HOP_PATH, 'patches', 'sql', 'half_orm_meta.sql')
                cls._execute_pg_command(
                    database_name,
                    complete_params,
                    'psql',
                    '-d', database_name,
                    '-f', hop_init_sql_file
                )
                cls._execute_pg_command(
                    database_name, complete_params,
                    'psql', '-d', database_name, '-f', HALF_ORM_META_UPDATES)
                model.reconnect(reload=True)

                # Register initial release 0.0.0
                release_class = model.get_relation_class('half_orm_meta.hop_release')
                release_class(
                    major=0, minor=0, patch=0, changelog='Initial release'
                ).ho_insert()

        return config_file

    @classmethod
    def _validate_parameters(cls, database_name, connection_options):
        """
        Validate input parameters for database setup.

        Args:
            database_name (str): PostgreSQL database name
            connection_options (dict): Connection parameters from CLI

        Raises:
            ValueError: If database_name is invalid
            TypeError: If connection_options is not a dict

        Returns:
            None: Parameters are valid

        Examples:
            # Valid parameters
            Database._validate_parameters("my_db", {'host': 'localhost'})

            # Invalid database name
            Database._validate_parameters("", {})  # Raises ValueError
            Database._validate_parameters(None, {})  # Raises ValueError

            # Invalid connection options
            Database._validate_parameters("my_db", None)  # Raises TypeError
        """
        # Validate database_name
        if database_name is None:
            raise ValueError("Database name cannot be None")

        if not isinstance(database_name, str):
            raise ValueError(f"Database name must be a string, got {type(database_name).__name__}")

        if database_name.strip() == "":
            raise ValueError("Database name cannot be empty")

        # Basic name format validation (PostgreSQL identifier rules)
        database_name = database_name.strip()
        if not database_name.replace('_', '').replace('-', '').isalnum():
            raise ValueError(f"Database name '{database_name}' contains invalid characters. Use only letters, numbers, underscore, and hyphen.")

        if database_name[0].isdigit():
            raise ValueError(f"Database name '{database_name}' cannot start with a digit")

        # Validate connection_options
        if connection_options is None:
            raise TypeError("Connection options cannot be None")

        if not isinstance(connection_options, dict):
            raise TypeError(f"Connection options must be a dictionary, got {type(connection_options).__name__}")

        # Expected option keys (some may be None/missing for interactive prompts)
        expected_keys = {'host', 'port', 'user', 'password', 'production', 'docker_container'}
        provided_keys = set(connection_options.keys())

        # Check for unexpected keys
        unexpected_keys = provided_keys - expected_keys
        if unexpected_keys:
            raise ValueError(f"Unexpected connection options: {sorted(unexpected_keys)}. Expected: {sorted(expected_keys)}")

        # Validate port if provided
        if 'port' in connection_options and connection_options['port'] is not None:
            port = connection_options['port']
            if not isinstance(port, int) or port <= 0 or port > 65535:
                raise ValueError(f"Port must be an integer between 1 and 65535, got {port}")

        # Validate production flag if provided
        if 'production' in connection_options and connection_options['production'] is not None:
            production = connection_options['production']
            if not isinstance(production, bool):
                raise ValueError(f"Production flag must be boolean, got {type(production).__name__}")

    @classmethod
    def _collect_connection_params(cls, database_name, connection_options):
        """
        Collect missing connection parameters interactively.

        Takes partial connection parameters from CLI options. Missing
        user/password are prompted for interactively. Missing host/port
        are resolved like any standard PostgreSQL client tool - from the
        PGHOST/PGPORT environment variables, then localhost/5432 - never
        prompted for.

        Args:
            database_name (str): PostgreSQL database name for context
            connection_options (dict): Partial connection parameters from CLI
                - host (str|None): PostgreSQL host
                - port (int|None): PostgreSQL port
                - user (str|None): Database user
                - password (str|None): Database password
                - production (bool|None): Production environment flag

        Returns:
            dict: Complete connection parameters ready for DbConn initialization
                - host (str): PostgreSQL host (default: 'localhost')
                - port (int): PostgreSQL port (default: 5432)
                - user (str): Database user (default: $USER env var)
                - password (str): Database password (prompted if None)
                - production (bool): Production flag (default: False)

        Raises:
            KeyboardInterrupt: If user cancels interactive prompts
            EOFError: If input stream is closed during prompts

        Interactive Behavior:
            - Only prompts for missing/None user/password
            - Uses getpass for secure password input
            - Allows empty input to accept defaults
            - Confirms production flag if True
            - host/port are never prompted for (PGHOST/PGPORT env vars,
              then localhost/5432)

        Examples:
            # Complete parameters provided - no prompts
            complete = Database._collect_connection_params(
                "my_db",
                {'host': 'localhost', 'port': 5432, 'user': 'dev', 'password': 'secret', 'production': False}
            )
            # Returns: same dict (no interaction needed)

            # Missing user and password - prompts interactively
            complete = Database._collect_connection_params(
                "my_db",
                {'host': 'localhost', 'port': 5432, 'user': None, 'password': None, 'production': False}
            )
            # Prompts: "User (current_user): " and "Password: [hidden]"
            # Returns: {'host': 'localhost', 'port': 5432, 'user': 'prompted_user', 'password': 'prompted_pass', 'production': False}

            # Host/port omitted - resolved from PGHOST/PGPORT (or
            # localhost/5432), no prompt
            complete = Database._collect_connection_params(
                "my_db",
                {'host': None, 'port': None, 'user': 'dev', 'password': 'secret'}
            )
            # Prompts: nothing for host/port
            # Returns: complete dict with PGHOST/PGPORT-resolved host/port

            # Production flag confirmation
            complete = Database._collect_connection_params(
                "prod_db",
                {'host': 'prod.db.com', 'production': True}
            )
            # Prompts: "Production environment (True): " for confirmation
            # Returns: dict with confirmed production setting
        """

        # Create a copy to avoid modifying the original
        complete_params = connection_options.copy()

        # Interactive prompts for None values BEFORE applying defaults
        print(f"Connection parameters for database '{database_name}':")

        # Prompt for user if None
        if complete_params.get('user') is None:
            default_user = os.environ.get('USER', 'postgres')
            user_input = input(f"User ({default_user}): ").strip()
            complete_params['user'] = user_input if user_input else default_user

        # Prompt for password if None (always prompt - security requirement)
        if complete_params.get('password') is None:
            password_input = getpass.getpass("Password: ")
            if password_input == '':
                # Empty password - assume trust/ident authentication
                complete_params['password'] = None  # Explicitly None for trust mode

                # A local socket is the default that goes with peer/trust
                # auth, but a default only: an explicit --host, or PGHOST,
                # still wins. And the port is left alone so it is resolved
                # below like every other client tool resolves it - a socket
                # connection needs it too, since it selects which
                # .s.PGSQL.<port> to talk to. Forcing both to '' here made
                # `clone`/`init` ignore --port and PGPORT outright, and
                # wrote a configuration that named no cluster at all: the
                # cloned project then only worked in a shell that happened
                # to export PGPORT.
                if (complete_params.get('host') is None
                        and os.environ.get('PGHOST') is None):
                    complete_params['host'] = ''  # Local socket connection
            else:
                complete_params['password'] = password_input

        # Host/port are never prompted for interactively - like psql,
        # pg_dump, createdb and every other standard PostgreSQL client
        # tool, they fall back to the PGHOST/PGPORT environment variables
        # (and finally to localhost/5432) rather than asking the user.
        if complete_params.get('host') is None:
            complete_params['host'] = os.environ.get('PGHOST', 'localhost')

        if complete_params.get('port') is None:
            port_env = os.environ.get('PGPORT')
            if port_env:
                try:
                    complete_params['port'] = int(port_env)
                except ValueError:
                    raise ValueError(f"Invalid port number in PGPORT: {port_env}")
            else:
                complete_params['port'] = 5432

        if complete_params.get('user') is None:
            complete_params['user'] = os.environ.get('USER', 'postgres')

        if complete_params.get('production') is None:
            complete_params['production'] = False

        # Prompt for production confirmation if True (security measure)
        if complete_params.get('production') is True:
            prod_input = input(f"Production environment (True): ").strip().lower()
            if prod_input and prod_input not in ['true', 't', 'yes', 'y', '1']:
                complete_params['production'] = False

        return complete_params

    def _get_connection_params(self):
        """
        Get current connection parameters for this database instance.

        Returns the connection parameters dictionary using Model._dbinfo,
        which is already loaded by half_orm from the configuration file.

        Returns:
            dict: Connection parameters dictionary with standardized keys:
                - name (str): Database name
                - user (str): Database user
                - password (str): Database password (empty string if not set)
                - host (str): Database host (empty string for Unix socket)
                - port (int or None): Database port (None when the
                  configuration leaves it empty: libpq then reads PGPORT,
                  then defaults to 5432)
                - production (bool): Production environment flag
                - docker_container (str): Docker container name (if configured)
        """
        # Return cached parameters if already loaded
        if hasattr(self, '_Database__connection_params_cache') and self.__connection_params_cache is not None:
            return self.__connection_params_cache

        # Use connection info from Model._dbinfo (already loaded by half_orm)
        if self.__model is not None and hasattr(self.__model, '_dbinfo'):
            dbinfo = self.__model._dbinfo
            config = {
                'name': self.__repo.name,
                'user': dbinfo.get('user', os.environ.get('USER', '')),
                'password': dbinfo.get('password', ''),
                'host': dbinfo.get('host', ''),
                # An empty port is left to libpq, as half_orm's own
                # connection does: exporting 5432 here would send psql,
                # pg_dump... to another cluster than the one PGPORT names.
                'port': int(dbinfo['port']) if dbinfo.get('port') else None,
                'production': self.__model._production_mode,
                'docker_container': dbinfo.get('docker_container', ''),
            }
            self.__connection_params_cache = config
            return config

        # Fallback: defaults (should not happen in normal usage)
        config = {
            'name': self.__repo.name,
            'user': os.environ.get('USER', ''),
            'password': '',
            'host': '',
            'port': None,
            'production': False,
            'docker_container': '',
        }
        self.__connection_params_cache = config
        return config

    def has_createdb_privilege(self) -> bool:
        """Check if the current PostgreSQL user has the CREATEDB privilege."""
        result = self.execute_pg_command(
            'psql', '-d', 'postgres', '-t', '-c',
            "SELECT rolcreatedb FROM pg_roles WHERE rolname = current_user",
            database_name='postgres'
        )
        return result.stdout.strip().lower() == 't'

    def terminate_active_connections(self) -> int:
        """Terminate all connections to this database.

        Connects to the maintenance database (postgres) so that our own
        connection to the target database is also terminated.

        Returns:
            Number of connections terminated.
        """
        sql = (
            f"SELECT count(pg_terminate_backend(pid)) FROM pg_stat_activity "
            f"WHERE datname = '{self.__name}'"
        )
        result = self.execute_pg_command(
            'psql', '-d', 'postgres', '-t', '-c', sql,
            database_name='postgres'
        )
        try:
            return int(result.stdout.strip())
        except ValueError:
            return 0

    def create_snapshot(self, snapshot_name: str) -> None:
        """Create an instant database snapshot via CREATE DATABASE ... TEMPLATE.

        Requires no active connections to the source database — call
        terminate_active_connections() first, then reconnect afterwards.

        Args:
            snapshot_name: Name for the new snapshot database.
        """
        self.execute_pg_command(
            'createdb', '-T', self.__name, snapshot_name,
            database_name='postgres'
        )

    def drop_snapshot(self, snapshot_name: str) -> None:
        """Drop a snapshot database created by create_snapshot().

        Args:
            snapshot_name: Name of the snapshot database to drop.
        """
        self.execute_pg_command(
            'dropdb', '--if-exists', snapshot_name,
            database_name='postgres'
        )

    def restore_from_snapshot(self, snapshot_name: str) -> None:
        """Restore this database from a snapshot (drop + recreate from template).

        Requires CREATEDB privilege. Call terminate_active_connections() first,
        then reconnect() afterwards.

        Args:
            snapshot_name: Name of the snapshot database to restore from.
        """
        self.execute_pg_command('dropdb', self.__name, database_name='postgres')
        self.execute_pg_command('createdb', '-T', snapshot_name, self.__name, database_name='postgres')

    def list_snapshots(self) -> list:
        """Return snapshot names matching {db}_hop_snap_* pattern, sorted ascending."""
        result = self.execute_pg_command(
            'psql', '-d', 'postgres', '-t', '-c',
            f"SELECT datname FROM pg_database WHERE datname LIKE '{self.__name}_hop_snap_%' ORDER BY datname",
            database_name='postgres'
        )
        return [line.strip() for line in result.stdout.splitlines() if line.strip()]

    def get_postgres_version(self) -> tuple:
        """
        Get PostgreSQL server version.

        Returns:
            tuple: (major, minor) version numbers
                Examples: (13, 4), (16, 1), (17, 0)

        Raises:
            DatabaseError: If version cannot be determined

        Examples:
            version = db.get_postgres_version()
            if version >= (13, 0):
                # Use --force flag for dropdb
                pass
        """
        try:
            # Use existing database connection via half_orm Model API
            # Query returns: "PostgreSQL 16.1 (Ubuntu 16.1-1.pgdg22.04+1) on ..."
            result = self.__model.execute_query('SELECT version()')
            version_str = result[0]['version']

            # Extract version number: split on space, take 2nd element (e.g., "16.1")
            # Then split on dot to get [major, minor, patch]
            version_parts = [int(part) for part in version_str.split(' ')[1].split('.')]

            # Return (major, minor) tuple
            major = version_parts[0]
            minor = version_parts[1] if len(version_parts) > 1 else 0

            return (major, minor)

        except Exception as e:
            raise DatabaseError(
                f"Failed to get PostgreSQL version: {e}\n"
                f"Ensure database connection is available."
            )
