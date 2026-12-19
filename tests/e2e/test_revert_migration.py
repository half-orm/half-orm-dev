"""
End-to-end tests: `revert-migration` publishes in one atomic push (#94).

The branches, ho-state (the version of the repository) and the deletion of
the tag reach the origin together, or nothing does. Before, each branch was
a push of its own, and ho-state was forgotten: the repository still said it
was at the new version.
"""

import pytest

from half_orm_dev.utils import hop_version as installed_hop_version
from tests.e2e.conftest import run_cmd
from tests.e2e.test_migration_atomic import (  # noqa: F401 (to_migrate: fixture)
    BRANCHES, _migrate, _pyproject, _refs, to_migrate)
from tests.e2e.test_migration_sync import _get_hop_version

pytestmark = [pytest.mark.e2e, pytest.mark.integration]

TAG = f'ho-migration/{installed_hop_version()}'


@pytest.fixture
def migrated(to_migrate):  # noqa: F811
    env = to_migrate
    result = _migrate(env)
    assert result.returncode == 0, result.stdout + result.stderr
    env['run'](['git', 'checkout', 'ho-prod'])
    return env


def _revert(env):
    return env['run'](['half_orm', 'dev', 'revert-migration'], check=False)


def _tags(env, cwd):
    return run_cmd(['git', 'tag', '-l', 'ho-migration/*', 'lock-*'], cwd=cwd).stdout.split()


def _everything(env):
    return [f(env, env[where]) for where in ('git_origin', 'project_dir') for f in (_refs, _tags)]


def _hook(env, name, script):
    hook = env['git_origin'] / 'hooks' / name
    hook.write_text(f'#!/bin/sh\n{script}\n')
    hook.chmod(0o755)
    return hook


def _assert_clean(env):
    for cwd in (env['project_dir'], env['project_dir'] / '.hop'):
        assert run_cmd(['git', 'status', '--porcelain'], cwd=cwd).stdout == ''


def test_one_push_for_all_of_it(migrated, old_hop_version):
    env = migrated
    log = env['git_origin'] / 'pushes.log'
    _hook(env, 'pre-receive', f"""while read old new ref; do
    case "$ref" in refs/tags/lock-*) ;; *) printf '%s ' "$ref" >> '{log}';; esac
done
echo >> '{log}'""")

    result = _revert(env)

    assert result.returncode == 0, result.stdout + result.stderr
    assert f'pip install half-orm-dev=={old_hop_version}' in result.stdout
    pushes = [set(line.split()) for line in log.read_text().splitlines() if line.strip()]
    assert pushes == [{'refs/heads/ho-prod', 'refs/heads/ho-release/0.1.0',
                       'refs/heads/ho-state', f'refs/tags/{TAG}'}]
    assert _get_hop_version(env['run']) == old_hop_version
    assert old_hop_version in (env['project_dir'] / '.hop' / 'config').read_text()
    for branch in BRANCHES:
        assert old_hop_version in _pyproject(env, branch), branch
    assert _refs(env, env['project_dir']) == _refs(env, env['git_origin'])
    assert _tags(env, env['project_dir']) == _tags(env, env['git_origin']) == []
    _assert_clean(env)

    # The repository can be migrated again.
    result = _migrate(env)
    assert result.returncode == 0, result.stdout + result.stderr
    assert _get_hop_version(env['run']) == installed_hop_version()


@pytest.mark.parametrize('refused', ['refs/heads/ho-prod', 'refs/heads/ho-state'])
def test_a_refused_branch_publishes_nothing(migrated, refused, old_hop_version):
    env = migrated
    before = _everything(env)
    hook = _hook(env, 'update', f'[ "$1" = {refused} ] && exit 1\nexit 0')

    result = _revert(env)

    output = result.stdout + result.stderr
    assert result.returncode != 0, output
    assert 'nothing was published' in output, output
    assert 'Traceback' not in output, output
    assert _everything(env) == before
    _assert_clean(env)

    hook.unlink()
    assert _revert(env).returncode == 0
    assert _get_hop_version(env['run']) == old_hop_version


def test_a_conflict_changes_nothing(migrated):
    "What the migration wrote in pyproject.toml was changed since, on the release."
    env, run = migrated, migrated['run']
    run(['git', 'checkout', 'ho-release/0.1.0'])
    pyproject = env['project_dir'] / 'pyproject.toml'
    pyproject.write_text(pyproject.read_text().replace(installed_hop_version(), '9.9.9'))
    run(['git', 'commit', '--no-verify', '-qam', 'by hand'])
    run(['git', 'push', '-q', '--no-verify', 'origin', 'ho-release/0.1.0'])
    run(['git', 'checkout', 'ho-prod'])
    before = _everything(env)

    result = _revert(env)

    output = result.stdout + result.stderr
    assert result.returncode != 0, output
    assert 'ho-release/0.1.0' in output and 'pyproject.toml' in output, output
    assert 'Nothing was changed' in output, output
    assert _everything(env) == before
    _assert_clean(env)


def test_a_tag_the_origin_does_not_have(migrated, old_hop_version):
    "The push of the tag failed at the migration, which only reports it."
    env = migrated
    env['run'](['git', 'push', '--no-verify', 'origin', f':refs/tags/{TAG}'])

    result = _revert(env)

    assert result.returncode == 0, result.stdout + result.stderr
    assert _get_hop_version(env['run']) == old_hop_version
    assert _tags(env, env['project_dir']) == []
