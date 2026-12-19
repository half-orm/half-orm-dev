"""
End-to-end tests: `patch detach` publishes in one atomic push (#94).

The release file (ho-state), the copies of Patches/detached/<id> on ho-prod
and the release branches, and the branch renamed ho-detached/<id> reach the
origin together, or nothing does. Before, each was a push of its own, and a
refused rename left the patch detached with its branch still ho-patch/<id>.

The directory is always the one of the patch's branch, wherever the command
is run from.
"""

import pytest

from tests.e2e.conftest import run_cmd
from tests.e2e.test_unstage import _origin_sha, _patch, _toml

pytestmark = [pytest.mark.e2e, pytest.mark.integration]


def _refs(env):
    return run_cmd(['git', 'for-each-ref', '--format=%(refname) %(objectname)', 'refs/heads'],
                   cwd=env['git_origin']).stdout.splitlines()


def _local_refs(env):
    return env['run'](['git', 'for-each-ref', '--format=%(refname) %(objectname)',
                       'refs/heads']).stdout.splitlines()


def _show(env, ref, path):
    return run_cmd(['git', 'show', f'{ref}:{path}'], cwd=env['git_origin'], check=False).stdout


def _current(env):
    return env['run'](['git', 'branch', '--show-current']).stdout.strip()


def _detach(env, *args):
    return env['run'](['half_orm', 'dev', 'patch', 'detach', *args, '--force'], check=False)


def _hook(env, name, script):
    hook = env['git_origin'] / 'hooks' / name
    hook.write_text(f'#!/bin/sh\n{script}\n')
    hook.chmod(0o755)
    return hook


def _assert_clean(env):
    assert env['run'](['git', 'status', '--porcelain']).stdout.strip() == ''
    assert run_cmd(['git', 'status', '--porcelain'],
                   cwd=env['project_dir'] / '.hop').stdout.strip() == ''


@pytest.fixture
def candidate(project_with_release):
    "1-first, a candidate, checked out; its last commit is not pushed."
    env = project_with_release
    _patch(env, '1-first')
    run = env['run']
    run(['git', 'checkout', 'ho-patch/1-first'])
    (env['project_dir'] / 'Patches' / '1-first' / 'NOTES.md').write_text('not pushed\n')
    run(['git', 'add', 'Patches/1-first/NOTES.md'])
    run(['git', 'commit', '-m', 'notes'])
    env['local'] = run(['git', 'rev-parse', 'HEAD']).stdout.strip()
    assert env['local'] != _origin_sha(env, 'refs/heads/ho-patch/1-first')
    return env


def test_one_push_for_all_of_it(candidate):
    env = candidate
    log = env['git_origin'] / 'pushes.log'
    _hook(env, 'pre-receive', f"""while read old new ref; do
    case "$ref" in refs/heads/*) printf '%s ' "$ref" >> '{log}';; esac
done
echo >> '{log}'""")

    result = _detach(env)

    assert result.returncode == 0, result.stdout + result.stderr
    pushes = [set(line.split()) for line in log.read_text().splitlines() if line.strip()]
    assert pushes == [{'refs/heads/ho-prod', 'refs/heads/ho-release/0.1.0', 'refs/heads/ho-state',
                       'refs/heads/ho-patch/1-first', 'refs/heads/ho-detached/1-first'}]
    assert '1-first' not in _toml(env, '0.1.0')
    for branch in ('ho-prod', 'ho-release/0.1.0', 'ho-detached/1-first'):
        assert _show(env, branch, 'Patches/detached/1-first/NOTES.md') == 'not pushed\n', branch
        assert _show(env, branch, 'Patches/1-first/NOTES.md') == '', branch
    # One commit on the branch, on top of the one not pushed.
    assert _origin_sha(env, 'refs/heads/ho-detached/1-first^') == env['local']
    assert _origin_sha(env, 'refs/heads/ho-patch/1-first') is None
    # The clone follows, on the frozen branch.
    assert _current(env) == 'ho-detached/1-first'
    assert _local_refs(env) == _refs(env)
    _assert_clean(env)


def test_a_refused_rename_publishes_nothing(candidate):
    env = candidate
    origin, local = _refs(env), _local_refs(env)
    hook = _hook(env, 'update', """case "$1" in
    refs/heads/ho-detached/*) exit 1;;
esac
exit 0""")

    result = _detach(env)

    output = result.stdout + result.stderr
    assert result.returncode != 0, output
    assert 'not detached (nothing was published)' in output, output
    assert 'Traceback' not in output, output
    assert _refs(env) == origin
    assert _local_refs(env) == local
    assert _current(env) == 'ho-patch/1-first'
    assert (env['project_dir'] / 'Patches' / '1-first' / 'NOTES.md').exists()
    _assert_clean(env)

    # Run again once accepted: it goes through.
    hook.unlink()
    result = _detach(env)
    assert result.returncode == 0, result.stdout + result.stderr
    assert _origin_sha(env, 'refs/heads/ho-detached/1-first') is not None


def test_the_work_of_the_branch_is_kept_wherever_it_is_run_from(candidate):
    """Attached again, 1-first has a copy on its release, older than its
    branch: detached from there, the copy used to replace the branch's."""
    env = candidate
    run = env['run']
    assert _detach(env).returncode == 0
    run(['git', 'checkout', 'ho-release/0.1.0'])
    attached = run(['half_orm', 'dev', 'release', 'attach-patch', '1-first', '--force'], check=False)
    assert attached.returncode == 0, attached.stdout + attached.stderr
    run(['git', 'checkout', 'ho-patch/1-first'])
    (env['project_dir'] / 'Patches' / '1-first' / 'NOTES.md').write_text('since the attach\n')
    run(['git', 'commit', '-am', 'more notes'])
    run(['git', 'push', 'origin', 'ho-patch/1-first'])
    run(['git', 'checkout', 'ho-release/0.1.0'])

    result = _detach(env, '1-first')

    assert result.returncode == 0, result.stdout + result.stderr
    assert _current(env) == 'ho-release/0.1.0'
    for branch in ('ho-prod', 'ho-release/0.1.0', 'ho-detached/1-first'):
        assert _show(env, branch, 'Patches/detached/1-first/NOTES.md') == 'since the attach\n', branch
        assert _show(env, branch, 'Patches/1-first/NOTES.md') == '', branch
    _assert_clean(env)


def test_nothing_is_written_on_another_patch_branch(candidate):
    env = candidate
    run = env['run']
    run(['git', 'checkout', 'ho-release/0.1.0'])
    _patch(env, '2-second')
    second = _origin_sha(env, 'refs/heads/ho-patch/2-second')
    run(['git', 'checkout', 'ho-patch/2-second'])

    result = _detach(env, '1-first')

    assert result.returncode == 0, result.stdout + result.stderr
    assert _origin_sha(env, 'refs/heads/ho-patch/2-second') == second
    assert _current(env) == 'ho-patch/2-second'
    _assert_clean(env)


def test_a_patch_without_its_directory(candidate):
    "Nothing to move: the release file and the branch follow all the same."
    env, run = candidate, candidate['run']
    run(['git', 'rm', '-rq', 'Patches/1-first'])
    run(['git', 'commit', '-m', 'no directory'])

    result = _detach(env, '1-first')

    assert result.returncode == 0, result.stdout + result.stderr
    assert '1-first' not in _toml(env, '0.1.0')
    assert _origin_sha(env, 'refs/heads/ho-detached/1-first')
    assert _origin_sha(env, 'refs/heads/ho-patch/1-first') is None


def test_attach_a_patch_whose_branch_kept_its_name(candidate):
    "A patch detached before ho-detached/ existed: its branch is ho-patch/<id>."
    env, run = candidate, candidate['run']
    assert _detach(env, '1-first').returncode == 0
    run(['git', 'push', '--no-verify', 'origin',
         'origin/ho-detached/1-first:refs/heads/ho-patch/1-first', ':ho-detached/1-first'])
    run(['git', 'checkout', 'ho-release/0.1.0'])
    run(['git', 'branch', '-D', 'ho-detached/1-first'])
    run(['git', 'fetch', '--prune'])

    result = run(['half_orm', 'dev', 'release', 'attach-patch', '1-first'],
                 input_text='y\n', check=False)

    assert result.returncode == 0, result.stdout + result.stderr
    assert '1-first' in _toml(env, '0.1.0')
    assert _show(env, 'ho-patch/1-first', 'Patches/1-first/NOTES.md') == 'not pushed\n'
