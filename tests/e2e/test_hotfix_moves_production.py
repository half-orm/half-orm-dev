"""
End-to-end tests: a hotfix is the new production (#67).

After `release promote hotfix` of 0.1.0.post1:
- `.hop/model/` holds schema- and data-0.1.0.post1.sql, and schema.sql points
  to them, on ho-prod and on the release in preparation;
- a patch of the release in preparation, and of a release created after the
  hotfix, is applied on a database that has the fix;
- a second hotfix reopens 0.1.0 from v0.1.0.post1 and keeps the first fix.
"""

import os

import pytest

pytestmark = pytest.mark.e2e


def _columns(env, table):
    return env['run'](['psql', '-Atc',
                       f"select string_agg(column_name, ' ' order by column_name) "
                       f"from information_schema.columns where table_name = '{table}'",
                       env['db_name']]).stdout.strip()


def _merged_patch(env, release, patch_id, sql):
    run, project_dir = env['run'], env['project_dir']
    run(['git', 'checkout', f'ho-release/{release}'])
    run(['half_orm', 'dev', 'patch', 'create', patch_id])
    (project_dir / 'Patches' / patch_id / '01.sql').write_text(sql)
    run(['half_orm', 'dev', 'patch', 'apply'])
    run(['git', 'add', '-A'])
    run(['git', 'commit', '-q', '-m', patch_id])
    result = run(['half_orm', 'dev', 'patch', 'merge'], input_text='y\n', check=False)
    assert result.returncode == 0, result.stdout + result.stderr


def _hotfix(env, patch_id, sql):
    run = env['run']
    run(['git', 'checkout', 'ho-prod'])
    run(['half_orm', 'dev', 'release', 'hotfix'])
    _merged_patch(env, '0.1.0', patch_id, sql)
    run(['git', 'checkout', 'ho-release/0.1.0'])
    run(['half_orm', 'dev', 'release', 'promote', 'hotfix'])


@pytest.fixture
def hotfixed(initialized_project):
    """0.1.0 in production, 0.2.0 in preparation, hotfix 0.1.0.post1 promoted."""
    env = initialized_project
    run = env['run']
    run(['git', 'checkout', 'ho-prod'])
    run(['half_orm', 'dev', 'release', 'create', 'minor'])
    _merged_patch(env, '0.1.0', '1-initial', 'CREATE TABLE public.initial (id INT);')
    run(['git', 'checkout', 'ho-release/0.1.0'])
    run(['half_orm', 'dev', 'release', 'promote', 'prod'])
    run(['git', 'checkout', 'ho-prod'])
    run(['half_orm', 'dev', 'release', 'create', 'minor'])
    _hotfix(env, '2-fix', 'ALTER TABLE public.initial ADD COLUMN fixed BOOLEAN;')
    return env


@pytest.mark.integration
class TestHotfixMovesProduction:

    def test_schema_of_the_hotfix_is_production(self, hotfixed):
        env = hotfixed
        run, model = env['run'], env['project_dir'] / '.hop' / 'model'
        for branch in ('ho-prod', 'ho-release/0.2.0'):
            run(['git', 'checkout', branch])
            assert os.readlink(model / 'schema.sql') == 'schema-0.1.0.post1.sql', branch
            assert (model / 'data-0.1.0.post1.sql').exists(), branch
            assert (model / 'schema-0.1.0.sql').exists(), branch

    def test_releases_start_from_the_hotfix(self, hotfixed):
        env = hotfixed
        run = env['run']
        # The release in preparation when the hotfix was promoted
        run(['git', 'checkout', 'ho-release/0.2.0'])
        run(['half_orm', 'dev', 'patch', 'create', '3-next'])
        run(['half_orm', 'dev', 'patch', 'apply'])
        assert _columns(env, 'initial') == 'fixed id'
        # A release created after the hotfix
        run(['git', 'checkout', 'ho-prod'])
        run(['half_orm', 'dev', 'release', 'create', 'patch'])
        run(['git', 'checkout', 'ho-release/0.1.1'])
        run(['half_orm', 'dev', 'patch', 'create', '4-patch'])
        run(['half_orm', 'dev', 'patch', 'apply'])
        assert _columns(env, 'initial') == 'fixed id'

    def test_second_hotfix_keeps_the_first(self, hotfixed):
        env = hotfixed
        run, model = env['run'], env['project_dir'] / '.hop' / 'model'
        _hotfix(env, '5-fix-again', 'ALTER TABLE public.initial ADD COLUMN again BOOLEAN;')

        run(['git', 'checkout', 'ho-prod'])
        assert os.readlink(model / 'schema.sql') == 'schema-0.1.0.post2.sql'
        schema = (model / 'schema-0.1.0.post2.sql').read_text()
        assert 'fixed boolean' in schema and 'again boolean' in schema
        assert 'v0.1.0.post2' in run(['git', 'ls-remote', '--tags', 'origin']).stdout
