"""
End-to-end tests for the set-git-origin command (#101).

The project is moved in one atomic push, to an origin that is empty or holds
nothing but the project. Refused or failed, nothing is changed: not the
clone, nor the old origin, nor the new one.
"""

import pytest
from tests.e2e.conftest import run_cmd

pytestmark = pytest.mark.e2e

PATCH_BRANCH = 'ho-patch/99-test'
URL = 'https://git.example.com/user/project.git'


def _refs(repository):
    "{ref: object} of a repository, without the lock tags."
    out = run_cmd(['git', 'for-each-ref', '--format=%(refname) %(objectname)'],
                  cwd=repository).stdout
    return dict(line.split() for line in out.splitlines())


def _read(repository, ref, path):
    return run_cmd(['git', 'show', f'{ref}:{path}'], cwd=repository).stdout


def _bare(env, name):
    path = env['project_dir'].parent.parent / name
    run_cmd(['git', 'init', '--bare', str(path)])
    return path


def _clone_state(env):
    "What set-git-origin may change in the clone."
    run, project_dir = env['run'], env['project_dir']
    return (_refs(project_dir), (project_dir / '.hop' / 'config').read_text(),
            run(['git', 'remote', 'get-url', 'origin']).stdout,
            run(['git', 'branch', '--show-current']).stdout,
            run(['git', 'status', '--porcelain']).stdout)


def _set_git_origin(env, *args):
    return env['run'](['half_orm', 'dev', 'set-git-origin', *map(str, args)], check=False)


@pytest.fixture
def project(project_with_release):
    """A release in preparation and a patch, back on ho-prod."""
    env = project_with_release
    env['run'](['half_orm', 'dev', 'patch', 'create', '99-test'])
    env['run'](['git', 'checkout', 'ho-prod'])
    yield env


def test_move_to_an_empty_origin(project):
    """Every branch and tag is moved; the clone follows; the old origin only
    gets the new address, and keeps no lock."""
    old, new = project['git_origin'], _bare(project, 'new.git')
    before = _refs(old)

    result = _set_git_origin(project, new)
    assert result.returncode == 0, result.stdout + result.stderr

    moved = _refs(new)
    assert set(moved) == set(before)
    assert {r: o for r, o in moved.items() if r != 'refs/heads/ho-state'} == \
        {r: o for r, o in before.items() if r != 'refs/heads/ho-state'}
    assert f'git_origin = {new}' in _read(new, 'ho-state', 'config')
    # A local path is no URL setuptools accepts as Homepage: none.
    assert 'Homepage' not in _read(new, 'ho-prod', 'pyproject.toml')
    assert _refs(old) == moved

    project_dir, run = project['project_dir'], project['run']
    assert f'git_origin = {new}' in (project_dir / '.hop' / 'config').read_text()
    assert run(['git', 'remote', 'get-url', 'origin']).stdout.strip() == str(new)
    assert run(['git', 'status', '--porcelain']).stdout == ''

    # The project works there, and leaves the old origin alone.
    run(['half_orm', 'dev', 'patch', 'create', '100-next', '--release', '0.1.0'])
    assert 'refs/heads/ho-patch/100-next' in _refs(new)
    assert _refs(old) == moved


def test_another_project_is_not_overwritten(project, tmp_path):
    """The URL of another repository by mistake."""
    new, other = _bare(project, 'other.git'), tmp_path / 'other'
    run_cmd(['git', 'init', '-b', 'ho-prod', str(other)])
    run_cmd(['git', '-c', 'user.name=x', '-c', 'user.email=x@example.com',
             'commit', '--allow-empty', '-m', 'another project'], cwd=other)
    run_cmd(['git', 'branch', 'ho-patch/7-theirs'], cwd=other)
    run_cmd(['git', 'push', str(new), '--all'], cwd=other)
    there, old, clone = _refs(new), _refs(project['git_origin']), _clone_state(project)

    result = _set_git_origin(project, new)

    assert result.returncode == 1
    assert 'ho-prod: has commits' in result.stderr
    assert 'ho-patch/7-theirs: not a branch of the project' in result.stderr
    assert _refs(new) == there
    assert _refs(project['git_origin']) == old
    assert _clone_state(project) == clone


def test_new_origin_out_of_reach_then_there(project):
    """An error, no change; the same command works once the origin exists."""
    new = project['project_dir'].parent.parent / 'later.git'
    old, clone = _refs(project['git_origin']), _clone_state(project)

    result = _set_git_origin(project, new)
    assert result.returncode == 1
    assert 'Cannot read the new origin, nothing was changed' in result.stderr
    assert 'Traceback' not in result.stderr
    assert _refs(project['git_origin']) == old
    assert _clone_state(project) == clone

    _bare(project, 'later.git')
    result = _set_git_origin(project, new)
    assert result.returncode == 0, result.stdout + result.stderr


def test_push_refused_by_the_new_origin(project):
    """Refused for one branch: nothing is moved at all."""
    new = _bare(project, 'strict.git')
    hook = new / 'hooks' / 'update'
    hook.write_text('#!/bin/sh\n[ "$1" != refs/heads/ho-release/0.1.0 ]\n')
    hook.chmod(0o755)
    old, clone = _refs(project['git_origin']), _clone_state(project)

    result = _set_git_origin(project, new)

    assert result.returncode == 1
    assert 'The project was not moved' in result.stderr
    assert _refs(new) == {}
    assert _refs(project['git_origin']) == old
    assert _clone_state(project) == clone


def test_new_origin_with_the_project_behind(project):
    """The project was pushed there by hand, then went on: accepted, with a
    branch of a patch that is gone since."""
    run, new = project['run'], _bare(project, 'copy.git')
    run(['git', 'push', str(new), 'refs/remotes/origin/ho-*:refs/heads/ho-*'])
    run(['git', 'push', str(new), 'ho-prod:refs/heads/ho-patch/1-gone'])
    run(['half_orm', 'dev', 'patch', 'create', '100-next', '--release', '0.1.0'])

    result = _set_git_origin(project, new)

    assert result.returncode == 0, result.stdout + result.stderr
    assert 'refs/heads/ho-patch/100-next' in _refs(new)


def test_homepage_from_a_patch_branch(project):
    """The Homepage is changed on ho-prod and the release branches, not on
    the patch branch the command is run from."""
    run, new = project['run'], _bare(project, 'real.git')
    # The URL leads to the local repository; get-url shows the latter.
    run(['git', 'config', f'url.{new}.insteadOf', URL])
    run(['git', 'checkout', PATCH_BRANCH])
    patch_tip = _refs(project['git_origin'])[f'refs/heads/{PATCH_BRANCH}']

    _set_git_origin(project, URL)

    homepage = 'Homepage = "https://git.example.com/user/project"'
    for branch in ('ho-prod', 'ho-release/0.1.0'):
        assert homepage in _read(new, branch, 'pyproject.toml')
        assert run_cmd(['git', 'log', '-1', '--format=', '--name-only', branch],
                       cwd=new).stdout.split() == ['pyproject.toml']
    assert _refs(new)[f'refs/heads/{PATCH_BRANCH}'] == patch_tip
    assert run(['git', 'branch', '--show-current']).stdout.strip() == PATCH_BRANCH


def test_uncommitted_changes_are_refused(project):
    new = _bare(project, 'new.git')
    (project['project_dir'] / 'README.md').write_text('work in progress\n')
    project['run'](['git', 'add', 'README.md'])
    clone = _clone_state(project)

    result = _set_git_origin(project, new)

    assert result.returncode == 1
    assert 'uncommitted changes' in result.stderr
    assert _refs(new) == {}
    assert _clone_state(project) == clone


def test_old_origin_gone(project):
    """Refused, unless told to do without it."""
    new = _bare(project, 'new.git')
    project['git_origin'].rename(project['git_origin'].with_name('gone.git'))
    clone = _clone_state(project)

    result = _set_git_origin(project, new)
    assert result.returncode == 1
    assert '--without-old-origin' in result.stderr
    assert _refs(new) == {}
    assert _clone_state(project) == clone

    result = _set_git_origin(project, '--without-old-origin', new)
    assert result.returncode == 0, result.stdout + result.stderr
    assert {'refs/heads/ho-prod', 'refs/heads/ho-state', 'refs/heads/ho-release/0.1.0',
            f'refs/heads/{PATCH_BRANCH}', 'refs/tags/ho-patch/99'} <= set(_refs(new))


def test_other_clone_is_told(project):
    """A colleague's clone, at the old origin: its next command writes
    nothing there, and says what to do."""
    old, new = project['git_origin'], _bare(project, 'new.git')
    colleague = project['project_dir'].parent.parent / 'colleague' / project['project_dir'].name
    run_cmd(['git', 'clone', '-b', 'ho-prod', str(old), str(colleague)])
    run_cmd(['git', 'config', 'user.email', 'other@example.com'], cwd=colleague)
    run_cmd(['git', 'config', 'user.name', 'Other'], cwd=colleague)
    run_cmd(['git', 'branch', '--track', 'ho-state', 'origin/ho-state'], cwd=colleague)
    run_cmd(['git', 'worktree', 'add', '.hop', 'ho-state'], cwd=colleague)
    cmd_env = dict(project['env'], HALFORM_CONF_DIR=str(project['config_dir']),
                   PYTHONPATH=str(colleague))

    def create():
        return run_cmd(['half_orm', 'dev', 'patch', 'create', '200-theirs', '--release', '0.1.0'],
                       cwd=colleague, env=cmd_env, check=False)

    assert _set_git_origin(project, new).returncode == 0
    there = _refs(old)

    command = f'git remote set-url origin {new} && git fetch --prune'
    for _ in range(2):  # the second time, the clone is seen as a mirror
        result = create()
        assert result.returncode == 1, result.stdout + result.stderr
        assert command in result.stderr
        assert 'Traceback' not in result.stderr
        assert _refs(old) == there

    run_cmd(['git', 'remote', 'set-url', 'origin', str(new)], cwd=colleague)
    run_cmd(['git', 'fetch', '--prune'], cwd=colleague)
    result = create()
    assert result.returncode == 0, result.stdout + result.stderr
    assert 'refs/heads/ho-patch/200-theirs' in _refs(new)
    assert _refs(old) == there


def test_noop_if_same(initialized_project):
    """Nothing changes if the new origin equals the current one."""
    result = _set_git_origin(initialized_project, initialized_project['git_origin'])
    assert 'Nothing to do' in result.stdout


def test_invalid_url(initialized_project):
    result = _set_git_origin(initialized_project, 'not-a-valid-url')
    assert result.returncode != 0
