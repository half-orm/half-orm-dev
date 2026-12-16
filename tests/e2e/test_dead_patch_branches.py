"""
E2E test: the branch of a merged patch does not come back (#82).

`patch merge` renames ho-patch/X to ho-staged/X. On a project, ho-patch/X
branches of merged and promoted patches came back on the origin (pushed by
'recover', then by the sync of every clone). Now a ho-patch/X whose patch
is merged is neither recreated locally, nor synced, nor pushed; the command
says so, and `check` offers to delete it.
"""
import pytest


@pytest.mark.e2e
def test_branch_of_a_merged_patch_is_not_brought_back(project_with_release):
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

    # A leftover ho-patch/1-feat comes back on the origin (as an older
    # half_orm_dev did).
    run(['git', 'push', 'origin', 'ho-staged/1-feat:refs/heads/ho-patch/1-feat'])
    leftover = run(['git', 'ls-remote', 'origin', 'refs/heads/ho-patch/1-feat']).stdout.split()[0]

    # The next command that changes the origin.
    run(['git', 'checkout', f'ho-release/{version}'])
    assert run(['git', 'branch', '--list', 'ho-patch/1-feat']).stdout.strip() == '', 'before'
    result = run(['half_orm', 'dev', 'patch', 'create', '2-other'])

    assert 'ho-patch/1-feat (merged into release' in result.stderr
    assert result.stderr.count('ho-patch/1-feat (merged') == 1
    # Not recreated locally, not synced nor pushed.
    assert run(['git', 'branch', '--list', 'ho-patch/1-feat']).stdout.strip() == ''
    after = run(['git', 'ls-remote', 'origin', 'refs/heads/ho-patch/1-feat']).stdout.split()[0]
    assert after == leftover

    # `check` offers to delete it, locally and on the origin.
    run(['git', 'checkout', f'ho-release/{version}'])
    checked = run(['half_orm', 'dev', 'check'], input_text='y\n' * 3)
    assert 'ho-patch/1-feat' in checked.stdout
    assert run(['git', 'ls-remote', 'origin', 'refs/heads/ho-patch/1-feat']).stdout.strip() == ''
