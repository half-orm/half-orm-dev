"""
E2E tests for migration sync behaviour.

Verifies that when a migration is triggered from a non-ho-prod branch:
  1. All active branches receive the .hop/ sync commit.
  2. After migration the current branch is restored to the originating branch.
  3. The Patches/ directory is left intact on both the release and patch branches.
"""
import configparser
import re
import pytest

from half_orm_dev.utils import hop_version as installed_hop_version
from tests.e2e.conftest import commit_state


def _get_hop_version(run):
    """The hop_version of the project: in the config of origin/ho-state (#92)."""
    config = configparser.ConfigParser()
    config.read_string(run(['git', 'show', 'origin/ho-state:config']).stdout)
    return config['halfORM']['hop_version']


def _set_hop_version(run, project_dir, version_str):
    """Overwrite hop_version in .hop/config (ho-state), commit and push."""
    config_path = project_dir / '.hop' / 'config'
    content = config_path.read_text()
    content = re.sub(r'(hop_version\s*=\s*)\S+', rf'\g<1>{version_str}', content)
    config_path.write_text(content)
    commit_state(run, project_dir, f'test: downgrade hop_version to {version_str}')


@pytest.mark.e2e
def test_migration_from_patch_branch_syncs_all_branches(project_with_fk_patch, old_hop_version):
    """
    Running a migration while on a patch branch must:
    - publish the updated hop_version on ho-state (the one copy of .hop/, #92)
    - leave the caller back on the originating patch branch
    - leave Patches/ directories intact
    """
    env = project_with_fk_patch
    run = env['run']
    project_dir = env['project_dir']

    active_branches = ['ho-prod', 'ho-release/0.1.0', 'ho-patch/1-author-post']
    installed_version = installed_hop_version()

    # Clean the working tree before switching branches for setup commits.
    # patch apply leaves generated module files (untracked/modified) that
    # would prevent checkout and git commit on other branches.
    run(['git', 'stash', '-u'], check=False)

    # Downgrade hop_version on every active branch so migration is needed.
    # old_hop_version is one pre-release step below the installed version and
    # shares the same release tuple — no real migration scripts exist between
    # the two, so get_pending_migrations detects a mismatch without running
    # interactive scripts.
    _set_hop_version(run, project_dir, old_hop_version)

    # Trigger migration from the patch branch
    run(['git', 'checkout', 'ho-patch/1-author-post'])
    # "yes", not "y": when the installed version has breaking-changes
    # notes (migrations/hop/), the migration asks for an explicit "yes";
    # without notes, "yes" answers the y/n confirmation as well.
    result = run(['half_orm', 'dev', 'migrate'], input_text='yes\n')

    # 1. Current branch must be restored to the originating patch branch
    result = run(['git', 'rev-parse', '--abbrev-ref', 'HEAD'])
    assert result.stdout.strip() == 'ho-patch/1-author-post', (
        "After migration the current branch should be ho-patch/1-author-post, "
        f"got: {result.stdout.strip()!r}"
    )

    # 2. ho-state has the updated hop_version, and no code branch tracks .hop/
    assert _get_hop_version(run) == installed_version
    for branch in active_branches:
        assert run(['git', 'ls-tree', branch, '.hop']).stdout == '', branch

    # 3. Patches/ directory must be intact on both the release and patch branches
    run(['git', 'checkout', 'ho-release/0.1.0'])
    assert (project_dir / 'Patches').exists(), \
        "Patches/ directory missing on ho-release/0.1.0 after migration"

    run(['git', 'checkout', 'ho-patch/1-author-post'])
    assert (project_dir / 'Patches' / '1-author-post').exists(), \
        "Patch directory Patches/1-author-post missing on ho-patch/1-author-post after migration"


@pytest.mark.e2e
def test_migration_keeps_the_modules_of_the_staged_patches(project_with_fk_patch, old_hop_version):
    """
    After a migration, a release branch is regenerated with its staged
    patches applied: their modules and tests are not deleted (before, it was
    regenerated on the production schema alone).
    """
    env = project_with_fk_patch
    run = env['run']
    project_dir = env['project_dir']
    package = env['db_name']

    run(['git', 'add', '.'])
    run(['git', 'commit', '-m', 'author and post'])
    run(['half_orm', 'dev', 'patch', 'merge'], input_text='y\n')
    expected = [f'{package}/public/author.py', f'{package}/public/post.py',
                'tests/public/author/constraints.txt']
    files = run(['git', 'ls-tree', '-r', '--name-only', 'origin/ho-release/0.1.0']).stdout.split()
    assert set(expected) <= set(files)

    for branch in ('ho-release/0.1.0', 'ho-prod'):
        _set_hop_version_on_branch(run, project_dir, branch, old_hop_version)
    run(['half_orm', 'dev', 'migrate'], input_text='yes\n')

    run(['git', 'fetch', 'origin'])
    files = run(['git', 'ls-tree', '-r', '--name-only', 'origin/ho-release/0.1.0']).stdout.split()
    for path in expected:
        assert path in files, path
    assert _get_hop_version_on_branch(run, project_dir, 'ho-release/0.1.0') == installed_hop_version()
