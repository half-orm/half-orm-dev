"""
End-to-end tests: `release create` publishes in one atomic push (#87).

ho-prod with the new release file, the release branch, and the .hop/ sync
of every active branch reach the origin together, or nothing does:

- a developer pushes on their patch branch while the command runs (the
  patch branch takes no lock): the lease on that branch refuses the whole
  push, nothing is published, nothing changed locally; run again, the
  command goes through and the patch branch keeps the developer's commit.

A release branch that appears on the origin in between (lease "must not
exist") is covered by tests/hgit/test_git_transaction.py.
"""

import pytest

from tests.e2e.conftest import run_cmd

pytestmark = [pytest.mark.e2e, pytest.mark.integration]


def _sha(run, ref, check=True):
    result = run(['git', 'rev-parse', '--verify', '--quiet', ref], check=False)
    return result.stdout.strip() or None


def _origin_sha(env, branch):
    result = run_cmd(['git', 'rev-parse', '--verify', '--quiet', f'refs/heads/{branch}'],
                     cwd=env['git_origin'], check=False)
    return result.stdout.strip() or None


def _other_clone(env):
    other = env['project_dir'].parent / 'other-developer'
    if not other.exists():
        run_cmd(['git', 'clone', '-q', str(env['git_origin']), str(other)])
        run_cmd(['git', 'config', 'user.name', 'other'], cwd=other)
        run_cmd(['git', 'config', 'user.email', 'other@example.org'], cwd=other)
    return other


def test_a_push_in_between_publishes_nothing(project_with_release):
    env = project_with_release
    run = env['run']
    project_dir = env['project_dir']
    run(['git', 'checkout', 'ho-release/0.1.0'])
    run(['half_orm', 'dev', 'patch', 'create', '1-first'])
    other = _other_clone(env)
    run_cmd(['git', 'fetch', '-q'], cwd=other)

    # While `release create` runs, just before its push, the other developer
    # pushes a commit on ho-patch/1-first (the pre-push hook of this clone
    # stands for "in between"; it acts once).
    # (hop reinstalls its hooks in .git/hooks at each command: this one
    # lives in a directory of its own.)
    hooks = project_dir.parent / 'test-hooks'
    hooks.mkdir()
    hook = hooks / 'pre-push'
    marker = project_dir.parent / 'pushed-in-between'
    hook.write_text(f"""#!/bin/sh
if grep -q 'refs/heads/ho-release/0.0.1' && [ ! -f '{marker}' ]; then
    touch '{marker}'
    cd '{other}' && git checkout -q -B ho-patch/1-first origin/ho-patch/1-first \\
      && echo work > WORK.txt && git add WORK.txt && git commit -q -m 'work in between' \\
      && git push -q origin ho-patch/1-first
fi
exit 0
""")
    hook.chmod(0o755)
    run(['git', 'config', 'core.hooksPath', str(hooks)])
    run(['git', 'checkout', 'ho-prod'])
    before = {b: _origin_sha(env, b) for b in ('ho-prod', 'ho-release/0.1.0')}
    local_before = {b: _sha(run, b) for b in ('ho-prod', 'ho-release/0.1.0', 'ho-patch/1-first')}

    refused = run(['half_orm', 'dev', 'release', 'create', 'patch'], check=False)

    output = refused.stdout + refused.stderr
    assert refused.returncode != 0, output
    assert 'nothing was published' in output, output
    assert 'ho-patch/1-first' in output, output
    assert marker.exists()
    assert {b: _origin_sha(env, b) for b in before} == before
    assert _origin_sha(env, 'ho-release/0.0.1') is None
    assert {b: _sha(run, b) for b in local_before} == local_before
    assert _sha(run, 'ho-release/0.0.1') is None
    assert run(['git', 'status', '--porcelain']).stdout.strip() == ''
    assert run(['git', 'ls-remote', '--tags', 'origin', 'lock-*']).stdout.strip() == ''

    # Run again: it starts from the new state of the origin.
    run(['git', 'config', '--unset', 'core.hooksPath'])
    run(['half_orm', 'dev', 'release', 'create', 'patch'])

    assert run(['git', 'symbolic-ref', '--short', 'HEAD']).stdout.strip() == 'ho-release/0.0.1'
    prod = _origin_sha(env, 'ho-prod')
    assert _origin_sha(env, 'ho-release/0.0.1') == prod
    assert run(['git', 'show', f'{prod}:.hop/releases/0.0.1-patches.toml']).returncode == 0
    patch = _origin_sha(env, 'ho-patch/1-first')
    assert run(['git', 'show', f'{patch}:WORK.txt']).stdout == 'work\n'
    assert run(['git', 'show', f'{patch}:.hop/releases/0.0.1-patches.toml']).returncode == 0
    for branch in ('ho-prod', 'ho-release/0.0.1', 'ho-release/0.1.0'):
        assert _sha(run, branch) == _origin_sha(env, branch)
    assert run(['git', 'status', '--porcelain']).stdout.strip() == ''

