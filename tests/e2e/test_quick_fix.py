"""
End-to-end tests: `half_orm dev quick-fix` (#78).

From a branch of the developer based on ho-prod, quick-fix fast-forwards
ho-prod to it, merges ho-prod into every release in preparation, pushes them
at once and deletes the branch; no version, no tag. It refuses a branch
that changes the files of half_orm_dev, a branch that is not based on the
latest ho-prod, and a change that conflicts with a release: then nothing
is pushed and every branch is left as it was.
"""

import pytest

pytestmark = [pytest.mark.e2e, pytest.mark.integration]


def _sha(env, ref):
    return env['run'](['git', 'rev-parse', ref]).stdout.strip()


def _remote_sha(env, branch):
    out = env['run'](['git', 'ls-remote', 'origin', f'refs/heads/{branch}']).stdout
    return out.split()[0]


def _fix_branch(env, path='NOTES.md', text='Fixed.\n', base='ho-prod'):
    run = env['run']
    run(['git', 'checkout', '-q', '-b', 'fix-notes', base])
    target = env['project_dir'] / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text)
    run(['git', 'add', path])
    run(['git', 'commit', '-q', '-m', 'Fix the notes'])


def _quick_fix(env):
    return env['run'](['half_orm', 'dev', 'quick-fix'], check=False)


def test_quick_fix_reaches_ho_prod_and_releases(project_with_release):
    env = project_with_release
    run = env['run']
    tags_before = run(['git', 'ls-remote', '--tags', 'origin']).stdout
    _fix_branch(env)
    fix = _sha(env, 'fix-notes')

    result = _quick_fix(env)

    assert result.returncode == 0, result.stdout + result.stderr
    assert run(['git', 'branch', '--show-current']).stdout.strip() == 'ho-prod'
    assert _sha(env, 'ho-prod') == fix == _remote_sha(env, 'ho-prod')
    release = 'ho-release/0.1.0'
    assert _sha(env, release) == _remote_sha(env, release)
    run(['git', 'merge-base', '--is-ancestor', fix, release])
    assert 'fix-notes' not in run(['git', 'branch', '--list', 'fix-notes']).stdout
    # No version: no new tag (the lock tag is gone too)
    assert run(['git', 'ls-remote', '--tags', 'origin']).stdout == tags_before


def test_quick_fix_refuses_files_of_half_orm_dev(project_with_release):
    env = project_with_release
    _fix_branch(env, path='Patches/README.md')
    before = _remote_sha(env, 'ho-prod')

    result = _quick_fix(env)

    assert result.returncode != 0
    assert 'Patches/README.md' in result.stdout + result.stderr
    assert _remote_sha(env, 'ho-prod') == before
    assert _sha(env, 'fix-notes')  # the branch is kept


def test_quick_fix_refuses_a_branch_not_on_latest_ho_prod(project_with_release):
    env = project_with_release
    run = env['run']
    # ho-prod moves on after the branch is made (a first quick-fix).
    run(['git', 'branch', 'old-base', 'ho-prod'])
    _fix_branch(env, path='OTHER.md')
    assert _quick_fix(env).returncode == 0
    _fix_branch(env, base='old-base')

    result = _quick_fix(env)

    assert result.returncode != 0
    assert 'git rebase ho-prod' in result.stdout + result.stderr
    assert run(['git', 'branch', '--show-current']).stdout.strip() == 'fix-notes'


def test_quick_fix_refuses_from_a_hop_branch(project_with_release):
    env = project_with_release
    env['run'](['git', 'checkout', '-q', 'ho-prod'])

    result = _quick_fix(env)

    assert result.returncode != 0
    assert 'git switch -c' in result.stdout + result.stderr


def test_conflict_with_a_release_changes_nothing(project_with_release):
    env = project_with_release
    run = env['run']
    release = 'ho-release/0.1.0'
    # The release in preparation already changed the same file.
    run(['git', 'checkout', '-q', release])
    (env['project_dir'] / 'NOTES.md').write_text('Release version.\n')
    run(['git', 'add', 'NOTES.md'])
    run(['git', 'commit', '-q', '-m', 'Notes of the release'])
    run(['git', 'push', '-q', 'origin', release])
    prod, rel = _sha(env, 'ho-prod'), _sha(env, release)
    _fix_branch(env, text='Quick-fix version.\n')

    result = _quick_fix(env)

    assert result.returncode != 0
    assert 'conflicts with ho-release/0.1.0' in result.stdout + result.stderr
    assert (_sha(env, 'ho-prod'), _sha(env, release)) == (prod, rel)
    assert (_remote_sha(env, 'ho-prod'), _remote_sha(env, release)) == (prod, rel)
    assert run(['git', 'branch', '--show-current']).stdout.strip() == 'fix-notes'
    assert run(['git', 'status', '--porcelain', '--untracked-files=no']).stdout == ''


def test_refused_push_changes_nothing(project_with_release):
    env = project_with_release
    run = env['run']
    release = 'ho-release/0.1.0'
    prod, rel = _sha(env, 'ho-prod'), _sha(env, release)
    _fix_branch(env)
    # The origin refuses any update of ho-prod (the lock tags still pass).
    hook = env['git_origin'] / 'hooks' / 'pre-receive'
    hook.write_text('#!/bin/sh\ngrep -q " refs/heads/ho-prod$" && exit 1\nexit 0\n')
    hook.chmod(0o755)

    result = _quick_fix(env)

    assert result.returncode != 0
    assert 'pre-receive hook declined' in result.stderr
    assert 'Traceback' not in result.stderr
    assert (_sha(env, 'ho-prod'), _sha(env, release)) == (prod, rel)
    assert (_remote_sha(env, 'ho-prod'), _remote_sha(env, release)) == (prod, rel)
    assert run(['git', 'branch', '--show-current']).stdout.strip() == 'fix-notes'


def test_local_release_missing_on_origin_is_left_out(project_with_release):
    """A ho-release/* left behind locally (deleted on the origin by a
    promotion) is not merged, nor pushed back."""
    env = project_with_release
    run = env['run']
    run(['git', 'branch', 'ho-release/0.0.9', 'ho-prod'])
    stale = _sha(env, 'ho-release/0.0.9')
    _fix_branch(env)

    result = _quick_fix(env)

    assert result.returncode == 0, result.stdout + result.stderr
    assert 'ho-release/0.0.9' not in run(['git', 'ls-remote', 'origin']).stdout
    assert _sha(env, 'ho-release/0.0.9') == stale
