"""
End-to-end tests: `release create` publishes in one atomic push (#87, #92).

The release branch (ho-prod as it is) and the commit of ho-state, which
holds the new release file, reach the origin together, or nothing does:

- a developer pushes on their patch branch while the command runs: since
  2.1 the command does not touch patch branches, so it goes through, and
  the patch branch gets no commit from it;
- someone publishes ho-state while the command runs (a `patch create` on
  another release, which takes another lock): the lease on ho-state
  refuses the whole push, nothing is published, .hop/ is back to the
  origin; run again, the command goes through on top of the other change.

A release branch that appears on the origin in between (lease "must not
exist") is covered by tests/hgit/test_git_transaction.py.
"""

import pytest

from tests.e2e.conftest import run_cmd

pytestmark = [pytest.mark.e2e, pytest.mark.integration]


def _sha(run, ref):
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


def _in_between(env, script):
    """A pre-push hook that runs script once, just before the push of
    `release create` (hop reinstalls its hooks in .git/hooks at each
    command: this one lives in a directory of its own)."""
    project_dir = env['project_dir']
    hooks = project_dir.parent / 'test-hooks'
    hooks.mkdir(exist_ok=True)
    marker = project_dir.parent / 'pushed-in-between'
    hook = hooks / 'pre-push'
    hook.write_text(f"""#!/bin/sh
if grep -q 'refs/heads/ho-release/0.0.1' && [ ! -f '{marker}' ]; then
    touch '{marker}'
    {script}
fi
exit 0
""")
    hook.chmod(0o755)
    env['run'](['git', 'config', 'core.hooksPath', str(hooks)])
    return marker


def test_a_push_on_a_patch_branch_does_not_stop_it(project_with_release):
    env = project_with_release
    run = env['run']
    run(['git', 'checkout', 'ho-release/0.1.0'])
    run(['half_orm', 'dev', 'patch', 'create', '1-first'])
    other = _other_clone(env)
    marker = _in_between(env, f"""cd '{other}' && git fetch -q && git checkout -q -B ho-patch/1-first origin/ho-patch/1-first \\
      && echo work > WORK.txt && git add WORK.txt && git commit -q -m 'work in between' \\
      && git push -q origin ho-patch/1-first""")
    run(['git', 'checkout', 'ho-prod'])
    prod = _origin_sha(env, 'ho-prod')

    run(['half_orm', 'dev', 'release', 'create', 'patch'])

    assert marker.exists()
    assert _origin_sha(env, 'ho-release/0.0.1') == prod
    assert _origin_sha(env, 'ho-prod') == prod
    patch = _origin_sha(env, 'ho-patch/1-first')
    assert run_cmd(['git', 'log', '-1', '--format=%s', patch], cwd=env['git_origin']).stdout.strip() == 'work in between'
    assert run(['git', 'show', 'origin/ho-state:releases/0.0.1-patches.toml']).returncode == 0
    assert (env['project_dir'] / '.hop' / 'releases' / '0.0.1-patches.toml').exists()


def test_ho_state_published_in_between_publishes_nothing(project_with_release):
    env = project_with_release
    run = env['run']
    project_dir = env['project_dir']
    other = _other_clone(env)
    marker = _in_between(env, f"""cd '{other}' && git fetch -q && git checkout -q -B ho-state origin/ho-state \\
      && echo note > NOTE.txt && git add NOTE.txt && git commit -q -m 'state in between' \\
      && git push -q origin ho-state""")
    run(['git', 'checkout', 'ho-prod'])
    state_before = _origin_sha(env, 'ho-state')

    refused = run(['half_orm', 'dev', 'release', 'create', 'patch'], check=False)

    output = refused.stdout + refused.stderr
    assert refused.returncode != 0, output
    assert 'nothing was published' in output, output
    assert marker.exists()
    assert _origin_sha(env, 'ho-release/0.0.1') is None
    assert _sha(run, 'ho-release/0.0.1') is None
    assert _origin_sha(env, 'ho-state') != state_before  # the other developer's
    assert not (project_dir / '.hop' / 'releases' / '0.0.1-patches.toml').exists()
    assert run(['git', 'status', '--porcelain']).stdout.strip() == ''
    assert run_cmd(['git', 'status', '--porcelain'], cwd=project_dir / '.hop').stdout.strip() == ''
    assert run(['git', 'ls-remote', '--tags', 'origin', 'lock-*']).stdout.strip() == ''

    # Run again: it starts from the new state of the origin.
    run(['git', 'config', '--unset', 'core.hooksPath'])
    run(['half_orm', 'dev', 'release', 'create', 'patch'])

    assert run(['git', 'symbolic-ref', '--short', 'HEAD']).stdout.strip() == 'ho-release/0.0.1'
    assert _origin_sha(env, 'ho-release/0.0.1') == _origin_sha(env, 'ho-prod')
    log = run(['git', 'log', '--format=%s', '-2', 'origin/ho-state']).stdout.split('\n')
    assert log[:2] == ['release create 0.0.1', 'state in between']
    assert (project_dir / '.hop' / 'NOTE.txt').exists()
    assert (project_dir / '.hop' / 'releases' / '0.0.1-patches.toml').exists()
