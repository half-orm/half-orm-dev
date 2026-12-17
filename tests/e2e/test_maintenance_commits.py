"""
E2E tests for migration dirty-check logic.

Verifies:
  1. hop migrate fails immediately if the working tree is dirty at invocation.
  2. hop migrate succeeds when the tree is clean at start, and updates
     .hop/config hop_version to the installed version.
  3. hop migrate adds .hop/production and .hop/.fetching to .gitignore
     via the 1.0.0a20 migration script.
"""
import re
import configparser
import pytest

from tests.e2e.conftest import commit_state, run_cmd
from half_orm_dev.utils import hop_version as installed_hop_version


def _downgrade_hop_version(run, project_dir, branch, old_version):
    """Write old_version into .hop/config (ho-state, #92), commit and push;
    then check out branch."""
    config_path = project_dir / '.hop' / 'config'
    content = config_path.read_text()
    content = re.sub(r'(hop_version\s*=\s*)\S+', rf'\g<1>{old_version}', content)
    config_path.write_text(content)
    commit_state(run, project_dir, f'test: downgrade hop_version to {old_version}')
    run(['git', 'checkout', branch])


@pytest.mark.e2e
class TestMigrateDirtyCheck:
    """hop migrate performs a single dirty check before any operation."""

    def test_migrate_fails_if_tree_dirty_at_start(self, initialized_project, old_hop_version):
        """hop migrate exits immediately when uncommitted changes exist."""
        env = initialized_project
        run = env['run']
        project_dir = env['project_dir']

        _downgrade_hop_version(run, project_dir, 'ho-prod', old_hop_version)
        run(['git', 'checkout', 'ho-prod'])

        # Modify a tracked file without staging it.
        gitignore = project_dir / '.gitignore'
        gitignore.write_text(gitignore.read_text() + '\n# dirty\n')

        result = run(['half_orm', 'dev', 'migrate'], input_text='yes\n', check=False)

        assert result.returncode != 0
        combined = result.stdout + result.stderr
        assert 'uncommitted changes' in combined.lower() or 'dirty' in combined.lower()

        # Restore
        run(['git', 'checkout', '--', '.gitignore'])

    def test_migrate_succeeds_with_clean_tree(self, initialized_project, old_hop_version):
        """hop migrate completes successfully when the tree is clean at start."""
        env = initialized_project
        run = env['run']
        project_dir = env['project_dir']

        _downgrade_hop_version(run, project_dir, 'ho-prod', old_hop_version)
        run(['git', 'checkout', 'ho-prod'])

        # Tree must be clean before migration.
        status = run(['git', 'status', '--short'])
        assert status.stdout.strip() == '', "Tree should be clean before migration"

        result = run(['half_orm', 'dev', 'migrate'], input_text='yes\n', check=False)

        assert result.returncode == 0, (
            f"hop migrate should succeed with clean tree.\n"
            f"STDOUT: {result.stdout}\nSTDERR: {result.stderr}"
        )

        # hop_version in .hop/config must be updated.
        config = configparser.ConfigParser()
        config.read(project_dir / '.hop' / 'config')
        assert config['halfORM']['hop_version'] == installed_hop_version()


# The project must start strictly below the migration this class
# exercises: get_pending_migrations() keeps `current < v <= target`. The
# old_hop_version fixture follows the installed version, so it stopped
# reaching below a20 releases ago - the test then skipped itself and had
# not run since.
VERSION_BEFORE_GITIGNORE_MIGRATION = '1.0.0-a19'


@pytest.mark.e2e
@pytest.mark.skip(reason="migration 1.0.0a20 works on the old state (.hop/ tracked on the code "
                         "branches), no longer built by init: ho-state since 2.1.0a1 (#92)")
class TestMigrateGitignoreUpdate:
    """Migration 1.0.0a20 adds .hop/production and .hop/.fetching to .gitignore."""

    def test_migrate_adds_gitignore_entries(self, initialized_project):
        """After migration, .gitignore contains .hop/production and .hop/.fetching."""
        env = initialized_project
        run = env['run']
        project_dir = env['project_dir']

        _downgrade_hop_version(
            run, project_dir, 'ho-prod', VERSION_BEFORE_GITIGNORE_MIGRATION
        )
        run(['git', 'checkout', 'ho-prod'])

        # Remove the entries from .gitignore so the migration has something to do.
        gitignore = project_dir / '.gitignore'
        original = gitignore.read_text()
        stripped = '\n'.join(
            line for line in original.splitlines()
            if line not in ('.hop/production', '.hop/.fetching')
        )
        gitignore.write_text(stripped)
        run(['git', 'add', '.gitignore'])
        run(['git', 'commit', '--no-verify', '-m', 'test: remove hop gitignore entries'])
        run(['git', 'push', '--no-verify', 'origin', 'ho-prod'])

        result = run(['half_orm', 'dev', 'migrate'], input_text='yes\n', check=False)

        assert result.returncode == 0, (
            f"hop migrate should succeed.\nSTDOUT: {result.stdout}\nSTDERR: {result.stderr}"
        )

        content = gitignore.read_text()
        assert '.hop/production' in content, ".hop/production missing from .gitignore after migration"
        assert '.hop/.fetching' in content, ".hop/.fetching missing from .gitignore after migration"
