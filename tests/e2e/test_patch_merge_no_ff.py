"""
End-to-end tests: `patch merge` always makes a merge commit (#99).

Each staging is one merge commit M(P) on the first-parent line of the
release branch, the patch's commits on its second parent, even where git
could fast-forward; M(P) is the merge_commit of the release file. The
un-staging takes the release back to M(first)^1, and still finds where a
release was for a patch staged by a fast-forward before #99.
"""

import tomllib

import pytest

from tests.e2e.conftest import run_cmd
from tests.e2e.test_unstage import _force_unstage, _origin_sha, _patch, _toml

pytestmark = [pytest.mark.e2e, pytest.mark.integration]


def _git(env, *args):
    return run_cmd(['git', *args], cwd=env['git_origin']).stdout.strip()


def _parents(env, commit):
    return _git(env, 'rev-list', '--parents', '-n', '1', commit).split()[1:]


def _merge_commit(env, patch_id):
    return _git(env, 'rev-parse', _toml(env, '0.1.0')[patch_id]['merge_commit'])


def _base(env):
    env['run'](['git', 'fetch', '-q'])
    return _origin_sha(env, 'refs/heads/ho-release/0.1.0')


def test_a_patch_that_could_fast_forward_is_merged(project_with_release):
    """1-first starts from the head of the release: git could fast-forward."""
    env = project_with_release
    base = _base(env)

    _patch(env, '1-first', merge=True)

    merge = _merge_commit(env, '1-first')
    assert _parents(env, merge) == [base, _origin_sha(env, 'refs/heads/ho-staged/1-first')]
    first_parent = _git(env, 'rev-list', '--first-parent',
                        f'{base}..refs/heads/ho-release/0.1.0').split()
    assert merge in first_parent


def test_the_first_parent_line_has_one_merge_per_staged_patch(project_with_release):
    env = project_with_release
    base = _base(env)
    _patch(env, '1-first', merge=True)
    _patch(env, '2-second', merge=True)

    line = _git(env, 'log', '--first-parent', '--format=%H %P%x09%s',
                f'{base}..refs/heads/ho-release/0.1.0').splitlines()

    merges = [entry.split()[0] for entry in line if len(entry.split('\t')[0].split()) == 3]
    assert merges == [_merge_commit(env, '2-second'), _merge_commit(env, '1-first')]
    others = [entry.split('\t', 1)[1] for entry in line
              if len(entry.split('\t')[0].split()) != 3]
    assert all(subject.startswith('[HOP]') for subject in others), others


def test_unstaging_goes_back_before_the_first_merge(project_with_release):
    env = project_with_release
    base = _base(env)
    _patch(env, '1-first', merge=True)
    _patch(env, '2-second', merge=True)
    env['run'](['git', 'checkout', 'ho-prod'])

    result = _force_unstage(env)

    assert result.returncode == 0, result.stdout + result.stderr
    assert _origin_sha(env, 'refs/heads/ho-release/0.1.0') == base
    patches = _toml(env, '0.1.0')
    assert patches['1-first'] == {'status': 'candidate'}
    assert patches['2-second'] == {'status': 'candidate'}


def test_unstaging_a_release_with_a_patch_staged_by_a_fast_forward(project_with_release):
    """1-first staged before #99 (built by hand: its commits on the release
    line, its merge_commit its own last commit), 2-second merged since."""
    env = project_with_release
    run, project_dir = env['run'], env['project_dir']
    base = _base(env)
    _patch(env, '1-first', merge=True)
    tip = _origin_sha(env, 'refs/heads/ho-staged/1-first')
    staged_move = _origin_sha(env, 'refs/heads/ho-release/0.1.0')
    assert _parents(env, staged_move) == [_merge_commit(env, '1-first')]
    # The release as a fast-forward left it: the patch's commits, then the
    # move to Patches/staged/.
    run(['git', 'checkout', '-q', '-B', 'ho-release/0.1.0', tip])
    run(['git', 'cherry-pick', '--allow-empty', staged_move])
    run(['git', 'push', '-q', '-f', 'origin', 'ho-release/0.1.0'])
    toml_path = project_dir / '.hop' / 'releases' / '0.1.0-patches.toml'
    text = toml_path.read_text()
    toml_path.write_text(text.replace(
        tomllib.loads(text)['patches']['1-first']['merge_commit'], tip[:8]))
    hop = project_dir / '.hop'
    run_cmd(['git', 'commit', '-q', '--no-verify', '-am', 'fast-forward of 1-first'], cwd=hop)
    run_cmd(['git', 'push', '-q', 'origin', 'HEAD:ho-state'], cwd=hop)
    _patch(env, '2-second', merge=True)
    assert len(_parents(env, _merge_commit(env, '2-second'))) == 2
    run(['git', 'checkout', 'ho-prod'])

    result = _force_unstage(env)

    assert result.returncode == 0, result.stdout + result.stderr
    assert _origin_sha(env, 'refs/heads/ho-release/0.1.0') == base
    patches = _toml(env, '0.1.0')
    assert patches['1-first'] == {'status': 'candidate'}
    assert patches['2-second'] == {'status': 'candidate'}
