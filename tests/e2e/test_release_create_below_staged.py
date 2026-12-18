"""
End-to-end tests: nothing reaches production below a staged patch (#97).

A staged patch is validated on top of the releases below it, as they are
at its merge. Two rules keep it so:

- no merge into a release while a lower one is in preparation, even an
  empty one: it could take merges under the staged patch;
- no release opened below a release that has staged patches: `release
  create` of a lower level, and `release hotfix` (the production version
  reopened is below every release in preparation). `--force-unstage` puts
  them back to candidates (tests/e2e/test_unstage.py; here with a
  hotfix). Below a release with a release candidate: see
  tests/e2e/test_release_candidate_rule.py (#98).
"""

import tomllib

import pytest

from tests.e2e.conftest import run_cmd

pytestmark = [pytest.mark.e2e, pytest.mark.integration]


def _origin_sha(env, ref):
    result = run_cmd(['git', 'rev-parse', '--verify', '--quiet', ref],
                     cwd=env['git_origin'], check=False)
    return result.stdout.strip() or None


def _patch(env, release, patch_id, merge=True):
    """Create patch_id in release, with a table, and merge it if asked.
    Returns the result of the merge."""
    run = env['run']
    run(['git', 'checkout', f'ho-release/{release}'])
    run(['half_orm', 'dev', 'patch', 'create', patch_id])
    (env['project_dir'] / 'Patches' / patch_id / '01_table.sql').write_text(
        f'CREATE TABLE t_{patch_id.split("-")[0]} (id SERIAL PRIMARY KEY);')
    run(['half_orm', 'dev', 'patch', 'apply'])
    run(['git', 'add', '-A'])
    run(['git', 'commit', '-q', '-m', patch_id])
    if merge:
        return _merge(env)
    return None


def _merge(env):
    return env['run'](['half_orm', 'dev', 'patch', 'merge'], input_text='y\n', check=False)


def _output(result):
    return result.stdout + result.stderr


def _refused(result, *expected):
    output = _output(result)
    assert result.returncode != 0, output
    for text in expected:
        assert text in output, output


def _assert_nothing_opened(env, version):
    run = env['run']
    assert _origin_sha(env, f'refs/heads/ho-release/{version}') is None
    assert run(['git', 'rev-parse', '--verify', '--quiet', f'ho-release/{version}'],
               check=False).returncode != 0
    assert not (env['project_dir'] / '.hop' / 'releases' / f'{version}-patches.toml').exists()


@pytest.fixture
def staged_in_minor(project_with_release):
    """0.1.0 in preparation, with 1-feat staged."""
    env = project_with_release
    assert _patch(env, '0.1.0', '1-feat').returncode == 0
    env['run'](['git', 'checkout', 'ho-prod'])
    env['state_before'] = _origin_sha(env, 'refs/heads/ho-state')
    return env


def test_release_create_refused_below_a_staged_patch(staged_in_minor):
    env = staged_in_minor

    refused = env['run'](['half_orm', 'dev', 'release', 'create', 'patch'], check=False)

    _refused(refused, 'Release 0.0.1 cannot be opened', '0.1.0: 1-feat',
             'half_orm dev release create patch --force-unstage')
    _assert_nothing_opened(env, '0.0.1')
    assert _origin_sha(env, 'refs/heads/ho-state') == env['state_before']


def test_refused_even_with_force_unstage_at_release_candidate(staged_in_minor):
    env = staged_in_minor
    run = env['run']
    run(['git', 'checkout', 'ho-release/0.1.0'])
    run(['half_orm', 'dev', 'release', 'promote', 'rc'])
    run(['git', 'checkout', 'ho-prod'])

    refused = run(['half_orm', 'dev', 'release', 'create', 'patch', '--force-unstage'],
                  check=False)

    _refused(refused, '0.1.0 has a release candidate', 'no release can be opened below it')
    _assert_nothing_opened(env, '0.0.1')


def test_an_empty_lower_release_blocks_merges_until_promoted(project_with_release):
    """0.0.1 created empty: no merge into 0.1.0 until 0.0.1 is in
    production (before #97 it was allowed, and 0.0.1 could then take
    merges under the staged patch)."""
    env = project_with_release
    run = env['run']
    run(['git', 'checkout', 'ho-prod'])
    run(['half_orm', 'dev', 'release', 'create', 'patch'])

    refused = _patch(env, '0.1.0', '1-feat')

    _refused(refused, 'Cannot merge patch in release 0.1.0',
             'lower release(s) in preparation: 0.0.1', 'Promote 0.0.1')
    toml = run(['git', 'show', 'origin/ho-state:releases/0.1.0-patches.toml']).stdout
    assert 'staged' not in toml

    # The empty 0.0.1 can be promoted: then the merge goes through.
    run(['git', 'checkout', 'ho-release/0.0.1'])
    run(['half_orm', 'dev', 'release', 'promote', 'prod'])
    run(['git', 'checkout', 'ho-patch/1-feat'])
    merged = _merge(env)

    assert merged.returncode == 0, _output(merged)
    toml = run(['git', 'show', 'origin/ho-state:releases/0.1.0-patches.toml']).stdout
    assert 'staged' in toml


def test_a_hotfix_is_refused_below_a_staged_patch(initialized_project):
    """0.1.0 in production, 0.2.0 in preparation with a staged patch: the
    hotfix of 0.1.0 would reach production before it."""
    env = initialized_project
    run = env['run']
    run(['git', 'checkout', 'ho-prod'])
    run(['half_orm', 'dev', 'release', 'create', 'minor'])
    assert _patch(env, '0.1.0', '1-initial').returncode == 0
    run(['git', 'checkout', 'ho-release/0.1.0'])
    run(['half_orm', 'dev', 'release', 'promote', 'prod'])
    run(['git', 'checkout', 'ho-prod'])
    run(['half_orm', 'dev', 'release', 'create', 'minor'])
    assert _patch(env, '0.2.0', '2-next').returncode == 0
    run(['git', 'checkout', 'ho-prod'])

    refused = run(['half_orm', 'dev', 'release', 'hotfix'], check=False)

    _refused(refused, 'Release 0.1.0 cannot be opened', '0.2.0: 2-next',
             'half_orm dev release hotfix --force-unstage')
    assert not (env['project_dir'] / '.hop' / 'releases' / '0.1.0-patches.toml').exists()

    # With --force-unstage, 2-next goes back to candidates, in the same
    # push as the reopening of 0.1.0.
    staged = _origin_sha(env, 'refs/heads/ho-staged/2-next')
    state = _origin_sha(env, 'refs/heads/ho-state')

    result = run(['half_orm', 'dev', 'release', 'hotfix', '--force-unstage'], check=False)

    assert result.returncode == 0, _output(result)
    assert 'Put back to candidates in 0.2.0: 2-next' in _output(result)
    assert _origin_sha(env, 'refs/heads/ho-release/0.1.0') is not None
    assert _origin_sha(env, 'refs/heads/ho-staged/2-next') is None
    assert _origin_sha(env, 'refs/heads/ho-patch/2-next') == staged
    # One commit on ho-state for all of it.
    assert run_cmd(['git', 'rev-parse', 'ho-state^'], cwd=env['git_origin']).stdout.strip() == state
    text = run(['git', 'show', 'origin/ho-state:releases/0.2.0-patches.toml']).stdout
    assert tomllib.loads(text)['patches']['2-next'] == {'status': 'candidate'}
    assert run(['git', 'symbolic-ref', '--short', 'HEAD']).stdout.strip() == 'ho-release/0.1.0'
    assert run(['git', 'status', '--porcelain']).stdout.strip() == ''
