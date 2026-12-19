"""
End-to-end tests: `release promote` publishes in one atomic push (#94).

rc: the release branch, the tag, ho-state. prod (and hotfix): ho-prod, the
releases in preparation it is merged into, the tag, ho-prod-X.Y.Z, ho-state,
and the deletion of the release branch and of its ho-staged/*. All of it is
published, or nothing is and the clone is as it was.

Before, each was a push of its own, ho-state the last one: interrupted, the
code was in production and the state of the project did not know of it.
"""

import os

import pytest

from tests.e2e.conftest import run_cmd
from tests.e2e.test_unstage import _origin_sha

pytestmark = [pytest.mark.e2e, pytest.mark.integration]


def _refs(env, cwd):
    """{ref: sha} of the branches and tags, but the tags of the lock."""
    out = run_cmd(['git', 'for-each-ref', '--format=%(refname) %(objectname)',
                   'refs/heads', 'refs/tags'], cwd=cwd).stdout
    return {ref: sha for ref, sha in (line.split() for line in out.splitlines())
            if not ref.startswith('refs/tags/lock-')}


def _state(env):
    "What a refused promotion must leave as it was."
    project_dir = env['project_dir']
    return {
        'origin': _refs(env, env['git_origin']),
        'local': _refs(env, project_dir),
        'branch': env['run'](['git', 'branch', '--show-current']).stdout.strip(),
        'status': env['run'](['git', 'status', '--porcelain']).stdout,
        'hop': run_cmd(['git', 'status', '--porcelain'], cwd=project_dir / '.hop').stdout,
        'releases': sorted(os.listdir(project_dir / '.hop' / 'releases')),
        'schema': os.readlink(project_dir / '.hop' / 'model' / 'schema.sql'),
    }


def _promote(env, target, answer='y\n'):
    return env['run'](['half_orm', 'dev', 'release', 'promote', target],
                      input_text=answer, check=False)


def _hook(env, name, script):
    hook = env['git_origin'] / 'hooks' / name
    hook.write_text(f'#!/bin/sh\n{script}\n')
    hook.chmod(0o755)
    return hook


def _log_pushes(env):
    """The refs of each push received, but those of the lock."""
    log = env['git_origin'] / 'pushes.log'
    _hook(env, 'pre-receive', f"""while read old new ref; do
    case "$ref" in refs/tags/lock-*) ;; *) printf '%s ' "$ref" >> '{log}';; esac
done
echo >> '{log}'""")
    return lambda: [set(line.split()) for line in log.read_text().splitlines() if line.strip()]


def _refuse(env, pattern):
    return _hook(env, 'update', f'case "$1" in\n    {pattern}) exit 1;;\nesac\nexit 0')


def _assert_refused(env, result, before):
    output = result.stdout + result.stderr
    assert result.returncode != 0, output
    assert 'nothing was published' in output, output
    assert 'Traceback' not in output, output
    assert _state(env) == before


def _new_patch(env, patch_id, sql, merge=False):
    """Create patch_id in the release checked out, committed and pushed;
    merged if asked. Ends on ho-release/0.0.1."""
    run = env['run']
    run(['half_orm', 'dev', 'patch', 'create', patch_id])
    (env['project_dir'] / 'Patches' / patch_id / '01.sql').write_text(sql)
    run(['half_orm', 'dev', 'patch', 'apply'])
    run(['git', 'add', '-A'])
    run(['git', 'commit', '-q', '-m', patch_id])
    run(['git', 'push', '-q'])
    if merge:
        merged = run(['half_orm', 'dev', 'patch', 'merge'], input_text='y\n', check=False)
        assert merged.returncode == 0, merged.stdout + merged.stderr
    run(['git', 'checkout', 'ho-release/0.0.1'])


@pytest.fixture
def staged(initialized_project):
    "0.0.1 with 1-fix staged, 0.1.0 in preparation; on ho-release/0.0.1."
    env = initialized_project
    run = env['run']
    run(['git', 'checkout', 'ho-prod'])
    run(['half_orm', 'dev', 'release', 'create', 'minor'])
    run(['git', 'checkout', 'ho-prod'])
    run(['half_orm', 'dev', 'release', 'create', 'patch'])
    _new_patch(env, '1-fix', 'CREATE TABLE public.fix (id INT PRIMARY KEY);', merge=True)
    return env


def test_rc_one_push_or_nothing(staged):
    env = staged
    before = _state(env)
    hook = _refuse(env, 'refs/tags/v*')

    _assert_refused(env, _promote(env, 'rc'), before)

    hook.unlink()
    pushes = _log_pushes(env)
    result = _promote(env, 'rc')
    assert result.returncode == 0, result.stdout + result.stderr
    # ho-release/0.0.1 has nothing new: a release candidate is a tag on it.
    assert pushes() == [{'refs/tags/v0.0.1-rc1', 'refs/heads/ho-state'}]
    after = _state(env)
    assert after['local'] == after['origin']
    assert '0.0.1-rc1.txt' in after['releases']
    assert after['branch'] == 'ho-release/0.0.1'
    assert (after['status'], after['hop']) == ('', '')


def test_prod_one_push(staged):
    env = staged
    pushes = _log_pushes(env)

    result = _promote(env, 'prod')

    assert result.returncode == 0, result.stdout + result.stderr
    assert pushes() == [{
        'refs/heads/ho-prod', 'refs/heads/ho-release/0.1.0', 'refs/heads/ho-prod-0.0.1',
        'refs/heads/ho-state', 'refs/tags/v0.0.1',
        'refs/heads/ho-release/0.0.1', 'refs/heads/ho-staged/1-fix'}]
    after = _state(env)
    assert after['local'] == after['origin']
    assert 'refs/heads/ho-release/0.0.1' not in after['origin']
    assert 'refs/heads/ho-staged/1-fix' not in after['origin']
    production = _origin_sha(env, 'refs/heads/ho-prod')
    assert _origin_sha(env, 'refs/tags/v0.0.1^{commit}') == production
    assert _origin_sha(env, 'refs/heads/ho-prod-0.0.1') == production
    assert after['schema'] == 'schema-0.0.1.sql'
    assert after['branch'] == 'ho-prod'
    assert (after['status'], after['hop']) == ('', '')


@pytest.mark.parametrize('refused', ['refs/heads/ho-state', 'refs/heads/ho-prod-*'])
def test_prod_refused_publishes_nothing(staged, refused):
    """ho-state was the last push, ho-prod-X.Y.Z came after the tag."""
    env = staged
    before = _state(env)
    hook = _refuse(env, refused)

    _assert_refused(env, _promote(env, 'prod'), before)

    # Run again once accepted: it goes through.
    hook.unlink()
    result = _promote(env, 'prod')
    assert result.returncode == 0, result.stdout + result.stderr
    assert _origin_sha(env, 'refs/tags/v0.0.1^{commit}') == _origin_sha(env, 'refs/heads/ho-prod')


def test_prod_refused_keeps_the_detachment_of_the_candidates(staged):
    """The candidates are detached before the promotion, each in its own
    push: the rollback of the promotion does not undo it in the clone."""
    env = staged
    _new_patch(env, '2-later', 'SELECT 1;')
    _refuse(env, 'refs/tags/v*')

    result = _promote(env, 'prod')

    output = result.stdout + result.stderr
    assert result.returncode != 0, output
    assert 'nothing was published' in output, output
    after = _state(env)
    assert after['local'] == after['origin']
    assert 'refs/heads/ho-detached/2-later' in after['origin']
    assert 'refs/heads/ho-release/0.0.1' in after['origin']
    assert (after['status'], after['hop']) == ('', '')


def test_hotfix_refused_then_published_in_one_push(staged):
    env = staged
    run = env['run']
    assert _promote(env, 'prod').returncode == 0
    run(['half_orm', 'dev', 'release', 'hotfix'])
    _new_patch(env, '3-urgent', 'SELECT 1;', merge=True)
    before = _state(env)
    hook = _refuse(env, 'refs/heads/ho-state')

    _assert_refused(env, _promote(env, 'hotfix'), before)

    hook.unlink()
    pushes = _log_pushes(env)
    result = _promote(env, 'hotfix')
    assert result.returncode == 0, result.stdout + result.stderr
    assert pushes() == [{
        'refs/heads/ho-prod', 'refs/heads/ho-release/0.1.0', 'refs/heads/ho-prod-0.0.1.post1',
        'refs/heads/ho-state', 'refs/tags/v0.0.1.post1',
        'refs/heads/ho-release/0.0.1', 'refs/heads/ho-staged/3-urgent'}]
    after = _state(env)
    assert after['local'] == after['origin']
