"""
End-to-end tests: a command that changes the origin first brings the local
branches up to date with it, under the lock (#70).

- a release branch behind its origin (another developer pushed to it) is
  fast-forwarded: `patch create` goes on, where it used to refuse;
- a branch of the origin missing locally is created;
- a shared branch with local commits that are not on the origin is refused,
  and nothing is changed (no patch, no lock left on the origin);
- an origin that cannot be reached is a failure, not a warning.
"""

import pytest

from tests.e2e.conftest import run_cmd

pytestmark = pytest.mark.e2e


def _sha(run, ref):
    return run(['git', 'rev-parse', ref]).stdout.strip()


def _other_developer_pushes(env, branch, filename):
    """Another clone of the origin pushes a commit on `branch`."""
    other = env['project_dir'].parent / 'other-developer'
    if not other.exists():
        run_cmd(['git', 'clone', '-q', str(env['git_origin']), str(other)])
    run_cmd(['git', 'fetch', '-q', 'origin'], cwd=other)
    run_cmd(['git', 'checkout', '-q', '-B', branch, f'origin/{branch}'], cwd=other)
    (other / filename).write_text('pushed by another developer\n')
    run_cmd(['git', 'add', filename], cwd=other)
    run_cmd(['git', '-c', 'user.name=other', '-c', 'user.email=other@example.org',
             'commit', '-q', '-m', f'{filename} by another developer'], cwd=other)
    run_cmd(['git', 'push', '-q', 'origin', branch], cwd=other)
    return run_cmd(['git', 'rev-parse', branch], cwd=other).stdout.strip()


@pytest.mark.integration
class TestSyncWithOrigin:

    def test_release_branch_behind_is_brought_up_to_date(self, project_with_release):
        env = project_with_release
        run = env['run']
        run(['git', 'checkout', 'ho-release/0.1.0'])
        pushed = _other_developer_pushes(env, 'ho-release/0.1.0', 'NOTES.txt')
        assert _sha(run, 'ho-release/0.1.0') != pushed

        result = run(['half_orm', 'dev', 'patch', 'create', '1-after-pull'], check=False)

        assert result.returncode == 0, result.stdout + result.stderr
        run(['git', 'fetch', '-q', 'origin'])
        # The release received the other developer's commit, then the patch
        assert run(['git', 'merge-base', '--is-ancestor', pushed, 'ho-release/0.1.0'],
                   check=False).returncode == 0
        assert _sha(run, 'ho-release/0.1.0') == _sha(run, 'origin/ho-release/0.1.0')
        assert run(['git', 'show', 'ho-patch/1-after-pull:NOTES.txt']).stdout == \
            'pushed by another developer\n'

    def test_missing_local_branch_is_created(self, project_with_release):
        env = project_with_release
        run = env['run']
        run(['git', 'checkout', 'ho-release/0.1.0'])
        run(['half_orm', 'dev', 'patch', 'create', '2-theirs'])
        run(['git', 'checkout', 'ho-release/0.1.0'])
        run(['git', 'branch', '-D', 'ho-patch/2-theirs'])

        run(['half_orm', 'dev', 'patch', 'create', '3-mine'])

        assert _sha(run, 'ho-patch/2-theirs') == _sha(run, 'origin/ho-patch/2-theirs')

    def test_shared_branch_ahead_is_refused_and_nothing_changes(self, project_with_release):
        env = project_with_release
        run, project_dir = env['run'], env['project_dir']
        run(['git', 'checkout', 'ho-release/0.1.0'])
        (project_dir / 'LOCAL.txt').write_text('local only\n')
        run(['git', 'add', 'LOCAL.txt'])
        run(['git', 'commit', '-q', '-m', 'local commit', '--no-verify'])
        before = _sha(run, 'ho-release/0.1.0')

        result = run(['half_orm', 'dev', 'patch', 'create', '4-refused'], check=False)

        assert result.returncode != 0
        output = result.stdout + result.stderr
        assert 'ho-release/0.1.0 is ahead of origin/ho-release/0.1.0' in output
        assert 'git branch keep-<branch> <branch>' in output
        assert _sha(run, 'ho-release/0.1.0') == before
        assert 'ho-patch/4-refused' not in run(['git', 'ls-remote', '--heads', 'origin']).stdout
        assert 'lock-' not in run(['git', 'ls-remote', '--tags', 'origin']).stdout

    def test_unreachable_origin_fails(self, project_with_release):
        env = project_with_release
        run = env['run']
        run(['git', 'checkout', 'ho-release/0.1.0'])
        run(['git', 'remote', 'set-url', 'origin', str(env['git_origin']) + '-gone'])

        result = run(['half_orm', 'dev', 'patch', 'create', '5-offline'], check=False)

        assert result.returncode != 0
        assert run(['git', 'branch', '--list', 'ho-patch/5-offline']).stdout == ''
