"""
A command that asks for a confirmation refuses uncommitted changes with a
message, before the question. `patch merge` asked, then ended on a traceback.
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
def test_detach_attach_and_unstage_refuse_before_asking(project_with_release):
    """The other commands that ask for a confirmation, in turn on one patch."""
    run = project_with_release['run']
    project_dir = project_with_release['project_dir']

    def refused_with_uncommitted_changes(*command):
        changed = project_dir / 'pyproject.toml'
        committed = changed.read_text()
        refs_before = run(['git', 'ls-remote', 'origin']).stdout
        changed.write_text(committed + '# not committed\n')

        refused = run(['half_orm', 'dev', *command], input_text='y\n', check=False)
        output = refused.stdout + refused.stderr

        assert refused.returncode == 1, output
        assert 'Error: Working directory has uncommitted changes.' in refused.stderr, output
        assert 'Traceback' not in output
        assert 'Continue?' not in output
        assert run(['git', 'ls-remote', 'origin']).stdout == refs_before
        changed.write_text(committed)
        run(['half_orm', 'dev', *command, '--force'])

    run(['half_orm', 'dev', 'patch', 'create', '1-dirty'])
    refused_with_uncommitted_changes('patch', 'detach', '1-dirty')
    run(['git', 'checkout', 'ho-release/0.1.0'])
    refused_with_uncommitted_changes('release', 'attach-patch', '1-dirty')
    run(['git', 'checkout', 'ho-patch/1-dirty'])
    run(['half_orm', 'dev', 'patch', 'apply'])
    run(['git', 'add', '-A'])
    run(['git', 'commit', '--no-verify', '--allow-empty', '-m', 'applied'])
    run(['half_orm', 'dev', 'patch', 'merge', '--force'])
    refused_with_uncommitted_changes('patch', 'unstage', '1-dirty')
