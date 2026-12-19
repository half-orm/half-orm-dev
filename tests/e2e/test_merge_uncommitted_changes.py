"""
`patch merge` with uncommitted changes: refused with a message, before any
question. It asked for a confirmation, then ended on a traceback.
"""
import pytest


@pytest.mark.e2e
def test_merge_refuses_uncommitted_changes_before_asking(project_with_release):
    run = project_with_release['run']
    project_dir = project_with_release['project_dir']

    run(['half_orm', 'dev', 'patch', 'create', '1-dirty'])
    readme = project_dir / 'Patches' / '1-dirty' / 'README.md'
    readme.write_text(readme.read_text() + 'not committed\n')
    refs_before = run(['git', 'ls-remote', 'origin']).stdout

    refused = run(['half_orm', 'dev', 'patch', 'merge'], input_text='y\n', check=False)
    output = refused.stdout + refused.stderr

    assert refused.returncode == 1, output
    assert 'Error: Working directory has uncommitted changes.' in refused.stderr, output
    assert 'Patches/1-dirty/README.md' in refused.stderr, output
    assert 'Traceback' not in output
    assert 'Close patch' not in output

    assert run(['git', 'ls-remote', 'origin']).stdout == refs_before
    assert run(['git', 'branch', '--show-current']).stdout.strip() == 'ho-patch/1-dirty'
    assert 'not committed' in readme.read_text()


@pytest.mark.e2e
def test_detach_with_uncommitted_changes_is_a_message(project_with_release):
    "The other commands only relied on the group: no traceback there either."
    run = project_with_release['run']
    project_dir = project_with_release['project_dir']

    run(['half_orm', 'dev', 'patch', 'create', '1-dirty'])
    readme = project_dir / 'Patches' / '1-dirty' / 'README.md'
    readme.write_text(readme.read_text() + 'not committed\n')

    refused = run(['half_orm', 'dev', 'patch', 'detach', '--force'], check=False)

    assert refused.returncode != 0
    assert 'uncommitted changes' in refused.stderr, refused.stdout + refused.stderr
    assert 'Traceback' not in refused.stdout + refused.stderr
