"""
End-to-end tests: a release candidate fixes the next production (#98).

Once X.Y.Z-rc1 is published, the next productions are X.Y.Z-rcN, then X.Y.Z:

- no release is opened below it (`release create` of a lower level), even
  with --force-unstage;
- a hotfix of the current production is the exception: it goes through,
  and the staged patches of X.Y.Z stay as they are (fix forward);
- X.Y.Z reaches production as its last RC: `release promote prod` is
  refused if a patch was staged since, or if its last RC does not hold the
  current production (a hotfix since): `release promote rc` first.
"""

import tomllib

import pytest

from tests.e2e.conftest import run_cmd

pytestmark = [pytest.mark.e2e, pytest.mark.integration]


def _origin_sha(env, ref):
    result = run_cmd(['git', 'rev-parse', '--verify', '--quiet', ref],
                     cwd=env['git_origin'], check=False)
    return result.stdout.strip() or None


def _output(result):
    return result.stdout + result.stderr


def _merged_patch(env, release, patch_id):
    run, project_dir = env['run'], env['project_dir']
    run(['git', 'checkout', f'ho-release/{release}'])
    run(['half_orm', 'dev', 'patch', 'create', patch_id])
    (project_dir / 'Patches' / patch_id / '01.sql').write_text(
        f'CREATE TABLE public.t_{patch_id.split("-")[0]} (id INT);')
    run(['half_orm', 'dev', 'patch', 'apply'])
    run(['git', 'add', '-A'])
    run(['git', 'commit', '-q', '-m', patch_id])
    result = run(['half_orm', 'dev', 'patch', 'merge'], input_text='y\n', check=False)
    assert result.returncode == 0, _output(result)


def _promote(env, release, target):
    env['run'](['git', 'checkout', f'ho-release/{release}'])
    return env['run'](['half_orm', 'dev', 'release', 'promote', target], check=False)


def _toml(env, version):
    text = env['run'](['git', 'show', f'origin/ho-state:releases/{version}-patches.toml']).stdout
    return tomllib.loads(text)['patches']


@pytest.fixture
def rc_above_production(initialized_project):
    """0.1.0 in production; 0.2.0 with 2-next staged, published as 0.2.0-rc1."""
    env = initialized_project
    run = env['run']
    run(['git', 'checkout', 'ho-prod'])
    run(['half_orm', 'dev', 'release', 'create', 'minor'])
    _merged_patch(env, '0.1.0', '1-initial')
    assert _promote(env, '0.1.0', 'prod').returncode == 0
    run(['git', 'checkout', 'ho-prod'])
    run(['half_orm', 'dev', 'release', 'create', 'minor'])
    _merged_patch(env, '0.2.0', '2-next')
    result = _promote(env, '0.2.0', 'rc')
    assert result.returncode == 0, _output(result)
    run(['git', 'checkout', 'ho-prod'])
    return env


@pytest.mark.parametrize('flags', [[], ['--force-unstage']])
def test_no_release_is_opened_below_a_release_candidate(rc_above_production, flags):
    env = rc_above_production
    state = _origin_sha(env, 'refs/heads/ho-state')

    result = env['run'](['half_orm', 'dev', 'release', 'create', 'patch', *flags], check=False)

    output = _output(result)
    assert result.returncode != 0, output
    assert '0.2.0 has a release candidate' in output, output
    assert 'no release can be opened below it' in output, output
    assert _origin_sha(env, 'refs/heads/ho-release/0.1.1') is None
    assert _origin_sha(env, 'refs/heads/ho-state') == state


def test_a_hotfix_goes_through_and_the_release_candidate_needs_a_new_one(rc_above_production):
    env = rc_above_production
    run = env['run']
    staged = _origin_sha(env, 'refs/heads/ho-staged/2-next')

    reopened = run(['half_orm', 'dev', 'release', 'hotfix'], check=False)

    assert reopened.returncode == 0, _output(reopened)
    assert _toml(env, '0.2.0')['2-next']['status'] == 'staged'
    assert _origin_sha(env, 'refs/heads/ho-staged/2-next') == staged
    _merged_patch(env, '0.1.0', '3-fix')
    promoted = _promote(env, '0.1.0', 'hotfix')
    assert promoted.returncode == 0, _output(promoted)
    run(['git', 'fetch', '-q'])
    assert run_cmd(['git', 'merge-base', '--is-ancestor', 'refs/heads/ho-prod',
                    'refs/heads/ho-release/0.2.0'],
                   cwd=env['git_origin'], check=False).returncode == 0

    # 0.2.0-rc1 does not hold the hotfix: not to production as it is.
    refused = _promote(env, '0.2.0', 'prod')

    output = _output(refused)
    assert refused.returncode != 0, output
    assert 'production 0.1.0.post1, which v0.2.0-rc1 does not hold' in output, output
    assert 'half_orm dev release promote rc' in output, output
    assert _origin_sha(env, 'refs/tags/v0.2.0') is None

    assert _promote(env, '0.2.0', 'rc').returncode == 0
    result = _promote(env, '0.2.0', 'prod')
    assert result.returncode == 0, _output(result)
    assert _origin_sha(env, 'refs/tags/v0.2.0') is not None


def test_a_patch_staged_after_the_release_candidate_needs_a_new_one(rc_above_production):
    env = rc_above_production
    _merged_patch(env, '0.2.0', '3-after')

    refused = _promote(env, '0.2.0', 'prod')

    output = _output(refused)
    assert refused.returncode != 0, output
    assert 'patches staged since: 3-after' in output, output
    assert _origin_sha(env, 'refs/tags/v0.2.0') is None

    assert _promote(env, '0.2.0', 'rc').returncode == 0
    result = _promote(env, '0.2.0', 'prod')
    assert result.returncode == 0, _output(result)


def test_the_last_release_candidate_goes_to_production(rc_above_production):
    env = rc_above_production

    result = _promote(env, '0.2.0', 'prod')

    assert result.returncode == 0, _output(result)
    assert _origin_sha(env, 'refs/tags/v0.2.0') is not None
