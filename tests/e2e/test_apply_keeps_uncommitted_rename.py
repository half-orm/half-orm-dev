"""
End-to-end test: an uncommitted rename in a patch survives `patch apply`.

Every hop command used to switch to ho-prod and back to bring branches up
to date. A file deleted in the working tree but absent from ho-prod came
back on the return trip: renaming 01_old.sql to 02_new.sql without
committing left both files, and apply ran the old one too.
"""

import pytest

pytestmark = pytest.mark.e2e

PATCH_ID = '1-rename'


def test_uncommitted_rename_is_kept(project_with_release):
    env = project_with_release
    run = env['run']
    patch_dir = env['project_dir'] / 'Patches' / PATCH_ID

    run(['half_orm', 'dev', 'patch', 'create', PATCH_ID])
    (patch_dir / '01_old.sql').write_text(
        "CREATE TABLE renamed_old (id SERIAL PRIMARY KEY);\n")
    run(['git', 'add', '.'])
    run(['git', 'commit', '-m', 'patch file'])

    (patch_dir / '01_old.sql').rename(patch_dir / '02_new.sql')
    (patch_dir / '02_new.sql').write_text(
        "CREATE TABLE renamed_new (id SERIAL PRIMARY KEY);\n")

    result = run(['half_orm', 'dev', 'patch', 'apply'])

    assert not (patch_dir / '01_old.sql').exists()
    output = result.stdout + result.stderr
    assert '02_new.sql' in output
    assert '01_old.sql' not in output
    status = run(['git', 'status', '--porcelain', 'Patches']).stdout
    assert f'D Patches/{PATCH_ID}/01_old.sql' in status


def test_branch_behind_origin_is_fast_forwarded_in_place(project_with_release):
    """Bringing a branch up to date keeps the uncommitted work of the current one."""
    env = project_with_release
    run = env['run']
    project_dir = env['project_dir']
    patch_dir = project_dir / 'Patches' / PATCH_ID

    run(['half_orm', 'dev', 'patch', 'create', PATCH_ID])
    (patch_dir / '01_old.sql').write_text("SELECT 1;\n")
    run(['git', 'add', '.'])
    run(['git', 'commit', '-m', 'patch file'])
    run(['git', 'push'])

    # ho-release/0.1.0 moves on origin, from another clone's point of view:
    # push a commit to it, then rewind the local branch behind origin.
    release_branch = 'ho-release/0.1.0'
    before = run(['git', 'rev-parse', release_branch]).stdout.strip()
    run(['git', 'checkout', release_branch])
    run(['git', 'commit', '--allow-empty', '--no-verify', '-m', 'moved on origin'])
    run(['git', 'push', '--no-verify'])
    after = run(['git', 'rev-parse', release_branch]).stdout.strip()
    run(['git', 'reset', '--hard', before])
    run(['git', 'checkout', f'ho-patch/{PATCH_ID}'])

    (patch_dir / '01_old.sql').unlink()

    run(['half_orm', 'dev', 'patch', 'apply'])

    assert run(['git', 'rev-parse', release_branch]).stdout.strip() == after
    assert run(['git', 'branch', '--show-current']).stdout.strip() == f'ho-patch/{PATCH_ID}'
    assert not (patch_dir / '01_old.sql').exists()
