"""
E2E test: the recovery refs of the .hop/ sync do not outlive the command (#81).

refs/hop/sync/before/<branch> only exist while a sync runs, so that
'half_orm dev recover' can finish it after a crash. `patch merge` pushed the
branches of its deferred sync without deleting their refs: every merge left
one per branch (ho-prod, the release, the merged ho-patch/X itself). A later
partial failure then kept the lock for them, and 'recover' pushed those
branches back long after they were renamed or deleted.
"""
import pytest


def recovery_refs(run):
    return run(['git', 'for-each-ref', '--format=%(refname)',
                'refs/hop/sync/before/']).stdout.split()


@pytest.mark.e2e
def test_merge_leaves_no_recovery_ref(project_with_release):
    env = project_with_release
    run = env['run']
    project_dir = env['project_dir']
    version = env['release_version']

    run(['git', 'checkout', f'ho-release/{version}'])
    run(['half_orm', 'dev', 'patch', 'create', '1-feat'])
    run(['git', 'checkout', 'ho-patch/1-feat'])
    (project_dir / 'Patches' / '1-feat' / '01_table.sql').write_text(
        'CREATE TABLE feat (id SERIAL PRIMARY KEY);'
    )
    run(['half_orm', 'dev', 'patch', 'apply'])
    run(['git', 'add', '.'])
    run(['git', 'commit', '-m', 'Add feat'])

    run(['half_orm', 'dev', 'patch', 'merge'], input_text='y\n')

    assert recovery_refs(run) == []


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
