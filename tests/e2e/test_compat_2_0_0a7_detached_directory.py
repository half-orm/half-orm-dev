"""
End-to-end tests of what 2.0.0a7 keeps from before it (#66): Patches/orphaned/
became Patches/detached/.

Transitional (see CONTRIBUTING, "Transitional code"): removed with the
2.0.0a7 migration and the code marked compat(2.0.0a7, #66).

- the 2.0.0a7 migration renames Patches/orphaned/ to Patches/detached/ on
  ho-prod and on every active branch, each with its own content;
- `release attach-patch` takes the directory from a ho-detached/ branch
  frozen before 2.0.0a7, still at Patches/orphaned/<id>.
"""

import pytest

pytestmark = [pytest.mark.compat("2.0.0a7"), pytest.mark.skip(reason='the old state (.hop/ tracked on the code branches) is no longer built by init: ho-state since 2.1.0a1 (#92)')]

SQL = 'CREATE TABLE public.renamed_t (id INT);'

MIGRATE = '''
import importlib.util, pathlib, half_orm_dev
from half_orm_dev.repo import Repo
path = (pathlib.Path(half_orm_dev.__file__).parent
        / "migrations/2/0/0/a7/00_rename_orphaned_to_detached.py")
spec = importlib.util.spec_from_file_location("m", path)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
repo = Repo()
# As MigrationManager.run_migrations does, under the ho-prod lock
lock = repo.hgit.acquire_branch_lock("ho-prod")
try:
    result = module.migrate(repo)
    repo.commit_and_sync_to_active_branches(
        message="[HOP] migration 2.0.0a7", moved_paths=result["moved_paths"])
finally:
    repo.hgit.release_branch_lock(lock)
print(result)
'''


def _tree(run, ref, path):
    return run(['git', 'ls-tree', '-r', '--name-only', ref, '--', path]).stdout.split()


def _create_patch_with_work(run, project_dir, patch_id):
    run(['git', 'checkout', 'ho-release/0.1.0'])
    run(['half_orm', 'dev', 'patch', 'create', patch_id])
    run(['git', 'checkout', f'ho-patch/{patch_id}'])
    (project_dir / 'Patches' / patch_id / '01_t.sql').write_text(SQL)
    run(['git', 'add', '.'])
    run(['git', 'commit', '-m', f'Work on {patch_id}', '--no-verify'])
    run(['git', 'push', 'origin', f'ho-patch/{patch_id}'])


def _detach(run, project_dir, patch_id):
    _create_patch_with_work(run, project_dir, patch_id)
    run(['half_orm', 'dev', 'patch', 'detach', '--force'])
    run(['git', 'checkout', 'ho-release/0.1.0'])


def _back_to_orphaned(run, branch):
    """The branch as before 2.0.0a7: Patches/detached/ named orphaned/."""
    run(['git', 'checkout', branch])
    run(['git', 'mv', 'Patches/detached', 'Patches/orphaned'])
    run(['git', 'commit', '-m', 'as before 2.0.0a7', '--no-verify'])
    run(['git', 'push', 'origin', branch, '--no-verify'])


@pytest.mark.e2e
@pytest.mark.integration
class TestDetachedDirectoryBefore2_0_0a7:

    def test_migration_renames_the_directory_on_every_branch(self, project_with_release):
        env = project_with_release
        run, project_dir = env['run'], env['project_dir']
        _detach(run, project_dir, '2-old')
        _create_patch_with_work(run, project_dir, '3-active')
        for branch in ('ho-prod', 'ho-release/0.1.0', 'ho-patch/3-active'):
            _back_to_orphaned(run, branch)
        # Each branch keeps its own copy: a change made on the release only
        (project_dir / 'Patches' / 'orphaned' / '2-old' / '02_own.sql').write_text('-- own\n')
        run(['git', 'add', '.'])
        run(['git', 'commit', '-m', 'own copy', '--no-verify'])
        run(['git', 'push', 'origin', 'ho-patch/3-active', '--no-verify'])
        run(['git', 'checkout', 'ho-prod'])

        result = run(['python', '-c', MIGRATE], check=False)

        assert result.returncode == 0, result.stdout + result.stderr
        run(['git', 'fetch', 'origin'])
        for branch in ('ho-prod', 'ho-release/0.1.0', 'ho-patch/3-active'):
            for ref in (branch, f'origin/{branch}'):
                assert _tree(run, ref, 'Patches/orphaned') == [], ref
                assert 'Patches/detached/2-old/01_t.sql' in _tree(
                    run, ref, 'Patches/detached'), ref
        own = 'Patches/detached/2-old/02_own.sql'
        assert own in _tree(run, 'ho-patch/3-active', 'Patches/detached/2-old')
        assert own not in _tree(run, 'ho-release/0.1.0', 'Patches/detached/2-old')
        assert own not in _tree(run, 'ho-prod', 'Patches/detached/2-old')
        assert run(['git', 'status', '--porcelain']).stdout == ''

    def test_attach_takes_the_directory_from_a_branch_frozen_before(self, project_with_release):
        env = project_with_release
        run, project_dir = env['run'], env['project_dir']
        _detach(run, project_dir, '4-frozen')
        # Frozen before 2.0.0a7: the migration renamed the directory on the
        # release, not on the frozen branch, still at Patches/orphaned/.
        _back_to_orphaned(run, 'ho-detached/4-frozen')
        run(['git', 'checkout', 'ho-release/0.1.0'])

        result = run(['half_orm', 'dev', 'release', 'attach-patch', '4-frozen', '--force'],
                     check=False)

        assert result.returncode == 0, result.stdout + result.stderr
        for ref in ('ho-release/0.1.0', 'ho-patch/4-frozen'):
            assert 'Patches/4-frozen/01_t.sql' in _tree(run, ref, 'Patches/4-frozen'), ref
            assert _tree(run, ref, 'Patches/orphaned') == [], ref
            assert _tree(run, ref, 'Patches/detached') == [], ref
