"""
End-to-end tests: `release create --force-unstage` puts the staged patches of
the higher releases back to candidates (#97).

0.1.0 in preparation with:
- 2-before, a candidate created before anything was staged;
- 1-first, staged;
- 3-after, a candidate created after 1-first was staged: it holds it.

`release create patch --force-unstage` opens 0.0.1 and, in the same push:
ho-release/0.1.0 goes back to its commit before the staging of 1-first;
ho-staged/1-first becomes ho-patch/1-first again, candidate; 2-before and
1-first are left as they were (they hold no other patch); 3-after is
rebased without 1-first. A conflict in hand-written code, or local commits
on a branch to rewrite, publish nothing.
"""

import tomllib

import pytest

from tests.e2e.conftest import run_cmd

pytestmark = [pytest.mark.e2e, pytest.mark.integration]


def _origin_sha(env, ref):
    result = run_cmd(['git', 'rev-parse', '--verify', '--quiet', ref],
                     cwd=env['git_origin'], check=False)
    return result.stdout.strip() or None


def _origin_has(env, commit, path):
    return run_cmd(['git', 'cat-file', '-e', f'{commit}:{path}'],
                   cwd=env['git_origin'], check=False).returncode == 0


def _is_ancestor(env, ancestor, commit):
    return run_cmd(['git', 'merge-base', '--is-ancestor', ancestor, commit],
                   cwd=env['git_origin'], check=False).returncode == 0


def _patch(env, patch_id, merge=False, code=None):
    """Create patch_id in 0.1.0 with a table (and `code`: {path: text}),
    committed and pushed; merged if asked."""
    run = env['run']
    project_dir = env['project_dir']
    run(['git', 'checkout', 'ho-release/0.1.0'])
    run(['half_orm', 'dev', 'patch', 'create', patch_id])
    number = patch_id.split('-')[0]
    (project_dir / 'Patches' / patch_id / '01_table.sql').write_text(
        f'CREATE TABLE t_{number} (id SERIAL PRIMARY KEY);')
    run(['half_orm', 'dev', 'patch', 'apply'])
    for path, text in (code or {}).items():
        (project_dir / path).write_text(text)
    run(['git', 'add', '-A'])
    run(['git', 'commit', '-q', '-m', patch_id])
    run(['git', 'push', '-q'])
    if merge:
        merged = run(['half_orm', 'dev', 'patch', 'merge'], input_text='y\n', check=False)
        assert merged.returncode == 0, merged.stdout + merged.stderr


def _toml(env, version):
    text = env['run'](['git', 'show', f'origin/ho-state:releases/{version}-patches.toml']).stdout
    return tomllib.loads(text)['patches']


def _setup(env, first_code=None, after_code=None):
    env['run'](['git', 'fetch', '-q'])
    env['reset_point'] = _origin_sha(env, 'refs/heads/ho-release/0.1.0')
    _patch(env, '2-before')
    _patch(env, '1-first', merge=True, code=first_code)
    _patch(env, '3-after', code=after_code)
    env['tips'] = {name: _origin_sha(env, f'refs/heads/{name}') for name in
                   ('ho-patch/2-before', 'ho-staged/1-first', 'ho-patch/3-after',
                    'ho-release/0.1.0', 'ho-state')}
    assert _is_ancestor(env, env['tips']['ho-staged/1-first'], env['tips']['ho-patch/3-after'])
    env['run'](['git', 'checkout', 'ho-prod'])
    return env


def _force_unstage(env):
    return env['run'](['half_orm', 'dev', 'release', 'create', 'patch', '--force-unstage'],
                      check=False)


def _assert_nothing_published(env, result, *expected):
    output = result.stdout + result.stderr
    assert result.returncode != 0, output
    for text in expected:
        assert text in output, output
    for name, sha in env['tips'].items():
        assert _origin_sha(env, f'refs/heads/{name}') == sha, name
    assert _origin_sha(env, 'refs/heads/ho-release/0.0.1') is None
    assert _toml(env, '0.1.0')['1-first']['status'] == 'staged'
    assert run_cmd(['git', 'status', '--porcelain'],
                   cwd=env['project_dir'] / '.hop').stdout.strip() == ''


def test_the_staged_patch_goes_back_to_candidate(project_with_release):
    env = _setup(project_with_release)
    run, tips = env['run'], env['tips']

    result = _force_unstage(env)

    output = result.stdout + result.stderr
    assert result.returncode == 0, output
    assert 'Put back to candidates in 0.1.0: 1-first' in output, output
    assert 'Rebased, without the patches put back to candidates: ho-patch/3-after' in output, output
    assert _origin_sha(env, 'refs/heads/ho-release/0.0.1') is not None
    # The release branch is back to its commit before the staging.
    assert _origin_sha(env, 'refs/heads/ho-release/0.1.0') == env['reset_point']
    # 1-first: a candidate again, its branch as it was, renamed back.
    assert _origin_sha(env, 'refs/heads/ho-staged/1-first') is None
    assert _origin_sha(env, 'refs/heads/ho-patch/1-first') == tips['ho-staged/1-first']
    assert _toml(env, '0.1.0')['1-first'] == {'status': 'candidate'}
    # 2-before holds no other patch: untouched.
    assert _origin_sha(env, 'refs/heads/ho-patch/2-before') == tips['ho-patch/2-before']
    # 3-after: rebased on the reset release branch, without 1-first.
    after = _origin_sha(env, 'refs/heads/ho-patch/3-after')
    assert after != tips['ho-patch/3-after']
    assert _is_ancestor(env, env['reset_point'], after)
    assert not _is_ancestor(env, tips['ho-staged/1-first'], after)
    assert _origin_has(env, after, 'Patches/3-after/01_table.sql')
    assert not _origin_has(env, after, 'Patches/1-first/01_table.sql')
    assert not _origin_has(env, after, 'Patches/staged/1-first/01_table.sql')
    # The rewrites are recorded for the owners' clones.
    rewrites = tomllib.loads(run(['git', 'show', 'origin/ho-state:rewrites.toml']).stdout)
    assert rewrites['ho-patch/3-after']['old'] == tips['ho-patch/3-after']
    assert rewrites['ho-patch/3-after']['new'] == after
    assert rewrites['ho-patch/1-first']['from'] == 'ho-staged/1-first'
    assert 'ho-patch/2-before' not in rewrites
    # This clone follows: on the new release, clean.
    assert run(['git', 'symbolic-ref', '--short', 'HEAD']).stdout.strip() == 'ho-release/0.0.1'
    assert run(['git', 'status', '--porcelain']).stdout.strip() == ''
    assert run(['git', 'rev-parse', 'ho-patch/3-after']).stdout.strip() == after

    # Once 0.0.1 is in production, 3-after is merged again, without 1-first.
    run(['git', 'checkout', 'ho-release/0.0.1'])
    run(['half_orm', 'dev', 'release', 'promote', 'prod'])
    run(['git', 'checkout', 'ho-patch/3-after'])
    run(['half_orm', 'dev', 'patch', 'apply'])
    run(['git', 'add', '-A'])
    run(['git', 'commit', '-q', '-m', 'regenerated without 1-first'], check=False)
    merged = run(['half_orm', 'dev', 'patch', 'merge'], input_text='y\n', check=False)
    assert merged.returncode == 0, merged.stdout + merged.stderr
    patches = _toml(env, '0.1.0')
    assert patches['3-after']['status'] == 'staged'
    assert patches['1-first']['status'] == 'candidate'


def test_a_candidate_that_merged_the_release_is_rebased(project_with_release):
    """2-before was created before the staging, then merged the release
    branch: it holds 1-first too."""
    env = project_with_release
    run = env['run']
    run(['git', 'fetch', '-q'])
    reset_point = _origin_sha(env, 'refs/heads/ho-release/0.1.0')
    _patch(env, '2-before')
    _patch(env, '1-first', merge=True)
    run(['git', 'checkout', 'ho-patch/2-before'])
    run(['git', 'fetch', '-q'])
    # Generated code conflicts: resolved as a developer would, then pushed.
    run(['git', 'merge', '-q', '--no-edit', '-X', 'theirs', 'origin/ho-release/0.1.0'])
    run(['git', 'push', '-q'])
    first = _origin_sha(env, 'refs/heads/ho-staged/1-first')
    run(['git', 'checkout', 'ho-prod'])

    result = _force_unstage(env)

    assert result.returncode == 0, result.stdout + result.stderr
    before = _origin_sha(env, 'refs/heads/ho-patch/2-before')
    assert _is_ancestor(env, reset_point, before)
    assert not _is_ancestor(env, first, before)
    assert _origin_has(env, before, 'Patches/2-before/01_table.sql')
    assert not _origin_has(env, before, 'Patches/staged/1-first/01_table.sql')



def test_a_patch_detached_after_the_staging_stays_detached(project_with_release):
    """5-detached is created and detached after 1-first was staged: the
    reset of the release branch keeps Patches/detached/5-detached, how it
    is known to be detached, and drops only 1-first."""
    env = _setup(project_with_release)
    run = env['run']
    _patch(env, '5-detached')
    detached = run(['half_orm', 'dev', 'patch', 'detach', '--force'], check=False)
    assert detached.returncode == 0, detached.stdout + detached.stderr
    run(['git', 'checkout', 'ho-prod'])
    head = _origin_sha(env, 'refs/heads/ho-release/0.1.0')
    assert _origin_has(env, head, 'Patches/detached/5-detached/01_table.sql')

    result = _force_unstage(env)

    assert result.returncode == 0, result.stdout + result.stderr
    release = _origin_sha(env, 'refs/heads/ho-release/0.1.0')
    assert _origin_has(env, release, 'Patches/detached/5-detached/01_table.sql')
    assert not _origin_has(env, release, 'Patches/staged/1-first/01_table.sql')
    assert not _is_ancestor(env, env['tips']['ho-staged/1-first'], release)
    assert run_cmd(['git', 'rev-parse', f'{release}^'],
                   cwd=env['git_origin']).stdout.strip() == env['reset_point']

def test_a_conflict_in_written_code_publishes_nothing(project_with_release):
    env = project_with_release
    shared = f"{env['db_name']}/shared.py"
    _setup(env, first_code={shared: 'VALUE = "first"\n'},
           after_code={shared: 'VALUE = "after"\n'})

    result = _force_unstage(env)

    _assert_nothing_published(env, result, 'ho-patch/3-after cannot be rebased', shared)


def test_local_commits_on_a_branch_to_rewrite_publish_nothing(project_with_release):
    env = _setup(project_with_release)
    run = env['run']
    run(['git', 'checkout', 'ho-patch/3-after'])
    (env['project_dir'] / 'NOTES.txt').write_text('not pushed\n')
    run(['git', 'add', 'NOTES.txt'])
    run(['git', 'commit', '-q', '-m', 'not pushed'])
    run(['git', 'checkout', 'ho-prod'])

    result = _force_unstage(env)

    _assert_nothing_published(env, result, 'ho-patch/3-after has local commits')


def test_two_staged_patches_one_holding_the_other(project_with_release):
    """1-first staged; 2-before, created before it, then brought up to date
    with the release (as patch merge asks: it then holds 1-first) and staged;
    3-after created after both. (Since #99 each staging is a merge commit;
    a staging by a fast-forward: test_patch_merge_no_ff.py.) Both
    go back to candidates, the release branch to its commit before 1-first,
    2-before and 3-after are rebased without the other patches."""
    env = project_with_release
    run = env['run']
    run(['git', 'fetch', '-q'])
    reset_point = _origin_sha(env, 'refs/heads/ho-release/0.1.0')
    _patch(env, '2-before')
    _patch(env, '1-first', merge=True)
    run(['git', 'checkout', 'ho-patch/2-before'])
    run(['git', 'fetch', '-q'])
    run(['git', 'merge', '-q', '--no-edit', '-X', 'theirs', 'origin/ho-release/0.1.0'])
    run(['half_orm', 'dev', 'patch', 'apply'])
    run(['git', 'add', '-A'])
    run(['git', 'commit', '-q', '-m', 'regenerated'], check=False)
    run(['git', 'push', '-q'])
    merged = run(['half_orm', 'dev', 'patch', 'merge'], input_text='y\n', check=False)
    assert merged.returncode == 0, merged.stdout + merged.stderr
    _patch(env, '3-after')
    staged = {p: _origin_sha(env, f'refs/heads/ho-staged/{p}') for p in ('1-first', '2-before')}
    release = _origin_sha(env, 'refs/heads/ho-release/0.1.0')
    assert len(run_cmd(['git', 'rev-list', '--first-parent', '--merges',
                        f'{reset_point}..{release}'],
                       cwd=env['git_origin']).stdout.split()) == 2  # the two stagings
    run(['git', 'checkout', 'ho-prod'])

    result = _force_unstage(env)

    assert result.returncode == 0, result.stdout + result.stderr
    assert _origin_sha(env, 'refs/heads/ho-release/0.1.0') == reset_point
    patches = _toml(env, '0.1.0')
    assert patches['1-first'] == {'status': 'candidate'}
    assert patches['2-before'] == {'status': 'candidate'}
    # 1-first holds no other patch: as it was. 2-before held 1-first (the
    # merge of the release): rebased without it.
    assert _origin_sha(env, 'refs/heads/ho-patch/1-first') == staged['1-first']
    before = _origin_sha(env, 'refs/heads/ho-patch/2-before')
    assert not _is_ancestor(env, staged['1-first'], before)
    assert _is_ancestor(env, reset_point, before)
    assert _origin_has(env, before, 'Patches/2-before/01_table.sql')
    after = _origin_sha(env, 'refs/heads/ho-patch/3-after')
    for tip in staged.values():
        assert not _is_ancestor(env, tip, after)
    assert _is_ancestor(env, reset_point, after)
    assert _origin_has(env, after, 'Patches/3-after/01_table.sql')
    assert not _origin_has(env, after, 'Patches/2-before/01_table.sql')


# ── the owners' clones follow (step 3) ───────────────────────────────────

def _owner_clone_state(env, local_commit_path, text):
    """After the un-staging, this clone made as the owner's was before it:
    ho-staged/1-first and ho-patch/3-after at their old commits, a commit of
    the owner's on ho-patch/3-after (checked out), ho-patch/1-first absent."""
    run, tips = env['run'], env['tips']
    run(['git', 'checkout', '-q', 'ho-prod'])
    run(['git', 'branch', '-f', 'ho-staged/1-first', tips['ho-staged/1-first']])
    run(['git', 'branch', '-D', 'ho-patch/1-first'])
    run(['git', 'branch', '-f', 'ho-patch/3-after', tips['ho-patch/3-after']])
    run(['git', 'checkout', '-q', 'ho-patch/3-after'])
    (env['project_dir'] / local_commit_path).write_text(text)
    run(['git', 'add', local_commit_path])
    run(['git', 'commit', '-q', '-m', 'work of the owner'])
    return run(['git', 'rev-parse', 'HEAD']).stdout.strip()


def test_the_owners_clone_follows_at_its_next_command(project_with_release):
    env = _setup(project_with_release)
    run = env['run']
    assert _force_unstage(env).returncode == 0
    mine = _owner_clone_state(env, 'NOTES.txt', 'mine\n')

    # Any command that changes the origin brings the branches up to date.
    result = run(['half_orm', 'dev', 'release', 'create', 'major'], check=False)

    output = result.stdout + result.stderr
    assert result.returncode == 0, output
    assert 'ho-staged/1-first is now ho-patch/1-first' in output, output
    assert 'ho-patch/3-after: rebased by' in output, output
    assert '1 commit(s) of yours replayed' in output, output
    # ho-staged/1-first replaced by ho-patch/1-first, at the origin's.
    assert run(['git', 'branch', '--list', 'ho-staged/1-first']).stdout.strip() == ''
    assert run(['git', 'rev-parse', 'ho-patch/1-first']).stdout.strip() == \
        _origin_sha(env, 'refs/heads/ho-patch/1-first')
    # ho-patch/3-after: the origin's, with the owner's commit on top.
    after = run(['git', 'rev-parse', 'ho-patch/3-after']).stdout.strip()
    assert after != mine
    assert run(['git', 'rev-parse', 'ho-patch/3-after^']).stdout.strip() == \
        _origin_sha(env, 'refs/heads/ho-patch/3-after')
    assert run(['git', 'show', 'ho-patch/3-after:NOTES.txt']).stdout == 'mine\n'
    assert run(['git', 'log', '-1', '--format=%s', 'ho-patch/3-after']).stdout.strip() == \
        'work of the owner'


def test_the_owners_commits_that_conflict_refuse_the_command(project_with_release):
    env = _setup(project_with_release)
    run = env['run']
    assert _force_unstage(env).returncode == 0
    # A change to a file of 1-first, which the rebased branch no longer has.
    mine = _owner_clone_state(env, 'Patches/staged/1-first/01_table.sql', '-- changed\n')

    result = run(['half_orm', 'dev', 'release', 'create', 'major'], check=False)

    output = result.stdout + result.stderr
    assert result.returncode != 0, output
    assert 'your commits conflict with it in: Patches/staged/1-first/01_table.sql' in output, output
    assert 'git rebase --onto origin/ho-patch/3-after' in output, output
    assert _origin_sha(env, 'refs/heads/ho-release/1.0.0') is None
    # The owner's branch is kept as it was.
    assert run(['git', 'rev-parse', 'ho-patch/3-after']).stdout.strip() == mine


# ── release attach-patch: a frozen branch holding a merged patch ─────────

def _detached_after_staging(env, first_code=None, frozen_code=None):
    """4-frozen created after 1-first was staged in 0.1.0 (it holds it),
    then detached: its branch ho-detached/4-frozen is frozen."""
    run = env['run']
    run(['git', 'fetch', '-q'])
    _patch(env, '1-first', merge=True, code=first_code)
    _patch(env, '4-frozen', code=frozen_code)
    run(['git', 'checkout', 'ho-patch/4-frozen'])
    detached = run(['half_orm', 'dev', 'patch', 'detach', '--force'], check=False)
    assert detached.returncode == 0, detached.stdout + detached.stderr
    run(['git', 'checkout', 'ho-prod'])
    env['frozen'] = _origin_sha(env, 'refs/heads/ho-detached/4-frozen')
    env['first'] = _origin_sha(env, 'refs/heads/ho-staged/1-first')
    assert _is_ancestor(env, env['first'], env['frozen'])
    return env


def _attach(env, version):
    env['run'](['git', 'checkout', f'ho-release/{version}'])
    return env['run'](['half_orm', 'dev', 'release', 'attach-patch', '4-frozen', '--force'],
                      check=False)


def _assert_rebased_without_first(env, version):
    tip = _origin_sha(env, 'refs/heads/ho-patch/4-frozen')
    assert tip is not None
    assert _origin_sha(env, 'refs/heads/ho-detached/4-frozen') is None
    assert not _is_ancestor(env, env['first'], tip)
    for path in ('Patches/1-first/01_table.sql', 'Patches/staged/1-first/01_table.sql'):
        assert not _origin_has(env, tip, path), path
    assert _origin_has(env, tip, 'Patches/4-frozen/01_table.sql')
    assert not _origin_has(env, tip, 'Patches/detached/4-frozen/01_table.sql')
    assert _is_ancestor(env, _origin_sha(env, f'refs/heads/ho-release/{version}'), tip)
    # Recorded for the clones of its owner.
    records = tomllib.loads(env['run'](['git', 'show', 'origin/ho-state:rewrites.toml']).stdout)
    record = records['ho-patch/4-frozen']
    assert (record['from'], record['old'], record['new']) == (
        'ho-detached/4-frozen', env['frozen'], tip)
    return tip


def test_attach_rebases_a_frozen_branch_without_a_patch_put_back(project_with_release):
    """1-first is put back to candidates while 4-frozen is detached: attached
    as it is, 4-frozen would bring 1-first back into 0.1.0 unmerged."""
    env = _detached_after_staging(project_with_release)
    assert _force_unstage(env).returncode == 0
    assert _toml(env, '0.1.0')['1-first'] == {'status': 'candidate'}

    result = _attach(env, '0.1.0')

    output = result.stdout + result.stderr
    assert result.returncode == 0, output
    assert 'Branch rebased without 1-first' in output, output
    _assert_rebased_without_first(env, '0.1.0')
    run = env['run']
    run(['git', 'checkout', 'ho-patch/4-frozen'])
    applied = run(['half_orm', 'dev', 'patch', 'apply'], check=False)
    assert applied.returncode == 0, applied.stdout + applied.stderr


def test_attach_to_another_release_rebases_without_its_staged_patch(project_with_release):
    """1-first is still staged in 0.1.0; 4-frozen is attached to 1.0.0,
    which does not hold it."""
    env = _detached_after_staging(project_with_release)
    created = env['run'](['half_orm', 'dev', 'release', 'create', 'major'], check=False)
    assert created.returncode == 0, created.stdout + created.stderr

    result = _attach(env, '1.0.0')

    output = result.stdout + result.stderr
    assert result.returncode == 0, output
    assert 'Branch rebased without 1-first' in output, output
    _assert_rebased_without_first(env, '1.0.0')
    assert _toml(env, '0.1.0')['1-first']['status'] == 'staged'


def test_attach_that_conflicts_without_the_patch_publishes_nothing(project_with_release):
    env = project_with_release
    shared = f"{env['db_name']}/shared.py"
    _detached_after_staging(env, first_code={shared: 'VALUE = "first"\n'},
                            frozen_code={shared: 'VALUE = "frozen"\n'})
    assert _force_unstage(env).returncode == 0
    tips = {name: _origin_sha(env, f'refs/heads/{name}') for name in
            ('ho-detached/4-frozen', 'ho-release/0.1.0', 'ho-state')}

    result = _attach(env, '0.1.0')

    output = result.stdout + result.stderr
    assert result.returncode != 0, output
    assert 'not attached (nothing was published)' in output, output
    assert shared in output, output
    assert 'Traceback' not in output, output
    for name, sha in tips.items():
        assert _origin_sha(env, f'refs/heads/{name}') == sha, name
    assert _origin_sha(env, 'refs/heads/ho-patch/4-frozen') is None
    assert run_cmd(['git', 'status', '--porcelain'],
                   cwd=env['project_dir'] / '.hop').stdout.strip() == ''
