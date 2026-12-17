"""
End-to-end tests for production workflow.

Tests the complete production lifecycle:
- Update command (fetch and list available releases)
- Upgrade command (apply releases to production database)
- Bootstrap execution during clone (one-time initialization)
- Production mode command availability
"""

import os
import pytest
import subprocess
from pathlib import Path

from tests.e2e.conftest import (
    run_cmd, pg_port, make_project_venv, make_local_package, add_dependency)

pytestmark = pytest.mark.e2e


@pytest.fixture(scope="function")
def production_environment(initialized_project, e2e_databases):
    """
    Create a production environment with releases ready to upgrade.

    Sets up:
    - Development project with releases
    - A separate production database cloned from the project
    - Production configuration (production=True)

    Yields:
        dict with:
        - dev_env: The development environment dict
        - prod_db_name: Production database name
        - prod_project_dir: Path to production project
        - run_prod: Helper function to run commands in production project
    """
    env = initialized_project
    run = env['run']
    project_dir = env['project_dir']
    work_dir = env['work_dir']
    base_dir = work_dir.parent

    # === CREATE RELEASES IN DEVELOPMENT ===

    # Checkout ho-prod and create first release
    run(['git', 'checkout', 'ho-prod'])
    run(['half_orm', 'dev', 'release', 'create', 'minor'])  # 0.1.0

    # Create a patch with a schema change
    run(['half_orm', 'dev', 'patch', 'create', '1-add-users-table'])

    # Add SQL schema file to patch
    patch_dir = project_dir / 'Patches' / '1-add-users-table'
    schema_file = patch_dir / '01_users.sql'
    schema_file.write_text("""
        CREATE TABLE public.users (
            id SERIAL PRIMARY KEY,
            name TEXT NOT NULL,
            email TEXT UNIQUE
        );
    """)

    # Add bootstrap file manually to bootstrap/ directory (new mechanism)
    bootstrap_dir = project_dir / 'bootstrap'
    bootstrap_file = bootstrap_dir / '01-seed-users.sql'
    bootstrap_file.write_text("""
        INSERT INTO public.users (name, email)
        VALUES ('admin', 'admin@example.com');
    """)

    # Apply and merge the patch
    run(['half_orm', 'dev', 'patch', 'apply'])
    run(['git', 'add', '.'])
    run(['git', 'commit', '-m', 'Add users table patch and bootstrap data', '--no-verify'])
    run(['half_orm', 'dev', 'patch', 'merge', '--force'])

    # Promote to production
    run(['git', 'checkout', 'ho-prod'])
    run(['half_orm', 'dev', 'release', 'promote', 'prod'])

    # Push tags and branches to origin
    run(['git', 'push', 'origin', '--all'])
    run(['git', 'push', 'origin', '--tags'])

    # Create second release with another patch
    run(['half_orm', 'dev', 'release', 'create', 'patch'])  # 0.1.1

    run(['half_orm', 'dev', 'patch', 'create', '2-add-posts-table'])

    patch_dir2 = project_dir / 'Patches' / '2-add-posts-table'
    schema_file2 = patch_dir2 / '01_posts.sql'
    schema_file2.write_text("""
        CREATE TABLE public.posts (
            id SERIAL PRIMARY KEY,
            user_id INTEGER REFERENCES public.users(id),
            title TEXT NOT NULL,
            content TEXT
        );
    """)

    run(['half_orm', 'dev', 'patch', 'apply'])
    run(['git', 'add', '.'])
    run(['git', 'commit', '-m', 'Add posts table patch', '--no-verify'])
    run(['half_orm', 'dev', 'patch', 'merge', '--force'])

    run(['git', 'checkout', 'ho-prod'])
    run(['half_orm', 'dev', 'release', 'promote', 'prod'])

    # Push again
    run(['git', 'push', 'origin', '--all'])
    run(['git', 'push', 'origin', '--tags'])

    # === CREATE PRODUCTION ENVIRONMENT ===

    prod_db_name = f"{env['db_name']}_prod"
    e2e_databases.append(prod_db_name)
    prod_project_dir = work_dir / 'production'

    # Create production config directory
    prod_config_dir = base_dir / '.half_orm_prod'
    prod_config_dir.mkdir(exist_ok=True)

    # Create config file for production database
    prod_config_file = prod_config_dir / prod_db_name
    prod_config_file.write_text(f"""[database]
name = {prod_db_name}
user = {env['db_user']}
host = localhost
port = {pg_port()}
password = {env['db_password']}
production = True
""")

    # Clone the project for production use
    prod_env = {**os.environ, **env['env'], 'HALFORM_CONF_DIR': str(prod_config_dir)}

    # Clone from origin (simulates production deployment)
    clone_result = run_cmd(
        ['half_orm', 'dev', 'clone', str(env['git_origin']),
         '--database-name', prod_db_name,
         '--user', env['db_user'],
         '--password', env['db_password'],
         '--dest-dir', 'production',
         '--production'],
        cwd=str(work_dir),
        env=prod_env,
        input_text='y\n',
        check=False
    )

    if clone_result.returncode != 0:
        pytest.fail(f"Production clone failed: {clone_result.stderr}")

    prod_project_dir = work_dir / 'production'

    def run_in_prod(cmd, input_text=None, check=True):
        """Run command in production project directory."""
        return run_cmd(cmd, cwd=str(prod_project_dir), env=prod_env, input_text=input_text, check=check)

    # Configure git user
    run_in_prod(['git', 'config', 'user.email', 'prod@example.com'])
    run_in_prod(['git', 'config', 'user.name', 'Prod User'])

    yield {
        'dev_env': env,
        'prod_db_name': prod_db_name,
        'prod_project_dir': prod_project_dir,
        'prod_config_dir': prod_config_dir,
        'run_prod': run_in_prod,
        'run_dev': run,
        'env': prod_env
    }

    # Cleanup production database
    run_cmd(
        ['dropdb', '-U', env['db_user'], '-h', 'localhost',
         '--if-exists', '--force', prod_db_name],
        env=prod_env,
        check=False
    )


@pytest.mark.integration
class TestProductionModeCommands:
    """Test that production mode has correct commands available."""

    def test_production_mode_excludes_check(self, production_environment):
        """Test that 'check' command is not available in production mode."""
        run_prod = production_environment['run_prod']

        result = run_prod(['half_orm', 'dev', 'check'], check=False)

        # Should fail because check is not available in production
        assert result.returncode != 0
        assert 'No such command' in result.stderr or 'not available' in result.stderr.lower()

    def test_production_mode_has_upgrade(self, production_environment):
        """Test that 'upgrade' command is available in production mode."""
        run_prod = production_environment['run_prod']

        # Use --dry-run to avoid actual changes
        result = run_prod(['half_orm', 'dev', 'upgrade', '--dry-run'], check=False)

        # Should succeed
        assert result.returncode == 0


@pytest.mark.integration
class TestUpgradeCommand:
    """Test the upgrade command in production."""

    def test_upgrade_dry_run(self, production_environment):
        """Test upgrade --dry-run shows what would be applied."""
        run_prod = production_environment['run_prod']
        prod_db_name = production_environment['prod_db_name']

        # First, let's check current state
        result = run_prod(['half_orm', 'dev', 'upgrade', '--dry-run'])

        assert result.returncode == 0
        assert 'DRY RUN' in result.stdout or 'already at latest' in result.stdout.lower()

    def test_upgrade_with_skip_backup(self, production_environment):
        """Test upgrade with --skip-backup option."""
        run_prod = production_environment['run_prod']

        result = run_prod(['half_orm', 'dev', 'upgrade', '--skip-backup'], check=False)

        # Should succeed (might be at latest already)
        assert result.returncode == 0

    def test_upgrade_creates_backup_by_default(self, production_environment):
        """Test that upgrade creates backup unless --skip-backup is used."""
        run_prod = production_environment['run_prod']
        prod_project_dir = production_environment['prod_project_dir']

        result = run_prod(['half_orm', 'dev', 'upgrade'])
        assert result.returncode == 0
        # Check backup was created
        assert 'Backup created' in result.stdout or 'already at latest' in result.stdout.lower()


@pytest.mark.integration
class TestBootstrapInProduction:
    """Test bootstrap execution in production context."""

    def test_bootstrap_runs_after_clone(self, production_environment):
        """Test that bootstrap files run after production clone."""
        prod_db_name = production_environment['prod_db_name']
        prod_env = production_environment['env']

        # Check if bootstrap was executed during clone
        from half_orm.model import Model
        model = Model(prod_db_name)
        try:
            # Check if users table exists (from schema)
            result = list(model.execute_query(
                "SELECT EXISTS (SELECT 1 FROM information_schema.tables "
                "WHERE table_schema = 'public' AND table_name = 'users')"
            ))
            table_exists = result[0]['exists']
            assert table_exists, "Users table should exist after clone"

            # Check if bootstrap data was inserted
            users = list(model.execute_query(
                "SELECT name, email FROM public.users WHERE email = 'admin@example.com'"
            ))
            assert len(users) == 1, "Bootstrap should have inserted admin user"
            assert users[0]['name'] == 'admin'
        finally:
            model.disconnect()


@pytest.mark.integration
class TestProductionUpgradeWithNewRelease:
    """Test production upgrade when new releases are available."""

    def test_upgrade_applies_new_release(self, production_environment):
        """Test that upgrade applies a new release created after clone."""
        dev_env = production_environment['dev_env']
        run_dev = production_environment['run_dev']
        run_prod = production_environment['run_prod']
        prod_db_name = production_environment['prod_db_name']

        # First check current production version
        from half_orm.model import Model
        model = Model(prod_db_name)
        try:
            before_tables = list(model.execute_query(
                "SELECT table_name FROM information_schema.tables "
                "WHERE table_schema = 'public' ORDER BY table_name"
            ))
            before_table_names = [t['table_name'] for t in before_tables]
        finally:
            model.disconnect()

        # Create a new release in development
        dev_project = dev_env['project_dir']
        run_dev(['git', 'checkout', 'ho-prod'])
        run_dev(['half_orm', 'dev', 'release', 'create', 'patch'])  # 0.1.2

        run_dev(['half_orm', 'dev', 'patch', 'create', '3-add-comments'])

        patch_dir = dev_project / 'Patches' / '3-add-comments'
        schema_file = patch_dir / '01_comments.sql'
        schema_file.write_text("""
            CREATE TABLE public.comments (
                id SERIAL PRIMARY KEY,
                post_id INTEGER REFERENCES public.posts(id),
                content TEXT NOT NULL,
                created_at TIMESTAMP DEFAULT NOW()
            );
        """)

        run_dev(['half_orm', 'dev', 'patch', 'apply'])
        run_dev(['git', 'add', '.'])
        run_dev(['git', 'commit', '-m', 'Add comments table', '--no-verify'])
        run_dev(['half_orm', 'dev', 'patch', 'merge', '--force'])

        run_dev(['git', 'checkout', 'ho-prod'])
        run_dev(['half_orm', 'dev', 'release', 'promote', 'prod'])

        # Push to origin
        run_dev(['git', 'push', 'origin', '--all'])
        run_dev(['git', 'push', 'origin', '--tags'])


        upgrade_result = run_prod(['half_orm', 'dev', 'upgrade', '--skip-backup', '--yes'])
        assert upgrade_result.returncode == 0
        assert 'Upgrade complete' in upgrade_result.stdout or '0.1.2' in upgrade_result.stdout

        # Verify new table was created
        model = Model(prod_db_name)
        try:
            after_tables = list(model.execute_query(
                "SELECT table_name FROM information_schema.tables "
                "WHERE table_schema = 'public' ORDER BY table_name"
            ))
            after_table_names = [t['table_name'] for t in after_tables]
            assert 'comments' in after_table_names, "Comments table should exist after upgrade"
        finally:
            model.disconnect()


@pytest.mark.integration
class TestProductionReadOnlyGuards:
    """Test that production servers are read-only (no git commit or push)."""

    def test_production_marker_created_on_clone(self, production_environment):
        """hop clone --production creates .hop/production marker."""
        prod_project_dir = production_environment['prod_project_dir']
        assert (prod_project_dir / '.hop' / 'production').exists()

    def test_production_marker_in_gitignore(self, production_environment):
        """The production marker is never committed: .hop/ is ignored by the
        code branches, and production is a local file of ho-state (#92)."""
        prod_project_dir = production_environment['prod_project_dir']
        gitignore = (prod_project_dir / '.gitignore').read_text()
        assert '/.hop/' in gitignore.splitlines()
        state_ignore = (prod_project_dir / '.hop' / '.gitignore').read_text()
        assert '/production' in state_ignore.splitlines()

    def test_git_commit_blocked_on_production(self, production_environment):
        """pre-commit hook blocks git commit on production server."""
        run_prod = production_environment['run_prod']
        prod_project_dir = production_environment['prod_project_dir']

        # Create a dummy file to stage
        dummy = prod_project_dir / 'dummy_test_file.txt'
        dummy.write_text('test')
        run_prod(['git', 'add', 'dummy_test_file.txt'])

        result = run_prod(['git', 'commit', '-m', 'should be blocked'], check=False)

        assert result.returncode != 0
        assert 'production' in result.stderr.lower() or 'read-only' in result.stderr.lower()

        # Cleanup
        run_prod(['git', 'reset', 'HEAD', 'dummy_test_file.txt'], check=False)
        dummy.unlink(missing_ok=True)

    def test_git_tag_blocked_on_production(self, production_environment):
        """reference-transaction hook blocks git tag on production server."""
        run_prod = production_environment['run_prod']

        result = run_prod(['git', 'tag', 'ho-patch/test-tag'], check=False)

        assert result.returncode != 0
        assert 'production' in result.stderr.lower() or 'read-only' in result.stderr.lower()


@pytest.mark.integration
class TestProductionUpgradeToSpecificVersion:
    """Test upgrading to a specific version."""

    def test_upgrade_to_specific_release(self, production_environment):
        """Test upgrade --to-release stops at specified version."""
        run_prod = production_environment['run_prod']

        # Use dry-run to test the option parsing
        result = run_prod(['half_orm', 'dev', 'upgrade', '--to-release=0.1.1', '--dry-run'], check=False)

        # Should succeed (even if already at that version)
        assert result.returncode == 0


@pytest.mark.integration
class TestProductionDataPreservationOnToolMigration:
    """Regression test for the 2026-05-21 incident.

    A production DB was wiped after `pip install half-orm-dev` (new version)
    followed by `half_orm dev` (no subcommand). Root cause:
    _regenerate_modules_after_migration() called restore_database_from_schema()
    without checking the production flag.
    """

    def test_data_preserved_when_tool_migration_triggered(self, production_environment):
        """Running `half_orm dev` after a tool upgrade must not wipe production data.

        Scenario:
        1. Production server running — data present in DB (bootstrap inserted admin user).
        2. half-orm-dev is upgraded manually (pip install).
        3. .hop/config still has the old hop_version → version mismatch detected.
        4. User runs `half_orm dev` (no subcommand) — same trigger as the incident.
        5. Data must still be present — DB must NOT be wiped.
        """
        import re
        from half_orm.model import Model

        run_prod = production_environment['run_prod']
        prod_db_name = production_environment['prod_db_name']
        prod_env = production_environment['env']
        prod_project_dir = production_environment['prod_project_dir']

        # Pre-condition: bootstrap data present from clone
        model = Model(prod_db_name)
        Users = model.get_relation_class('public.users')
        admin = Users(email='admin@example.com')
        assert not admin.ho_is_empty()

        # Simulate a half-orm-dev upgrade: force a version mismatch in .hop/config
        # so that needs_migration() returns True on the next invocation.
        config_path = prod_project_dir / '.hop' / 'config'
        original_config = config_path.read_text()
        patched_config = re.sub(r'(hop_version\s*=\s*)\S+', r'\g<1>1.0.0-a1', original_config)
        config_path.write_text(patched_config)

        # Trigger: reproduce the exact command run during the incident
        run_prod(['half_orm', 'dev'], check=False)

        # THE CRITICAL ASSERTION: data must survive regardless of migration outcome
        assert not admin.ho_is_empty()

def _release_adding_dependency(production_environment, requirement):
    """Release 0.1.2: a dependency added to pyproject.toml, and a patch
    script importing hop_e2e_dep."""
    run_dev = production_environment['run_dev']
    dev_project = production_environment['dev_env']['project_dir']

    run_dev(['git', 'checkout', 'ho-prod'])
    run_dev(['half_orm', 'dev', 'release', 'create', 'patch'])  # 0.1.2
    run_dev(['half_orm', 'dev', 'patch', 'create', '3-new-dependency'])
    add_dependency(dev_project, requirement)
    patch_dir = dev_project / 'Patches' / '3-new-dependency'
    (patch_dir / '01_comments.sql').write_text(
        "CREATE TABLE public.comments (id SERIAL PRIMARY KEY, content TEXT);\n")
    (patch_dir / '02_use_dependency.py').write_text(
        "try:\n"
        "    import hop_e2e_dep\n"
        "except ImportError:\n"
        "    pass  # development has no .venv\n"
        "else:\n"
        "    print(hop_e2e_dep.VALUE)\n")
    run_dev(['half_orm', 'dev', 'patch', 'apply'])
    run_dev(['git', 'add', '.'])
    run_dev(['git', 'commit', '-m', 'New dependency', '--no-verify'])
    run_dev(['half_orm', 'dev', 'patch', 'merge', '--force'])
    run_dev(['git', 'checkout', 'ho-prod'])
    run_dev(['half_orm', 'dev', 'release', 'promote', 'prod'])
    run_dev(['git', 'push', 'origin', '--all'])
    run_dev(['git', 'push', 'origin', '--tags'])


def _tables(db_name):
    from half_orm.model import Model
    model = Model(db_name)
    try:
        return {row['table_name'] for row in model.execute_query(
            "SELECT table_name FROM information_schema.tables "
            "WHERE table_schema = 'public'")}
    finally:
        model.disconnect()


@pytest.mark.integration
class TestProductionDependencies:
    """A release adding a dependency: installed into .venv before the
    database is touched, with .venv saved for the rollback."""

    def test_dependency_installed_and_venv_saved(self, production_environment):
        prod_dir = production_environment['prod_project_dir']
        run_prod = production_environment['run_prod']
        make_project_venv(prod_dir)
        dependency = make_local_package(prod_dir.parent.parent / 'hop_e2e_dep')
        _release_adding_dependency(
            production_environment, f"hop-e2e-dep @ {dependency.as_uri()}")

        result = run_prod(['half_orm', 'dev', 'upgrade', '--skip-backup', '--yes'],
                          check=False)

        assert result.returncode == 0, result.stdout + result.stderr
        assert 'imported from hop_e2e_dep' in result.stdout
        assert 'comments' in _tables(production_environment['prod_db_name'])
        assert (prod_dir / '.hop' / 'backups' / 'venv-0.1.1' / 'bin' / 'python').exists()
        status = run_prod(['git', 'status', '--porcelain']).stdout
        assert status == ''

    def test_missing_dependency_changes_nothing(self, production_environment):
        prod_dir = production_environment['prod_project_dir']
        run_prod = production_environment['run_prod']
        make_project_venv(prod_dir)
        venv_files = sorted(p.relative_to(prod_dir) for p in (prod_dir / '.venv').rglob('*'))
        branch = run_prod(['git', 'branch', '--show-current']).stdout
        missing = prod_dir.parent.parent / 'nowhere'
        _release_adding_dependency(
            production_environment, f"hop-e2e-dep @ {missing.as_uri()}")

        result = run_prod(['half_orm', 'dev', 'upgrade', '--yes'], check=False)

        output = result.stdout + result.stderr
        assert result.returncode != 0, output
        assert 'dependencies of release 0.1.2 cannot be installed' in output
        assert '.venv was restored, nothing was changed' in output
        assert 'comments' not in _tables(production_environment['prod_db_name'])
        assert run_prod(['git', 'branch', '--show-current']).stdout == branch
        assert sorted(p.relative_to(prod_dir) for p in (prod_dir / '.venv').rglob('*')) == venv_files
        assert not any((prod_dir / '.hop' / 'backups').glob('*'))
