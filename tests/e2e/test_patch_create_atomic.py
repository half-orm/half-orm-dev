"""
End-to-end tests: `patch create` publishes in one atomic push (#94).

The tag ho-patch/<number> (the reservation of the number), the branch
ho-patch/<id> with Patches/<id>/README.md, and the commit of ho-state that
adds the patch to the candidates of its release reach the origin together,
or nothing does:

- another developer takes the same number while the command runs: the
  lease "must not exist" on the tag refuses the whole push; the command
  says who holds the number, nothing is published, the clone is as it was;
- someone publishes ho-state while the command runs: the lease on ho-state
  refuses the whole push; run again, the command goes through on top of
  the other change.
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


def _other_clone(env):
    other = env['project_dir'].parent / 'other-developer'
    if not other.exists():
        run_cmd(['git', 'clone', '-q', str(env['git_origin']), str(other)])
        run_cmd(['git', 'config', 'user.name', 'other'], cwd=other)
        run_cmd(['git', 'config', 'user.email', 'other@example.org'], cwd=other)
    return other


def _in_between(env, script):
    """A pre-push hook that runs script once, just before the push of
    `patch create` (the one that carries the tag ho-patch/1)."""
    project_dir = env['project_dir']
    hooks = project_dir.parent / 'test-hooks'
    hooks.mkdir(exist_ok=True)
    marker = project_dir.parent / 'pushed-in-between'
    hook = hooks / 'pre-push'
    hook.write_text(f"""#!/bin/sh
if grep -q 'refs/tags/ho-patch/1 ' && [ ! -f '{marker}' ]; then
    touch '{marker}'
    {script}
fi
exit 0
""")
    hook.chmod(0o755)
    env['run'](['git', 'config', 'core.hooksPath', str(hooks)])
    return marker


def _assert_clone_unchanged(env, release_head, state_head):
    run = env['run']
    project_dir = env['project_dir']
    assert run(['git', 'symbolic-ref', '--short', 'HEAD']).stdout.strip() == 'ho-release/0.1.0'
    assert _sha(run, 'ho-release/0.1.0') == release_head
    assert _sha(run, 'refs/heads/ho-patch/1-first') is None
    assert run(['git', 'status', '--porcelain']).stdout.strip() == ''
    assert run_cmd(['git', 'status', '--porcelain'], cwd=project_dir / '.hop').stdout.strip() == ''
    assert _sha(run, 'ho-state') == state_head
    assert not (project_dir / 'Patches' / '1-first').exists()


def test_the_tag_the_branch_and_ho_state_are_published(project_with_release):
    env = project_with_release
    run = env['run']
    project_dir = env['project_dir']
    run(['git', 'checkout', 'ho-release/0.1.0'])
    release_head = _origin_sha(env, 'refs/heads/ho-release/0.1.0')

    run(['half_orm', 'dev', 'patch', 'create', '1-first', '-d', 'First patch'])

    # The tag: annotated, on the release head.
    tag = _origin_sha(env, 'refs/tags/ho-patch/1')
    assert tag is not None
    assert run_cmd(['git', 'cat-file', '-t', tag], cwd=env['git_origin']).stdout.strip() == 'tag'
    assert _origin_sha(env, 'refs/tags/ho-patch/1^{commit}') == release_head
    assert _sha(run, 'refs/tags/ho-patch/1') == tag
    # The branch: one commit on the release head, with the README.
    branch = _origin_sha(env, 'refs/heads/ho-patch/1-first')
    assert _origin_sha(env, f'{branch}^') == release_head
    readme = run_cmd(['git', 'show', f'{branch}:Patches/1-first/README.md'],
                     cwd=env['git_origin']).stdout
    assert 'First patch' in readme
    # The release branch is untouched; ho-state has the candidate.
    assert _origin_sha(env, 'refs/heads/ho-release/0.1.0') == release_head
    toml = run(['git', 'show', 'origin/ho-state:releases/0.1.0-patches.toml']).stdout
    assert '1-first' in toml and 'candidate' in toml
    assert run(['git', 'log', '-1', '--format=%s', 'origin/ho-state']).stdout.strip() == \
        'patch create 1-first → 0.1.0'
    # The clone: on the patch branch, tracking it, clean.
    assert run(['git', 'symbolic-ref', '--short', 'HEAD']).stdout.strip() == 'ho-patch/1-first'
    assert _sha(run, 'ho-patch/1-first') == branch
    assert run(['git', 'rev-parse', '--abbrev-ref', '@{u}']).stdout.strip() == 'origin/ho-patch/1-first'
    assert (project_dir / 'Patches' / '1-first' / 'README.md').exists()
    assert run(['git', 'status', '--porcelain']).stdout.strip() == ''
    assert _sha(run, 'ho-state') == _sha(run, 'origin/ho-state')
    assert run(['git', 'ls-remote', '--tags', 'origin', 'lock-*']).stdout.strip() == ''


def test_the_number_taken_in_between_publishes_nothing(project_with_release):
    env = project_with_release
    run = env['run']
    other = _other_clone(env)
    marker = _in_between(env, f"""cd '{other}' && git tag -a -m 'taken' ho-patch/1 origin/ho-prod \\
      && git push -q origin ho-patch/1""")
    run(['git', 'checkout', 'ho-release/0.1.0'])
    release_head = _sha(run, 'ho-release/0.1.0')
    state_before = _origin_sha(env, 'refs/heads/ho-state')
    assert _sha(run, 'ho-state') == state_before

    refused = run(['half_orm', 'dev', 'patch', 'create', '1-first'], check=False)

    output = refused.stdout + refused.stderr
    assert refused.returncode != 0, output
    assert marker.exists()
    assert 'Patch number 1 already reserved' in output, output
    assert _origin_sha(env, 'refs/heads/ho-patch/1-first') is None
    assert _origin_sha(env, 'refs/heads/ho-state') == state_before
    other_tag = run_cmd(['git', 'rev-parse', 'refs/tags/ho-patch/1'], cwd=other).stdout.strip()
    assert _origin_sha(env, 'refs/tags/ho-patch/1') == other_tag
    # The local tag is the other developer's, fetched, not ours.
    assert _sha(run, 'refs/tags/ho-patch/1') == other_tag
    _assert_clone_unchanged(env, release_head, state_before)
    assert run(['git', 'ls-remote', '--tags', 'origin', 'lock-*']).stdout.strip() == ''


def test_ho_state_published_in_between_publishes_nothing(project_with_release):
    env = project_with_release
    run = env['run']
    project_dir = env['project_dir']
    other = _other_clone(env)
    marker = _in_between(env, f"""cd '{other}' && git fetch -q && git checkout -q -B ho-state origin/ho-state \\
      && echo note > NOTE.txt && git add NOTE.txt && git commit -q -m 'state in between' \\
      && git push -q origin ho-state""")
    run(['git', 'checkout', 'ho-release/0.1.0'])
    release_head = _sha(run, 'ho-release/0.1.0')
    state_head = _sha(run, 'ho-state')

    refused = run(['half_orm', 'dev', 'patch', 'create', '1-first'], check=False)

    output = refused.stdout + refused.stderr
    assert refused.returncode != 0, output
    assert 'nothing was published' in output, output
    assert marker.exists()
    assert _origin_sha(env, 'refs/tags/ho-patch/1') is None
    assert _origin_sha(env, 'refs/heads/ho-patch/1-first') is None
    assert _sha(run, 'refs/tags/ho-patch/1') is None
    _assert_clone_unchanged(env, release_head, state_head)
    assert run(['git', 'ls-remote', '--tags', 'origin', 'lock-*']).stdout.strip() == ''

    # Run again: it starts from the new state of the origin.
    run(['git', 'config', '--unset', 'core.hooksPath'])
    run(['half_orm', 'dev', 'patch', 'create', '1-first'])

    assert run(['git', 'symbolic-ref', '--short', 'HEAD']).stdout.strip() == 'ho-patch/1-first'
    assert _origin_sha(env, 'refs/tags/ho-patch/1') is not None
    log = run(['git', 'log', '--format=%s', '-2', 'origin/ho-state']).stdout.split('\n')
    assert log[:2] == ['patch create 1-first → 0.1.0', 'state in between']
    assert (project_dir / '.hop' / 'NOTE.txt').exists()


def test_a_number_alone_and_a_description_with_special_characters(project_with_release):
    run = project_with_release['run']
    run(['git', 'checkout', 'ho-release/0.1.0'])
    description = """Add user's "auth" & authorization (OAuth2.0) — é"""

    run(['half_orm', 'dev', 'patch', 'create', '7', '-d', description])

    assert run(['git', 'branch', '--show-current']).stdout.strip() == 'ho-patch/7'
    readme = project_with_release['project_dir'] / 'Patches' / '7' / 'README.md'
    assert description in readme.read_text(encoding='utf-8')
    assert run(['git', 'tag', '-l', '--format=%(contents:subject)', 'ho-patch/7']).stdout.strip() \
        == f'Patch 7: {description}'
