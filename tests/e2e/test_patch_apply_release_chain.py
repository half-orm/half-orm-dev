"""
End-to-end tests: `patch apply` rebuilds the release of the patch (#73).

With 0.0.1 and 0.1.0 in preparation, a patch of 0.1.0 is applied on
production, then the staged patches of 0.0.1, then those of 0.1.0: not only
those of the smallest release in preparation.
"""

import pytest

pytestmark = pytest.mark.e2e


def _merged_patch(run, project_dir, release, patch_id, sql):
    run(['git', 'checkout', f'ho-release/{release}'])
    run(['half_orm', 'dev', 'patch', 'create', patch_id])
    (project_dir / 'Patches' / patch_id / '01.sql').write_text(sql)
    applied = run(['half_orm', 'dev', 'patch', 'apply'], check=False)
    assert applied.returncode == 0, applied.stdout + applied.stderr
    run(['git', 'add', '-A'])
    run(['git', 'commit', '-q', '-m', patch_id])
    merged = run(['half_orm', 'dev', 'patch', 'merge'], input_text='y\n', check=False)
    assert merged.returncode == 0, merged.stdout + merged.stderr


def _tables(env):
    return env['run'](['psql', '-X', '-Atc',
                       "select string_agg(tablename, ' ' order by tablename) "
                       "from pg_tables where schemaname = 'public'",
                       env['db_name']]).stdout.strip()


@pytest.mark.integration
class TestPatchApplyReleaseChain:

    def test_patch_of_the_minor_release(self, initialized_project):
        env = initialized_project
        run, project_dir, package = env['run'], env['project_dir'], env['db_name']
        run(['git', 'checkout', 'ho-prod'])
        run(['half_orm', 'dev', 'release', 'create', 'patch'])
        run(['half_orm', 'dev', 'release', 'create', 'minor'])
        _merged_patch(run, project_dir, '0.1.0', '2-feature',
                      'CREATE TABLE public.feature (id INT PRIMARY KEY);')

        # The scenario of #73: 0.0.1 holds no patch yet
        run(['git', 'checkout', 'ho-release/0.1.0'])
        run(['half_orm', 'dev', 'patch', 'create', '4-next'])
        run(['half_orm', 'dev', 'patch', 'apply'])
        assert _tables(env) == 'feature'
        assert run(['git', 'status', '--porcelain']).stdout == ''
        assert (project_dir / package / 'public' / 'feature.py').exists()

        # 0.0.1 holds a patch of its own (patch merge propagates
        # Patches/staged/1-fix): replayed before those of 0.1.0
        _merged_patch(run, project_dir, '0.0.1', '1-fix',
                      'CREATE TABLE public.fix (id INT PRIMARY KEY);')
        run(['git', 'checkout', 'ho-patch/4-next'])
        run(['half_orm', 'dev', 'patch', 'apply'])
        assert _tables(env) == 'feature fix'
