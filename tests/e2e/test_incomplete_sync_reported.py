"""
E2E test: a command whose .hop/ sync is left incomplete fails, and says so (#80).

`patch create` is done, but the origin refuses the push of the .hop/ sync
commit to ho-prod. The command used to print two warnings, exit with 0 and
keep the sync lock: the next command stopped with "A previous sync operation
was interrupted (crash or network failure)". Now:
- the command exits with 1 and ends with what is left and what to run;
- the next command says which command left the lock, when, and why;
- 'recover' says what it is going to do before doing it.
"""
import stat

import pytest


REFUSE_HO_PROD = """#!/bin/sh
while read old new ref; do
    if [ "$ref" = "refs/heads/ho-prod" ]; then
        echo "ho-prod is closed" >&2
        exit 1
    fi
done
exit 0
"""


@pytest.mark.e2e
@pytest.mark.skip(reason="the .hop/ copies on the code branches and their sync are gone since 2.1.0a1 (#92); the recovery is redone in #94")
def test_incomplete_sync_fails_and_is_explained(project_with_release):
    env = project_with_release
    run = env['run']
    project_dir = env['project_dir']
    version = env['release_version']
    hook = env['git_origin'] / 'hooks' / 'pre-receive'

    run(['git', 'checkout', f'ho-release/{version}'])
    hook.write_text(REFUSE_HO_PROD)
    hook.chmod(hook.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

    # The patch is created (release branch and patch branch pushed); only
    # the copy of .hop/ to ho-prod, pushed by the sync, is refused.
    result = run(['half_orm', 'dev', 'patch', 'create', '1-feat'], check=False)

    output = result.stdout + result.stderr
    assert result.returncode == 1, output
    assert "'half_orm dev patch create 1-feat' on " in result.stderr
    assert 'is incomplete' in result.stderr
    assert '  - ho-prod: push failed' in result.stderr
    assert "Run 'half_orm dev recover'" in result.stderr
    # The command itself is done, on the origin.
    assert run(['git', 'ls-remote', 'origin', 'ho-patch/1-feat']).stdout.strip(), output

    # The next command says who left the lock and why.
    run(['git', 'checkout', f'ho-release/{version}'])
    blocked = run(['half_orm', 'dev', 'patch', 'create', '2-other'], check=False)
    assert blocked.returncode != 0
    blocked_output = blocked.stdout + blocked.stderr
    assert "'half_orm dev patch create 1-feat' on " in blocked_output
    assert 'ho-prod: push failed' in blocked_output
    assert 'crash' not in blocked_output

    # The origin accepts ho-prod again: recover announces, then pushes.
    hook.unlink()
    recovered = run(['half_orm', 'dev', 'recover'])
    assert 'ho-prod: push the .hop/ sync commit' in recovered.stdout
    assert recovered.stdout.index('ho-prod: push the') < recovered.stdout.index('Pushed:')
    assert not (project_dir / '.git' / 'hop-sync-lock').exists()

    run(['git', 'checkout', f'ho-release/{version}'])
    last = run(['half_orm', 'dev', 'patch', 'create', '2-other'], check=False)
    assert last.returncode == 0, last.stdout + last.stderr
