"""
End-to-end tests: a migration publishes in one atomic push (#94).

The new version (ho-state) and the files it changes on ho-prod and on the
release branches reach the origin together, or nothing does. Before,
ho-state was published first, then each branch: interrupted in between, the
repository said it was migrated and its branches were not.
"""

import pytest

from half_orm_dev.utils import hop_version as installed_hop_version
from tests.e2e.conftest import run_cmd
from tests.e2e.test_migration_sync import _get_hop_version, _set_hop_version

pytestmark = [pytest.mark.e2e, pytest.mark.integration]

BRANCHES = ('ho-prod', 'ho-release/0.1.0')


def _refs(env, cwd):
    out = run_cmd(['git', 'for-each-ref', '--format=%(refname) %(objectname)', 'refs/heads'],
                  cwd=cwd).stdout
    return dict(line.split() for line in out.splitlines())


def _pyproject(env, branch):
    return env['run'](['git', 'show', f'origin/{branch}:pyproject.toml']).stdout



@pytest.fixture
def to_migrate(project_with_release, old_hop_version):
    "The project as the previous version left it: its version in pyproject.toml too."
    env = project_with_release
    run, project_dir = env['run'], env['project_dir']
    for branch in BRANCHES:
        run(['git', 'checkout', branch])
        pyproject = project_dir / 'pyproject.toml'
        text = pyproject.read_text()
        assert installed_hop_version() in text
        pyproject.write_text(text.replace(installed_hop_version(), old_hop_version))
        run(['git', 'commit', '--no-verify', '-qam', 'previous version'])
        run(['git', 'push', '-q', '--no-verify', 'origin', branch])
    _set_hop_version(run, project_dir, old_hop_version)
    run(['git', 'checkout', 'ho-release/0.1.0'])
    return env


def _migrate(env):
    return env['run'](['half_orm', 'dev', 'migrate'], input_text='yes\n', check=False)


def test_one_push(to_migrate):
    env = to_migrate
    log = env['git_origin'] / 'pushes.log'
    hook = env['git_origin'] / 'hooks' / 'pre-receive'
    hook.write_text(f"""#!/bin/sh
while read old new ref; do
    case "$ref" in refs/heads/*) printf '%s ' "$ref" >> '{log}';; esac
done
echo >> '{log}'
""")
    hook.chmod(0o755)

    result = _migrate(env)

    assert result.returncode == 0, result.stdout + result.stderr
    pushes = [set(line.split()) for line in log.read_text().splitlines() if line.strip()]
    assert pushes[0] == {'refs/heads/ho-prod', 'refs/heads/ho-release/0.1.0', 'refs/heads/ho-state'}
    assert _get_hop_version(env['run']) == installed_hop_version()
    for branch in BRANCHES:
        assert installed_hop_version() in _pyproject(env, branch), branch
    assert _refs(env, env['project_dir']) == _refs(env, env['git_origin'])
    # What revert-migration needs: the commit of each branch.
    tag = env['run'](['git', 'tag', '-l', '--format=%(contents)',
                      f'ho-migration/{installed_hop_version()}']).stdout
    for branch in BRANCHES:
        assert f'{branch}:' in tag, tag


def test_a_refused_branch_publishes_nothing(to_migrate, old_hop_version):
    env = to_migrate
    before = _refs(env, env['git_origin']), _refs(env, env['project_dir'])
    hook = env['git_origin'] / 'hooks' / 'update'
    hook.write_text('#!/bin/sh\n[ "$1" = refs/heads/ho-release/0.1.0 ] && exit 1\nexit 0\n')
    hook.chmod(0o755)

    result = _migrate(env)

    output = result.stdout + result.stderr
    assert result.returncode != 0, output
    assert 'nothing was published' in output, output
    assert 'Traceback' not in output, output
    assert (_refs(env, env['git_origin']), _refs(env, env['project_dir'])) == before
    assert _get_hop_version(env['run']) == old_hop_version
    assert old_hop_version in (env['project_dir'] / '.hop' / 'config').read_text()
    assert env['run'](['git', 'status', '--porcelain']).stdout == ''

    # Run again once accepted: it goes through.
    hook.unlink()
    result = _migrate(env)
    assert result.returncode == 0, result.stdout + result.stderr
    assert _get_hop_version(env['run']) == installed_hop_version()
