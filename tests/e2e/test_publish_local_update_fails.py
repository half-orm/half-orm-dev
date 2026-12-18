"""
End-to-end tests: the clone cannot follow a push the origin accepted.

The push of a command is its commit point: after it, the command is done.
If the local update that follows fails (here: a local ref locked, made by a
pre-push hook), nothing is rolled back -- the origin has everything -- the
command warns and ends normally, and the next command brings the clone up
to date. Before, the failure was taken for a refusal: the command rolled
back locally what the origin had, and said nothing was published.
"""

import pytest

from tests.e2e.conftest import run_cmd

pytestmark = [pytest.mark.e2e, pytest.mark.integration]


def _sha(run, ref):
    result = run(['git', 'rev-parse', '--verify', '--quiet', ref], check=False)
    return result.stdout.strip() or None


def _origin_sha(env, ref):
    result = run_cmd(['git', 'rev-parse', '--verify', '--quiet', ref],
                     cwd=env['git_origin'], check=False)
    return result.stdout.strip() or None


def _lock_at_push(env, branch):
    """A pre-push hook that, at the first push of ho-state, locks the local
    ref of branch: the push goes through, the local update after it fails."""
    project_dir = env['project_dir']
    hooks = project_dir.parent / 'test-hooks'
    hooks.mkdir(exist_ok=True)
    lock = project_dir / '.git' / 'refs' / 'heads' / f'{branch}.lock'
    marker = project_dir.parent / 'locked-at-push'
    hook = hooks / 'pre-push'
    hook.write_text(f"""#!/bin/sh
if grep -q 'refs/heads/ho-state ' && [ ! -f '{marker}' ]; then
    touch '{marker}'
    mkdir -p '{lock.parent}' && touch '{lock}'
fi
exit 0
""")
    hook.chmod(0o755)
    env['run'](['git', 'config', 'core.hooksPath', str(hooks)])
    return lock


def _unlock(env, lock):
    lock.unlink()
    env['run'](['git', 'config', '--unset', 'core.hooksPath'])


def _assert_warned(result):
    output = result.stdout + result.stderr
    assert result.returncode == 0, output
    assert 'Published on the origin, but this clone could not follow' in output, output
    assert 'nothing was published' not in output, output
    assert 'Patch creation failed' not in output, output


def test_patch_create(project_with_release):
    env = project_with_release
    run = env['run']
    project_dir = env['project_dir']
    run(['git', 'checkout', 'ho-release/0.1.0'])
    lock = _lock_at_push(env, 'ho-patch/1-first')

    created = run(['half_orm', 'dev', 'patch', 'create', '1-first'], check=False)

    _assert_warned(created)
    assert lock.exists()
    branch = _origin_sha(env, 'refs/heads/ho-patch/1-first')
    assert branch is not None
    assert _origin_sha(env, 'refs/tags/ho-patch/1') is not None
    assert '1-first' in run(['git', 'show', 'origin/ho-state:releases/0.1.0-patches.toml']).stdout
    # Not rolled back: the local tag is kept, no state left to publish.
    assert _sha(run, 'refs/tags/ho-patch/1') == _origin_sha(env, 'refs/tags/ho-patch/1')
    assert run_cmd(['git', 'status', '--porcelain'], cwd=project_dir / '.hop').stdout.strip() == ''
    # git push moved origin/ho-state: .hop/ is already the published state.
    assert _sha(run, 'ho-state') == _origin_sha(env, 'refs/heads/ho-state')
    assert run(['git', 'symbolic-ref', '--short', 'HEAD']).stdout.strip() == 'ho-release/0.1.0'

    # The next command brings the clone up to date.
    _unlock(env, lock)
    run(['half_orm', 'dev', 'patch', 'create', '2-second'])

    assert _sha(run, 'refs/heads/ho-patch/1-first') == branch
    assert _sha(run, 'ho-state') == _origin_sha(env, 'refs/heads/ho-state')
    toml = (project_dir / '.hop' / 'releases' / '0.1.0-patches.toml').read_text()
    assert '1-first' in toml and '2-second' in toml


def test_patch_merge(project_with_release):
    env = project_with_release
    run = env['run']
    project_dir = env['project_dir']
    run(['git', 'checkout', 'ho-release/0.1.0'])
    run(['half_orm', 'dev', 'patch', 'create', '1-feat'])
    (project_dir / 'Patches' / '1-feat' / '01_table.sql').write_text(
        'CREATE TABLE feat (id SERIAL PRIMARY KEY);')
    run(['half_orm', 'dev', 'patch', 'apply'])
    run(['git', 'add', '.'])
    run(['git', 'commit', '-q', '-m', 'Add feat'])
    lock = _lock_at_push(env, 'ho-release/0.1.0')

    merged = run(['half_orm', 'dev', 'patch', 'merge'], input_text='y\n', check=False)

    _assert_warned(merged)
    assert lock.exists()
    release = _origin_sha(env, 'refs/heads/ho-release/0.1.0')
    assert run_cmd(['git', 'cat-file', '-e', f'{release}:Patches/staged/1-feat/01_table.sql'],
                   cwd=env['git_origin'], check=False).returncode == 0
    toml = run(['git', 'show', 'origin/ho-state:releases/0.1.0-patches.toml']).stdout
    assert 'staged' in toml
    # Not rolled back: the merge commit is still the local release branch's;
    # the rest of the command ran (the patch branch renamed).
    assert _sha(run, 'refs/heads/ho-release/0.1.0') == release
    assert _origin_sha(env, 'refs/heads/ho-staged/1-feat') is not None
    assert run_cmd(['git', 'status', '--porcelain'], cwd=project_dir / '.hop').stdout.strip() == ''

    # The next command brings the clone up to date.
    _unlock(env, lock)
    run(['git', 'checkout', 'ho-release/0.1.0'])
    run(['half_orm', 'dev', 'patch', 'create', '2-second'])

    assert _sha(run, 'ho-state') == _origin_sha(env, 'refs/heads/ho-state')
    toml = (project_dir / '.hop' / 'releases' / '0.1.0-patches.toml').read_text()
    assert '1-feat' in toml and 'staged' in toml and '2-second' in toml
