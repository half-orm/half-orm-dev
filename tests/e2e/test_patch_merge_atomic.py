"""
End-to-end tests: `patch merge` publishes in one atomic push (#94).

The release branch, ho-state and the rename ho-patch/<id> → ho-staged/<id>
reach the origin together, or nothing does. Before, the rename came after,
in two pushes of its own: refused, the patch was staged with its branch
still named ho-patch/<id>.
"""

import pytest

from tests.e2e.conftest import run_cmd
from tests.e2e.test_unstage import _origin_sha, _patch, _toml

pytestmark = [pytest.mark.e2e, pytest.mark.integration]

BRANCHES = ('ho-patch/1-first', 'ho-staged/1-first', 'ho-release/0.1.0', 'ho-state', 'ho-prod')


def _tips(env):
    return {name: _origin_sha(env, f'refs/heads/{name}') for name in BRANCHES}


def _local_sha(env, ref):
    return env['run'](['git', 'rev-parse', '--verify', '--quiet', ref],
                      check=False).stdout.strip() or None


def _merge(env):
    return env['run'](['half_orm', 'dev', 'patch', 'merge'], input_text='y\n', check=False)


def _receive_hook(env, name, script):
    hook = env['git_origin'] / 'hooks' / name
    hook.write_text(f'#!/bin/sh\n{script}\n')
    hook.chmod(0o755)
    return hook


def _assert_nothing_changed(env, tips, local, result):
    output = result.stdout + result.stderr
    assert result.returncode != 0, output
    assert 'Traceback' not in output, output
    assert _tips(env) == tips
    run = env['run']
    assert run(['git', 'symbolic-ref', '--short', 'HEAD']).stdout.strip() == 'ho-patch/1-first'
    assert _local_sha(env, 'refs/heads/ho-patch/1-first') == local
    assert _local_sha(env, 'refs/heads/ho-staged/1-first') is None
    assert _local_sha(env, 'refs/heads/ho-release/0.1.0') == tips['ho-release/0.1.0']
    assert run(['git', 'status', '--porcelain']).stdout.strip() == ''
    assert run_cmd(['git', 'status', '--porcelain'],
                   cwd=env['project_dir'] / '.hop').stdout.strip() == ''


@pytest.fixture
def candidate(project_with_release):
    "1-first, ready to merge, checked out; its last commit is not pushed."
    env = project_with_release
    _patch(env, '1-first')
    run = env['run']
    run(['git', 'checkout', 'ho-patch/1-first'])
    (env['project_dir'] / 'Patches' / '1-first' / 'NOTES.md').write_text('not pushed\n')
    run(['git', 'add', 'Patches/1-first/NOTES.md'])
    run(['git', 'commit', '-m', 'notes'])
    env['local'] = _local_sha(env, 'HEAD')
    assert env['local'] != _origin_sha(env, 'refs/heads/ho-patch/1-first')
    return env


def test_the_rename_is_in_the_push_of_the_merge(candidate):
    env = candidate
    log = env['git_origin'] / 'pushes.log'
    _receive_hook(env, 'pre-receive', f"""while read old new ref; do
    case "$ref" in refs/heads/*) printf '%s ' "$ref" >> '{log}';; esac
done
echo >> '{log}'""")

    result = _merge(env)

    assert result.returncode == 0, result.stdout + result.stderr
    # The pushes of the lock only carry a tag.
    pushes = [set(line.split()) for line in log.read_text().splitlines() if line.strip()]
    assert pushes == [{'refs/heads/ho-release/0.1.0', 'refs/heads/ho-state',
                       'refs/heads/ho-patch/1-first', 'refs/heads/ho-staged/1-first'}]
    # The branch, with its commit not pushed, under its new name only.
    for sha in (_origin_sha, _local_sha):
        assert sha(env, 'refs/heads/ho-patch/1-first') is None
        assert sha(env, 'refs/heads/ho-staged/1-first') == env['local']
    assert _local_sha(env, 'refs/remotes/origin/ho-patch/1-first') is None
    assert env['run'](['git', 'rev-parse', '--abbrev-ref', 'ho-staged/1-first@{u}']
                      ).stdout.strip() == 'origin/ho-staged/1-first'
    assert _toml(env, '0.1.0')['1-first']['status'] == 'staged'


def test_a_refused_rename_publishes_nothing(candidate):
    """The origin refuses ho-staged/*: the patch used to be staged anyway."""
    env = candidate
    tips = _tips(env)
    hook = _receive_hook(env, 'update', """case "$1" in
    refs/heads/ho-staged/*) exit 1;;
esac
exit 0""")

    result = _merge(env)

    assert 'nothing was published' in result.stdout + result.stderr
    _assert_nothing_changed(env, tips, env['local'], result)

    # Run again once accepted: it goes through.
    hook.unlink()
    result = _merge(env)
    assert result.returncode == 0, result.stdout + result.stderr
    assert _origin_sha(env, 'refs/heads/ho-staged/1-first') == env['local']


def test_a_push_on_the_patch_branch_in_between_publishes_nothing(candidate):
    """Another developer pushes on ho-patch/1-first during the merge: their
    commit is not lost with the old name."""
    env = candidate
    run = env['run']
    tips = _tips(env)
    other = env['project_dir'].parent / 'other-developer'
    run_cmd(['git', 'clone', '-q', '-b', 'ho-patch/1-first', str(env['git_origin']), str(other)])
    run_cmd(['git', '-c', 'user.name=other', '-c', 'user.email=other@example.org',
             'commit', '-q', '--allow-empty', '-m', 'in between'], cwd=other)
    theirs = run_cmd(['git', 'rev-parse', 'HEAD'], cwd=other).stdout.strip()
    hooks = env['project_dir'].parent / 'test-hooks'
    hooks.mkdir()
    marker = hooks / 'done'
    hook = hooks / 'pre-push'
    hook.write_text(f"""#!/bin/sh
if grep -q 'refs/heads/ho-release/0.1.0 ' && [ ! -f '{marker}' ]; then
    touch '{marker}'
    cd '{other}' && env -u GIT_DIR git push -q origin ho-patch/1-first
fi
exit 0
""")
    hook.chmod(0o755)
    run(['git', 'config', 'core.hooksPath', str(hooks)])

    result = _merge(env)

    assert marker.exists()
    assert 'nothing was published' in result.stdout + result.stderr
    _assert_nothing_changed(env, {**tips, 'ho-patch/1-first': theirs}, env['local'], result)


def test_a_leftover_with_nothing_of_its_own_is_replaced(candidate):
    """ho-staged/1-first left by an earlier merge, behind the patch branch."""
    env = candidate
    run_cmd(['git', 'branch', 'ho-staged/1-first', 'ho-patch/1-first'], cwd=env['git_origin'])

    result = _merge(env)

    assert result.returncode == 0, result.stdout + result.stderr
    assert _origin_sha(env, 'refs/heads/ho-staged/1-first') == env['local']
    assert _origin_sha(env, 'refs/heads/ho-patch/1-first') is None


def test_the_name_taken_with_other_commits_is_refused_before_the_tests(candidate):
    env = candidate
    other = run_cmd(['git', '-c', 'user.name=other', '-c', 'user.email=other@example.org',
                     'commit-tree', '-p', 'ho-patch/1-first', '-m', 'of its own',
                     'ho-patch/1-first^{tree}'], cwd=env['git_origin']).stdout.strip()
    run_cmd(['git', 'branch', 'ho-staged/1-first', other], cwd=env['git_origin'])
    tips = _tips(env)

    result = _merge(env)

    output = result.stdout + result.stderr
    assert 'origin/ho-staged/1-first already exists' in output, output
    assert 'git push origin --delete ho-staged/1-first' in output, output
    assert 'Validating patch' not in output, output
    assert result.returncode != 0
    assert _tips(env) == tips
