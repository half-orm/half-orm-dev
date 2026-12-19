"""
init: a new project, from a database and a Git origin.

Its directory and .hop/config, the Python package generated from the
database, the template files, the schema of the production version 0.0.0,
and the Git repository (ho-prod, and ho-state for .hop/).
"""

import keyword
import os
import re
import warnings

from pathlib import Path

from half_orm import utils
from half_orm_dev import modules
from half_orm_dev.config import Config, _git_origin_to_https, _set_pyproject_homepage
from half_orm_dev.database import Database
from half_orm_dev.hgit import HGit
from half_orm_dev.hop_state import HopState

from .utils import TEMPLATE_DIRS, hop_version


class ProjectInit:
    """Creates a project in the Repo it is given."""

    # Written once, at init, and the project's afterwards: never regenerated.
    AGENT_INSTRUCTIONS = ('AGENTS.md', 'CLAUDE.md')

    def __init__(self, repo):
        self._repo = repo

    def init_git_centric_project(self, package_name, git_origin, with_half_orm_meta=False):
        """
        Initialize new halfORM project with Git-centric architecture.

        Creates a complete project structure with Git repository, configuration,
        and generated Python package from database schema. This is the main entry
        point for creating new projects, replacing the legacy init(package_name, devel)
        workflow.

        Args:
            package_name: Name for the project directory and Python package
            git_origin: Git remote origin URL (HTTPS, SSH, or Git protocol)
            with_half_orm_meta (bool | str): If True, the generated package's
                Model is instantiated with with_half_orm_meta=True, exposing
                every half_orm_meta schema relation. If a comma-separated
                string of fully-qualified dotted relation names (e.g.
                "half_orm_meta.identity.user"), only those are exposed —
                an explicit opt-in allowlist, forwarded as-is to Model.

        Raises:
            ValueError: If package_name or git_origin are invalid
            FileExistsError: If project directory already exists
            OperationalError: If database connection fails

        Process:
            1. Validate package name and git origin URL
            2. Verify database is configured
            3. Connect to database and detect mode (metadata → devel=True)
            4. Create project directory structure
            5. Generate configuration files (.hop/config with git_origin)
            6. Create Git-centric directories (Patches/, releases/)
            7. Initialize Database instance (self._repo.database)
            8. Generate Python package structure
            9. Initialize Git repository with ho-prod branch
            10. Generate template files (README, .gitignore, pyproject.toml,
                AGENTS.md and CLAUDE.md for coding assistants)
            11. Save model/schema-0.0.0.sql

        Git-centric Architecture:
            - Main branch: ho-prod (replaces hop_main)
            - Patch branches: ho-patch/<patch-name>
            - Directory structure: Patches/<patch-name>/ for schema files
            - Release management: releases/X.Y.Z-stage.txt workflow

        Mode Detection:
            - Full development mode: Database has half_orm_meta schemas
            - Sync-only mode: Database lacks metadata (read-only package sync)

        Examples:
            # After database configuration with valid git origin
            repo = Repo()
            repo.init_git_centric_project(
                "my_blog",
                "https://github.com/user/my_blog.git"
            )
            # → Creates my_blog/ with full development mode if metadata present

            # With SSH URL
            repo.init_git_centric_project(
                "my_app",
                "git@github.com:user/my_app.git"
            )

            # Self-hosted Git server
            repo.init_git_centric_project(
                "company_project",
                "https://git.company.com/team/project.git"
            )

        Migration Notes:
            - Replaces Repo.init(package_name, devel) from legacy workflow
            - Database creation moved to separate init-database command
            - Mode detection replaces explicit --devel flag
            - Git branch naming updated (hop_main → ho-prod)
            - git_origin is now mandatory (was optional/auto-discovered)
        """
        # Step 1: Validate and normalize package name (e.g. hyphens → underscores)
        package_name = self._validate_package_name(package_name)

        # Step 1b: Validate git origin URL (EARLY validation)
        self._validate_git_origin_url(git_origin)

        # Step 2: Connect to database and detect mode
        devel_mode = self._detect_development_mode(package_name)

        # Step 4: Setup project directory
        self._create_project_directory(package_name)

        # Step 5: Initialize configuration (now includes git_origin)
        self._initialize_configuration(package_name, devel_mode, git_origin.strip(), with_half_orm_meta)

        # Step 6: Create Git-centric directories
        self._create_git_centric_structure()

        # Step 7: Initialize Database instance (CRITICAL - must be before generate)
        self._repo.database = Database(self._repo)

        # Step 8: Generate Python package
        self._generate_python_package()

        # Step 9: Generate template files
        self._generate_template_files()

        # Step 10: Save initial schema dump
        self._dump_initial_schema()

        # Step 11: Initialize Git repository with ho-prod branch
        self._initialize_git_repository()

        # step 12: Protect ho-prod from direct commits
        self._repo.install_git_hooks()

    def _validate_package_name(self, package_name):
        """
        Validate package name follows Python package naming conventions.

        Args:
            package_name (str): Package name to validate

        Raises:
            ValueError: If package name is invalid

        Rules:
            - Not None or empty
            - Valid Python identifier (letters, numbers, underscore)
            - Cannot start with digit
            - Recommended: lowercase with underscores

        Examples:
            _validate_package_name("my_blog")      # Valid
            _validate_package_name("my-blog")      # Valid (converted to my_blog)
            _validate_package_name("9invalid")     # Raises ValueError
            _validate_package_name("my blog")      # Raises ValueError
        """
        # Check for None
        if package_name is None:
            raise ValueError("Package name cannot be None")

        # Check type
        if not isinstance(package_name, str):
            raise ValueError(f"Package name must be a string, got {type(package_name).__name__}")

        # Check for empty string
        if not package_name or not package_name.strip():
            raise ValueError("Package name cannot be empty")

        # Clean the name
        package_name = package_name.strip()

        # Convert hyphens to underscores (common convention)
        normalized_name = package_name.replace('-', '_')

        # Check if starts with digit
        if normalized_name[0].isdigit():
            raise ValueError(f"Package name '{package_name}' cannot start with a digit")

        # Check for valid Python identifier characters
        # Allow only letters, numbers, and underscores
        if not normalized_name.replace('_', '').isalnum():
            raise ValueError(
                f"Package name '{package_name}' contains invalid characters. "
                "Use only letters, numbers, underscore, and hyphen."
            )

        # Check for Python reserved keywords
        if keyword.iskeyword(normalized_name):
            raise ValueError(
                f"Package name '{package_name}' is a Python reserved keyword"
            )

        # Store normalized name for later use
        return normalized_name

    def _detect_development_mode(self, package_name):
        """
        Detect development mode based on metadata presence in database.

        Automatically determines if full development mode (with patch management)
        or sync-only mode based on half_orm_meta schemas presence.

        Args:
            package_name (str): Database name to check

        Returns:
            bool: True if metadata present (full mode), False if sync-only

        Detection Logic:
            - Query database for half_orm_meta.hop_release table
            - Present → devel=True (full development mode)
            - Absent → devel=False (sync-only mode)

        Examples:
            # Database with metadata
            mode = _detect_development_mode("my_blog")
            assert mode is True  # Full development mode

            # Database without metadata
            mode = _detect_development_mode("legacy_db")
            assert mode is False  # Sync-only mode
        """
        from half_orm.model import Model # Needed here for tests ?

        # Check if we already have a Model instance (from _verify_database_configured)
        if hasattr(self._repo, 'database') and self._repo.database and hasattr(self._repo.database, 'model'):
            model = self._repo.database.model
        else:
            # Create new Model instance
            model = Model(package_name)

        # Check for metadata table presence
        return model.has_relation('half_orm_meta.hop_release')

    def _create_project_directory(self, package_name):
        """
        Create project root directory with validation.

        Args:
            package_name (str): Name for project directory

        Raises:
            FileExistsError: If directory already exists
            OSError: If directory creation fails

        Process:
            1. Build absolute path from current directory
            2. Check directory doesn't already exist
            3. Create directory
            4. Store path in self._repo.base_dir

        Examples:
            # Success case
            _create_project_directory("my_blog")
            # Creates: /current/path/my_blog/

            # Error case
            _create_project_directory("existing_dir")
            # Raises: FileExistsError
        """
        # Build absolute path
        cur_dir = os.path.abspath(os.path.curdir)
        project_path = os.path.join(cur_dir, package_name)

        # Check if directory already exists
        if os.path.exists(project_path):
            raise FileExistsError(
                f"Directory '{package_name}' already exists at {project_path}.\n"
                "Choose a different project name or remove the existing directory."
            )

        # Create directory
        try:
            os.makedirs(project_path)
        except PermissionError as e:
            raise PermissionError(
                f"Permission denied: Cannot create directory '{project_path}'.\n"
                f"Check your write permissions for the current directory."
            ) from e
        except OSError as e:
            raise OSError(
                f"Failed to create directory '{project_path}': {e}"
            ) from e

        # Store base directory path
        self._repo._Repo__base_dir = project_path

        return project_path

    def _initialize_configuration(self, package_name, devel_mode, git_origin, with_half_orm_meta=False):
        """
        Initialize .hop/config file with project settings.

        Creates .hop directory and config file with project metadata including
        package name, hop version, development mode, and git origin URL.

        Args:
            package_name: Name of the Python package
            devel_mode: Boolean indicating full development vs sync-only mode
            git_origin: Git remote origin URL

        Creates:
            .hop/config file with INI format containing:
            - package_name: Project/package name
            - hop_version: Current half_orm_dev version
            - devel: Development mode flag
            - git_origin: Git remote URL

        Examples:
            _initialize_configuration("my_blog", True, "https://github.com/user/my_blog.git")
            # Creates .hop/config:
            # [halfORM]
            # package_name = my_blog
            # hop_version = 0.17.0
            # devel = True
            # git_origin = https://github.com/user/my_blog.git
        """
        # Create .hop directory
        hop_dir = os.path.join(self._repo.base_dir, '.hop')
        os.makedirs(hop_dir, exist_ok=True)

        # Initialize Config object (stores git_origin)
        self._repo._Repo__config = Config(
            self._repo.base_dir, name=package_name, devel=devel_mode,
            with_half_orm_meta=with_half_orm_meta
        )

        # Set git_origin in config
        self._repo.config.git_origin = git_origin

        # Write config file (Config.write() handles the actual file writing)
        self._repo.config.write()

    def _create_git_centric_structure(self):
        """
        Create Git-centric directory structure for patch management.

        Creates directories required for Git-centric workflow:
        - Patches/ for patch development
        - .hop/releases/ for release management
        - .hop/model/ for schema snapshots
        - .hop/backups/ for database backups (or custom location)

        Only created in development mode (devel=True).

        Directory Structure:
            Patches/
            ├── README.md          # Patch development guide
            .hop/
            ├── releases/
            │   └── README.md      # Release workflow guide
            ├── model/
            └── backups/

        Examples:
            # Development mode
            _create_git_centric_structure()
            # Creates: Patches/, .hop/releases/, .hop/model/, .hop/backups/

            # Sync-only mode
            _create_git_centric_structure()
            # Skips creation (not needed for sync-only)
        """
        # Only create structure in development mode
        if not self._repo.config.devel:
            return

        # Create directories
        patches_dir = os.path.join(self._repo.base_dir, 'Patches')
        releases_dir = self._repo.releases_dir
        model_dir = self._repo.model_dir
        backups_dir = self._repo.backups_dir
        bootstrap_dir = os.path.join(self._repo.base_dir, 'bootstrap')

        os.makedirs(patches_dir, exist_ok=True)
        os.makedirs(releases_dir, exist_ok=True)
        os.makedirs(model_dir, exist_ok=True)
        os.makedirs(backups_dir, exist_ok=True)
        os.makedirs(bootstrap_dir, exist_ok=True)

        # Create README files for guidance
        patches_readme = os.path.join(patches_dir, 'README.md')
        with open(patches_readme, 'w', encoding='utf-8') as f:
            f.write("""# Patches Directory

Each patch is a directory `Patches/<patch-id>/`, created by
`half_orm dev patch create <patch-id>` on its branch `ho-patch/<patch-id>`.
Once merged, it moves to `Patches/staged/<patch-id>/`; a detached patch is
in `Patches/detached/<patch-id>/`.

## Files

Executed in the lexicographic order of their names (use `01_`, `02_`...):

- `*.sql`: run on the database connection
- `*.psql`: run with psql (meta-commands allowed)
- `*.py`: run with the project's Python

## Workflow

1. `half_orm dev patch create <patch-id>`
2. Add the files to `Patches/<patch-id>/`
3. `half_orm dev patch apply`, write the code and the tests, commit
4. `half_orm dev patch merge`

Documentation: https://half-orm.github.io/half-orm-dev/
""")

        releases_readme = os.path.join(releases_dir, 'README.md')
        with open(releases_readme, 'w', encoding='utf-8') as f:
            f.write("""# Releases Directory

The content of every release of the project.

```
.hop/releases/
├── 1.3.5.txt            # production 1.3.5: its patches, in order
├── 1.3.5.post1.txt      # hotfix 1 of 1.3.5
├── 1.3.6-rc1.txt        # release candidate 1 of 1.3.6
└── 1.3.6-patches.toml   # 1.3.6 in preparation: its patches and their state
```

Managed by half-orm-dev: do not edit these files.

- `half_orm dev release create patch|minor|major`: new X.Y.Z-patches.toml
- `half_orm dev patch merge`: a candidate patch becomes staged
- `half_orm dev release promote rc`: X.Y.Z-rcN.txt, tag vX.Y.Z-rcN
- `half_orm dev release promote prod`: X.Y.Z.txt, tag vX.Y.Z
- `half_orm dev upgrade`: applies the releases on a production server

Documentation: https://half-orm.github.io/half-orm-dev/
""")

        bootstrap_readme = os.path.join(bootstrap_dir, 'README.md')
        with open(bootstrap_readme, 'w', encoding='utf-8') as f:
            f.write("""# Bootstrap Scripts

This directory contains data initialization scripts executed on empty databases.

## File Naming

Files are named with alphabetic prefixes for execution order:
- `01-init-roles.sql`
- `02-seed-config.py`
- `03-reference-data.sql`

Files are executed **alphabetically** (not numerically parsed).

## Execution Context

Bootstrap scripts run **once**: when a brand-new instance is created via
`clone`. They do NOT run on `patch apply`, `patch merge`, or
`release promote` - there is no database reset between those, so a
script that isn't independently idempotent would corrupt the database if
it ran more than once.

Reserve `bootstrap/` for data that is genuinely specific to *this*
instance (e.g. an initial admin account, a per-site secret) - never for
reference/system data that every instance should have.

Reference/system data that every instance should ship with (e.g. a new
system role) does NOT belong in `bootstrap/`: write it as ordinary
idempotent DML in a **patch** instead. It reaches existing instances
through the normal `half_orm dev upgrade` path, and gets captured automatically
in `model/data-X.Y.Z.sql` (the schema+data snapshot restored by every
`patch apply`) once shipped - `bootstrap/` scripts never are.

## Python Files

Python files can define a `run(model)` function to share the database connection:

```python
def run(model):
    # model is the halfORM Model instance with active connection
    MyModel = model.get_relation_class('schema.table')
    MyModel(field='value').ho_insert()
```

Without `run(model)`, the file executes as a subprocess (must handle own connection).

## SQL Files

SQL files can use any SQL commands:

```sql
-- Initialize roles
INSERT INTO public.roles (name) VALUES ('admin'), ('user');
```

## Notes

- No tracking mechanism (files execute on every restore)
- Not idempotent (assumes empty database)
- Maintained manually by developers
""")

    def _generate_python_package(self):
        """
        Generate Python package structure from database schema.

        Uses modules.generate() to create Python classes for database tables.
        Creates hierarchical package structure matching database schemas.

        Process:
            1. Call modules.generate(self._repo)
            2. Generates: <package>/<package>/<schema>/<table>.py
            3. Creates __init__.py files for each level
            4. Generates base_test.py and sql_adapter.py

        Generated Structure:
            my_blog/
            └── my_blog/
                ├── __init__.py
                ├── base_test.py
                ├── sql_adapter.py
                └── public/
                    ├── __init__.py
                    ├── user.py
                    └── post.py

        Examples:
            _generate_python_package()
            # Generates complete package structure from database
        """
        # Delegate to existing modules.generate()
        modules.generate(self._repo)

    def _initialize_git_repository(self):
        """
        Initialize Git repository with ho-prod main branch.

        Replaces hop_main branch naming with ho-prod for Git-centric workflow.

        Process:
            1. Initialize Git repository via HGit
            2. Create initial commit
            3. Set main branch to ho-prod
            4. Configure remote origin (if available)

        Branch Naming:
            - Main branch: ho-prod (replaces hop_main)
            - Patch branches: ho-patch/<patch-name>

        Examples:
            _initialize_git_repository()
            # Creates: .git/ with ho-prod branch
        """
        # Delegate to existing hgit.HGit.init
        self._repo.hgit = HGit().init(self._repo.base_dir, self._repo.config.git_origin)
        # The state of the project (#92): ho-state, from the files written
        # in .hop/, checked out at .hop/.
        try:
            HopState(self._repo.base_dir).create_from_directory('[HOP] Initial state (release: 0.0.0)')
        except Exception as error:
            utils.error(f'Could not create the branch ho-state: {error}\n', exit_code=1)

    def _generate_template_files(self):
        """
        Generate template files for project configuration.

        Creates standard project files:
        - README.md: Project documentation
        - .gitignore: Git exclusions
        - pyproject.toml: Python packaging (PEP 517/518)
        - AGENTS.md, CLAUDE.md: instructions for coding assistants
          (see _write_agent_instructions)

        Templates read from TEMPLATE_DIRS and formatted with project variables.

        Examples:
            _generate_template_files()
            # Creates: README.md, .gitignore, pyproject.toml
        """
        # Read templates
        readme_template = utils.read(os.path.join(TEMPLATE_DIRS, 'README'))
        pyproject_template = utils.read(os.path.join(TEMPLATE_DIRS, 'pyproject.toml'))
        git_ignore = utils.read(os.path.join(TEMPLATE_DIRS, '.gitignore'))

        # Format templates with project variables
        package_name = self._repo.config.package_name

        homepage = _git_origin_to_https(self._repo.git_origin)
        pyproject = _set_pyproject_homepage(pyproject_template.format(
            dbname=package_name,
            package_name=package_name,
            half_orm_dev_version=hop_version(),
            homepage=homepage
        ), homepage)

        readme = readme_template.format(
            hop_version=hop_version(),
            dbname=package_name,
            package_name=package_name
        )

        # Write files
        utils.write(os.path.join(self._repo.base_dir, 'pyproject.toml'), pyproject)
        utils.write(os.path.join(self._repo.base_dir, 'README.md'), readme)
        utils.write(os.path.join(self._repo.base_dir, '.gitignore'), git_ignore)
        self._write_agent_instructions()

    def _write_agent_instructions(self):
        """
        Write the instructions for coding assistants of a new project.

        AGENTS.md (the common convention) says how the project is developed:
        schema changes as SQL patches, code between the PLACE YOUR CODE
        marks, generated tests left alone, and the halfORM good practices.
        CLAUDE.md, read by Claude Code, imports it. A file that already
        exists is left untouched: both belong to the project.

        Returns:
            list of str: the names of the files written.
        """
        package_name = self._repo.config.package_name
        written = []
        for name in self.AGENT_INSTRUCTIONS:
            path = os.path.join(self._repo.base_dir, name)
            if os.path.exists(path):
                continue
            template = utils.read(os.path.join(TEMPLATE_DIRS, name))
            utils.write(path, template.format(
                package_name=package_name,
                dbname=package_name,
                hop_version=hop_version(),
            ))
            written.append(name)
        return written

    def _dump_initial_schema(self):
        # Schema dump is only meaningful in development mode (model_dir exists).
        # In sync-only mode the .hop/model/ directory is never created.
        if not self._repo.devel:
            return
        self._repo.database._generate_schema_sql("0.0.0", Path(self._repo.model_dir))

    def _validate_git_origin_url(self, git_origin_url):
        """
        Validate Git origin URL format.

        Validates that the provided URL follows valid Git remote URL formats.
        Supports HTTPS, SSH (git@), and git:// protocols for common Git hosting
        services (GitHub, GitLab, Bitbucket) and self-hosted Git servers.

        Args:
            git_origin_url: Git remote origin URL to validate

        Raises:
            ValueError: If URL is None, empty, or has invalid format
            UserWarning: If URL contains embedded credentials (discouraged)

        Valid URL formats:
            - HTTPS: https://git.example.com/user/repo.git
            - SSH: git@git.example.com:user/repo.git
            - SSH with port: ssh://git@host:port/path/repo.git
            - Git protocol: git://git.example.com/user/repo.git

        Examples:
            # Valid URLs
            _validate_git_origin_url("https://git.example.com/user/repo.git")
            _validate_git_origin_url("git@git.example.com:user/repo.git")
            _validate_git_origin_url("https://git.company.com/team/project.git")

            # Invalid URLs raise ValueError
            _validate_git_origin_url("not-a-url")  # → ValueError
            _validate_git_origin_url("http://git.example.com/user/repo.git")  # → ValueError (HTTP not allowed)
            _validate_git_origin_url("")  # → ValueError

        Notes:
            - URLs with embedded credentials trigger a warning but are accepted
            - Leading/trailing whitespace is automatically stripped
            - .git extension is optional
        """
        # Type validation
        if git_origin_url is None:
            raise ValueError("Git origin URL cannot be None")

        if not isinstance(git_origin_url, str):
            raise ValueError(
                f"Git origin URL must be a string, got {type(git_origin_url).__name__}"
            )

        # Strip whitespace
        git_origin_url = git_origin_url.strip()

        # Empty check
        if not git_origin_url:
            raise ValueError("Git origin URL cannot be empty")

        # Warn about embedded credentials (security issue)
        if re.search(r'://[^@/]+:[^@/]+@', git_origin_url):
            warnings.warn(
                "Git origin URL contains embedded credentials. "
                "Consider using SSH keys or credential helpers instead.",
                UserWarning
            )

        # Define valid URL patterns
        patterns = [
            # HTTPS: https://github.com/user/repo.git or https://user:pass@github.com/user/repo.git
            r'^https://(?:[^@/]+@)?[a-zA-Z0-9._-]+(?:\.[a-zA-Z]{2,})+(?::[0-9]+)?/.+$',

            # SSH (git@): git@git.example.com:user/repo.git or git@git.example.com:user/repo
            r'^git@[a-zA-Z0-9._-]+(?:\.[a-zA-Z]{2,})+:.+$',

            # SSH with explicit protocol and port: ssh://git@host:port/path/repo.git
            r'^ssh://git@[a-zA-Z0-9._-]+(?:\.[a-zA-Z]{2,})+(?::[0-9]+)?/.+$',

            # Git protocol: git://git.example.com/user/repo.git
            r'^git://[a-zA-Z0-9._-]+(?:\.[a-zA-Z]{2,})+(?::[0-9]+)?/.+$',

            # File protocol: file:///path/to/repo
            r'^file:///[a-zA-Z0-9._/-]+|^/[a-zA-Z0-9._/-]+'
        ]

        # Check if URL matches any valid pattern
        is_valid = any(re.match(pattern, git_origin_url) for pattern in patterns)

        if not is_valid:
            raise ValueError(
                f"Invalid Git origin URL format: '{git_origin_url}'\n"
                "Valid formats:\n"
                "  - HTTPS: https://git.example.com/user/repo.git\n"
                "  - SSH: git@git.example.com:user/repo.git\n"
                "  - Git protocol: git://git.example.com/user/repo.git"
            )

        # Additional validation: ensure URL has a repository path
        # Extract path component based on URL type
        if git_origin_url.startswith('git@'):
            # SSH format: git@host:path
            parts = git_origin_url.split(':', 1)
            if len(parts) < 2 or not parts[1].strip():
                raise ValueError(
                    "Git origin URL must include repository path. "
                    f"Got: '{git_origin_url}'"
                )
        elif git_origin_url.startswith(('https://', 'git://', 'ssh://')):
            # Protocol-based format: check for path after host
            # Split on first / after protocol://host
            protocol_end = git_origin_url.index('://') + 3
            remaining = git_origin_url[protocol_end:]

            # Find first / (path separator)
            if '/' not in remaining:
                raise ValueError(
                    "Git origin URL must include repository path. "
                    f"Got: '{git_origin_url}'"
                )

            path = remaining.split('/', 1)[1]
            if not path.strip():
                raise ValueError(
                    "Git origin URL must include repository path. "
                    f"Got: '{git_origin_url}'"
                )

        # Validation passed
        return True
