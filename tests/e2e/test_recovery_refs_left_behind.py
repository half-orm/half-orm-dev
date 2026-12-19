"""
E2E tests, compat(2.2.0a1, #94): what a command interrupted with an earlier
half_orm_dev left in .git. Its recovery refs (refs/hop/sync/before/<branch>)
are dropped when no sync is pending (#81); with .git/hop-sync-lock, every
command that changes the origin stops before changing anything, a migration
included.
"""
import pytest

from tests.e2e.test_migration_sync import _set_hop_version

pytestmark = pytest.mark.compat("2.2.0a1")


def recovery_refs(run):
    return run(['git', 'for-each-ref', '--format=%(refname)',
                'refs/hop/sync/before/']).stdout.split()


@pytest.mark.e2e
def test_refs_left_by_an_earlier_version_are_dropped(project_with_release):
    """Refs left behind before the fix go at the next command."""
    env = project_with_release
    run = env['run']
    project_dir = env['project_dir']

    run(['git', 'checkout', 'ho-prod'])
    run(['git', 'update-ref', 'refs/hop/sync/before/ho-patch/9-gone', 'HEAD'])
    run(['git', 'update-ref', 'refs/hop/sync/before/ho-prod', 'HEAD'])
    assert not (project_dir / '.git' / 'hop-sync-lock').exists()

    run(['half_orm', 'dev', 'release', 'create', 'patch'])

    assert recovery_refs(run) == []
    # 'recover' had nothing to bring back.
    branches = run(['git', 'branch', '-a']).stdout
    assert 'ho-patch/9-gone' not in branches


@pytest.mark.e2e
@pytest.mark.parametrize('to_migrate', [False, True])
def test_a_pending_sync_stops_the_command(project_with_release, old_hop_version, to_migrate):
    env = project_with_release
    run, project_dir = env['run'], env['project_dir']
    run(['git', 'checkout', 'ho-prod'])
    if to_migrate:
        _set_hop_version(run, project_dir, old_hop_version)
    refs = run(['git', 'ls-remote', 'origin']).stdout
    lock = project_dir / '.git' / 'hop-sync-lock'
    lock.write_text('{"tag": "lock-ho-prod-1", "command": "half_orm dev patch detach"}')
    command = ['migrate'] if to_migrate else ['release', 'create', 'patch']

    result = run(['half_orm', 'dev', *command], input_text='yes\n', check=False)

    output = result.stdout + result.stderr
    assert result.returncode != 0, output
    assert "'half_orm dev patch detach' was interrupted" in output, output
    assert (f'pip install half-orm-dev=={old_hop_version}' in output) is to_migrate, output
    assert ('rm .git/hop-sync-lock' in output) is not to_migrate, output
    assert run(['git', 'ls-remote', 'origin']).stdout == refs
