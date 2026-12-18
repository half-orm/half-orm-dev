"""
End-to-end tests: promoting a release merges ho-prod into the releases still
in preparation (#72).

- after `release promote prod` of 0.0.1, ho-release/0.1.0 contains ho-prod,
  locally and on origin, with the hand-written code of 0.0.1, and its
  generated code is regenerated (a `patch apply` on it changes nothing);
- a conflict in hand-written code stops the promotion before anything is
  pushed.

Since #97 no patch is merged into 0.1.0 while 0.0.1 is in preparation:
ho-release/0.1.0 only gets code from ho-prod, and a conflict can no longer
be produced with half_orm dev. A repository can still be in that state
from before #97: the conflict test builds it with a commit made by hand on
ho-release/0.1.0.
"""

import pytest

pytestmark = pytest.mark.e2e


def _sha(run, ref):
    return run(['git', 'rev-parse', ref]).stdout.strip()


def _merged_patch(env, release, patch_id, sql, code=None):
    """A patch of `release`, with `code` ({path: text}) written by hand, merged."""
    run, project_dir = env['run'], env['project_dir']
    run(['git', 'checkout', f'ho-release/{release}'])
    run(['half_orm', 'dev', 'patch', 'create', patch_id])
    (project_dir / 'Patches' / patch_id / '01.sql').write_text(sql)
    run(['half_orm', 'dev', 'patch', 'apply'])
    for path, text in (code or {}).items():
        (project_dir / path).write_text(text)
    run(['git', 'add', '-A'])
    run(['git', 'commit', '-q', '-m', patch_id])
    result = run(['half_orm', 'dev', 'patch', 'merge'], input_text='y\n', check=False)
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.fixture
def two_releases(initialized_project):
    env = initialized_project
    run = env['run']
    run(['git', 'checkout', 'ho-prod'])
    run(['half_orm', 'dev', 'release', 'create', 'patch'])
    run(['half_orm', 'dev', 'release', 'create', 'minor'])
    env['package'] = env['db_name']
    return env


@pytest.mark.integration
class TestPromoteMergesIntoReleases:

    def test_release_in_preparation_receives_production(self, two_releases):
        env = two_releases
        run, package = env['run'], env['package']
        helper = f'{package}/fix_helper.py'
        _merged_patch(env, '0.0.1', '1-fix', 'CREATE TABLE public.fix (id INT PRIMARY KEY);',
                      {helper: '# written by hand\n'})

        run(['git', 'checkout', 'ho-release/0.0.1'])
        result = run(['half_orm', 'dev', 'release', 'promote', 'prod'], input_text='y\n')

        assert 'Merged production 0.0.1 into ho-release/0.1.0' in result.stdout
        run(['git', 'fetch', '-q', 'origin'])
        for ref in ('ho-release/0.1.0', 'origin/ho-release/0.1.0'):
            assert run(['git', 'merge-base', '--is-ancestor', 'ho-prod', ref],
                       check=False).returncode == 0, ref
            assert run(['git', 'show', f'{ref}:{helper}']).stdout == '# written by hand\n'
        # The generated code of 0.1.0 is the one its patches generate on 0.0.1
        run(['git', 'checkout', 'ho-release/0.1.0'])
        run(['half_orm', 'dev', 'patch', 'create', '3-next'])
        run(['half_orm', 'dev', 'patch', 'apply'])
        assert run(['git', 'status', '--porcelain']).stdout == ''

    def test_conflict_in_written_code_pushes_nothing(self, two_releases):
        env = two_releases
        run, package = env['run'], env['package']
        shared = f'{package}/shared.py'
        # 0.1.0 and 0.0.1 write the same file differently. 0.1.0 by hand: no
        # merge into it while 0.0.1 is in preparation (#97), the state of a
        # repository from before #97.
        run(['git', 'checkout', 'ho-release/0.1.0'])
        (env['project_dir'] / shared).write_text('VALUE = "minor"\n')
        run(['git', 'add', shared])
        run(['git', 'commit', '-q', '--no-verify', '-m', 'written on 0.1.0 before #97'])
        run(['git', 'push', '-q', '--no-verify', 'origin', 'ho-release/0.1.0'])
        _merged_patch(env, '0.0.1', '5-theirs', 'SELECT 1;', {shared: 'VALUE = "patch"\n'})
        run(['git', 'fetch', '-q', 'origin'])
        before = {b: _sha(run, f'origin/{b}') for b in ('ho-prod', 'ho-release/0.1.0')}

        run(['git', 'checkout', 'ho-release/0.0.1'])
        result = run(['half_orm', 'dev', 'release', 'promote', 'prod'],
                     input_text='y\n', check=False)

        assert result.returncode != 0
        output = result.stdout + result.stderr
        assert 'conflicts with ho-release/0.1.0' in output
        assert shared in output
        assert 'git merge ho-release/0.0.1' in output
        run(['git', 'fetch', '-q', 'origin'])
        for branch, sha in before.items():
            assert _sha(run, f'origin/{branch}') == sha, branch
            assert _sha(run, branch) == sha, branch
        assert 'v0.0.1' not in run(['git', 'ls-remote', '--tags', 'origin']).stdout


@pytest.mark.integration
class TestPromoteHotfixMergesIntoReleases:

    def test_release_in_preparation_receives_the_hotfix(self, initialized_project):
        env = initialized_project
        run, package = env['run'], env['db_name']
        run(['git', 'checkout', 'ho-prod'])
        run(['half_orm', 'dev', 'release', 'create', 'minor'])
        _merged_patch(env, '0.1.0', '1-initial', 'CREATE TABLE public.initial (id INT);')
        run(['git', 'checkout', 'ho-release/0.1.0'])
        run(['half_orm', 'dev', 'release', 'promote', 'prod'])
        run(['git', 'checkout', 'ho-prod'])
        run(['half_orm', 'dev', 'release', 'create', 'minor'])
        # The hotfix of 0.1.0, while 0.2.0 is in preparation
        run(['git', 'checkout', 'ho-prod'])
        run(['half_orm', 'dev', 'release', 'hotfix'])
        _merged_patch(env, '0.1.0', '2-hotfix', 'SELECT 1;',
                      {f'{package}/hotfix_helper.py': '# the fix\n'})

        run(['git', 'checkout', 'ho-release/0.1.0'])
        result = run(['half_orm', 'dev', 'release', 'promote', 'hotfix'])

        assert 'Merged hotfix 0.1.0.post1 into ho-release/0.2.0' in result.stdout
        run(['git', 'fetch', '-q', 'origin'])
        for ref in ('ho-release/0.2.0', 'origin/ho-release/0.2.0'):
            assert run(['git', 'merge-base', '--is-ancestor', 'ho-prod', ref],
                       check=False).returncode == 0, ref
            assert run(['git', 'show', f'{ref}:{package}/hotfix_helper.py']).stdout == '# the fix\n'
