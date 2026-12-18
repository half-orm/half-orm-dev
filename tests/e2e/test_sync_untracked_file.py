"""
E2E test: an untracked file does not make the .hop/ sync fail (#79).

On a project, a developer keeps an untracked file in the working tree (a .env
that only the release's .gitignore ignores yet). `patch merge` syncs .hop/ to
the other active branches; on ho-prod, already up to date, there is nothing
to commit. The sync used to take the untracked file for a change, run
`git commit`, fail ("nothing added to commit but untracked files present"),
and keep the sync lock: the next command stopped with "A previous sync
operation was interrupted".
"""
import pytest


@pytest.mark.e2e
def test_untracked_file_does_not_break_the_sync(project_with_release):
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
    # As on the project where it was seen: the patch makes the .gitignore
    # ignore the file, ho-prod does not ignore it yet.
    with open(project_dir / '.gitignore', 'a') as gitignore:
        gitignore.write('\nlocal-settings.txt\n')
    run(['half_orm', 'dev', 'patch', 'apply'])
    run(['git', 'add', '.'])
    run(['git', 'commit', '-m', 'Add feat'])

    (project_dir / 'local-settings.txt').write_text('secret\n')

    result = run(['half_orm', 'dev', 'patch', 'merge'], input_text='y\n', check=False)

    output = result.stdout + result.stderr
    assert result.returncode == 0, output
    assert 'sync error' not in output
    assert 'is incomplete' not in output
    assert not (project_dir / '.git' / 'hop-sync-lock').exists()
    # The untracked file is still there, untouched.
    assert (project_dir / 'local-settings.txt').read_text() == 'secret\n'

    # The next command that changes the origin is not blocked (a major
    # release: a patch release below the staged 1-feat is refused, #97).
    run(['half_orm', 'dev', 'release', 'create', 'major'])
