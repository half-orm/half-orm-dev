"""
End-to-end tests: `patch unstage <id>` puts a staged patch back to
candidates, with the patches staged after it (#97).

0.1.0 with 1-first, 2-second and 3-third staged in turn (each created from
the head of the release, so each holds the ones before), and 4-cand, a
candidate created after them. `patch unstage 2-second`: ho-release/0.1.0
goes back to M(2-second)^1 (#99); 2-second and 3-third are candidates again
(3-third was validated with 2-second); 1-first stays staged. 2-second holds
no patch put back: its branch is ho-patch/2-second as it was; 3-third and
4-cand are rebased without 2-second (and 3-third's own). All of it in one
push. Not once the release has a release candidate.
"""

import pytest

from tests.e2e.conftest import run_cmd
from tests.e2e.test_unstage import _is_ancestor, _origin_has, _origin_sha, _patch, _toml

pytestmark = [pytest.mark.e2e, pytest.mark.integration]


def _git(env, *args):
    return run_cmd(['git', *args], cwd=env['git_origin']).stdout.strip()


def _merge(env, patch_id):
    return _git(env, 'rev-parse', _toml(env, '0.1.0')[patch_id]['merge_commit'])


def _unstage(env, patch_id):
    return env['run'](['half_orm', 'dev', 'patch', 'unstage', patch_id, '--force'],
                      check=False)


@pytest.fixture
def three_staged(project_with_release):
    env = project_with_release
    env['run'](['git', 'fetch', '-q'])
    for patch_id in ('1-first', '2-second', '3-third'):
        _patch(env, patch_id, merge=True)
    _patch(env, '4-cand')
    env['merges'] = {p: _merge(env, p) for p in ('1-first', '2-second', '3-third')}
    env['tips'] = {name: _origin_sha(env, f'refs/heads/{name}') for name in (
        'ho-staged/1-first', 'ho-staged/2-second', 'ho-staged/3-third',
        'ho-patch/4-cand', 'ho-release/0.1.0', 'ho-state')}
    env['run'](['git', 'checkout', 'ho-prod'])
    return env


def test_the_patch_and_the_ones_after_it_go_back_to_candidates(three_staged):
    env = three_staged
    run, merges, tips = env['run'], env['merges'], env['tips']

    result = _unstage(env, '2-second')

    output = result.stdout + result.stderr
    assert result.returncode == 0, output
    assert 'Put back to candidates in 0.1.0: 2-second, 3-third' in output, output
    release = _origin_sha(env, 'refs/heads/ho-release/0.1.0')
    assert release == _git(env, 'rev-parse', f"{merges['2-second']}^1")
    assert _is_ancestor(env, merges['1-first'], release)
    patches = _toml(env, '0.1.0')
    assert patches['1-first']['status'] == 'staged'
    assert patches['2-second'] == {'status': 'candidate'}
    assert patches['3-third'] == {'status': 'candidate'}
    # 1-first stays staged; 2-second holds no patch put back: as it was.
    assert _origin_sha(env, 'refs/heads/ho-staged/1-first') == tips['ho-staged/1-first']
    assert _origin_sha(env, 'refs/heads/ho-staged/2-second') is None
    assert _origin_sha(env, 'refs/heads/ho-patch/2-second') == tips['ho-staged/2-second']
    # 3-third and 4-cand held 2-second: rebased without it, 1-first kept.
    for name, own in (('ho-patch/3-third', 'Patches/3-third/01_table.sql'),
                      ('ho-patch/4-cand', 'Patches/4-cand/01_table.sql')):
        tip = _origin_sha(env, f'refs/heads/{name}')
        assert not _is_ancestor(env, merges['2-second'], tip), name
        assert _is_ancestor(env, merges['1-first'], tip), name
        assert _origin_has(env, tip, own), name
        assert not _origin_has(env, tip, 'Patches/staged/2-second/01_table.sql'), name
    assert not _is_ancestor(env, merges['3-third'], _origin_sha(env, 'refs/heads/ho-patch/4-cand'))
    # One commit on ho-state; the clone is on the patch to rework.
    assert _git(env, 'rev-parse', 'refs/heads/ho-state^') == tips['ho-state']
    assert run(['git', 'branch', '--show-current']).stdout.strip() == 'ho-patch/2-second'
    assert run(['git', 'status', '--porcelain']).stdout.strip() == ''

    # Reworked, it is merged again on top of 1-first.
    merged = run(['half_orm', 'dev', 'patch', 'merge'], input_text='y\n', check=False)
    assert merged.returncode == 0, merged.stdout + merged.stderr
    assert _toml(env, '0.1.0')['2-second']['status'] == 'staged'
    again = _merge(env, '2-second')
    assert _git(env, 'rev-parse', f'{again}^1') == release


def test_the_last_staged_patch_alone(three_staged):
    env = three_staged

    result = _unstage(env, '3-third')

    assert result.returncode == 0, result.stdout + result.stderr
    assert _origin_sha(env, 'refs/heads/ho-release/0.1.0') == \
        _git(env, 'rev-parse', f"{env['merges']['3-third']}^1")
    patches = _toml(env, '0.1.0')
    assert [p for p, info in patches.items() if info['status'] == 'staged'] == \
        ['1-first', '2-second']



def test_the_first_staged_patch_takes_the_others_with_it(three_staged):
    """2-second and 3-third were validated with 1-first: all three go back
    to candidates, and the release is where it was before any staging."""
    env = three_staged

    result = _unstage(env, '1-first')

    output = result.stdout + result.stderr
    assert result.returncode == 0, output
    assert 'Put back to candidates in 0.1.0: 1-first, 2-second, 3-third' in output, output
    assert _origin_sha(env, 'refs/heads/ho-release/0.1.0') == \
        _git(env, 'rev-parse', f"{env['merges']['1-first']}^1")
    assert all(info == {'status': 'candidate'} for info in _toml(env, '0.1.0').values())
    for patch_id in ('1-first', '2-second', '3-third'):
        assert _origin_sha(env, f'refs/heads/ho-staged/{patch_id}') is None
        assert _origin_sha(env, f'refs/heads/ho-patch/{patch_id}') is not None

def test_a_candidate_is_refused(project_with_release):
    env = project_with_release
    _patch(env, '1-first')

    result = _unstage(env, '1-first')

    output = result.stdout + result.stderr
    assert result.returncode != 0, output
    assert 'is not staged' in output, output


def test_refused_at_release_candidate(three_staged):
    env = three_staged
    run = env['run']
    run(['git', 'checkout', 'ho-release/0.1.0'])
    promoted = run(['half_orm', 'dev', 'release', 'promote', 'rc'], check=False)
    assert promoted.returncode == 0, promoted.stdout + promoted.stderr
    state = _origin_sha(env, 'refs/heads/ho-state')
    release = _origin_sha(env, 'refs/heads/ho-release/0.1.0')

    result = _unstage(env, '2-second')

    output = result.stdout + result.stderr
    assert result.returncode != 0, output
    assert 'release candidate' in output, output
    assert _origin_sha(env, 'refs/heads/ho-state') == state
    assert _origin_sha(env, 'refs/heads/ho-release/0.1.0') == release


def test_a_refused_push_publishes_nothing(three_staged):
    env = three_staged
    hook = env['git_origin'] / 'hooks' / 'pre-receive'
    hook.write_text('#!/bin/sh\ngrep -q " refs/heads/ho-state$" && exit 1\nexit 0\n')
    hook.chmod(0o755)

    result = _unstage(env, '2-second')

    output = result.stdout + result.stderr
    assert result.returncode != 0, output
    assert 'nothing was published' in output, output
    assert 'Traceback' not in output, output
    for name, sha in env['tips'].items():
        assert _origin_sha(env, f'refs/heads/{name}') == sha, name
    assert run_cmd(['git', 'status', '--porcelain'],
                   cwd=env['project_dir'] / '.hop').stdout.strip() == ''
