"""
End-to-end tests: a production server upgrades to a hotfix (#68).

- `release promote hotfix` creates ho-prod-X.Y.Z.postN, records X.Y.Z.postN
  in the database, deletes the ho-staged/* branches of the hotfix and says
  you are on ho-prod;
- `upgrade` on a production clone applies the hotfix and records it, even
  when its half_orm_meta predates the 'post' extension; a second `upgrade`
  has nothing to do;
- `rollback` returns to a previous hotfix;
- half_orm_meta orders X.Y.Z-rcN < X.Y.Z < X.Y.Z.postN, numbers as numbers.
"""

import pytest

from tests.e2e.test_production_workflow import production_environment  # noqa: F401

pytestmark = pytest.mark.e2e

OLD_HALF_ORM_META = """
ALTER TABLE half_orm_meta.hop_release DROP CONSTRAINT hop_release_pre_release_check;
ALTER TABLE half_orm_meta.hop_release ADD CONSTRAINT hop_release_pre_release_check
    CHECK (pre_release = ANY (ARRAY['alpha', 'beta', 'rc', '']));
"""


def _psql(run, db, sql):
    return run(['psql', '-X', '-At', '-v', 'ON_ERROR_STOP=1', '-d', db, '-c', sql]).stdout.strip()


def _last_release(run, db):
    return _psql(run, db, 'select major, minor, patch, pre_release, pre_release_num '
                          'from "half_orm_meta.view".hop_last_release')


def _hotfix(run_dev, project_dir, patch_id, sql):
    run_dev(['git', 'checkout', 'ho-prod'])
    run_dev(['half_orm', 'dev', 'release', 'hotfix'])
    run_dev(['half_orm', 'dev', 'patch', 'create', patch_id])
    (project_dir / 'Patches' / patch_id / '01.sql').write_text(sql)
    run_dev(['half_orm', 'dev', 'patch', 'apply'])
    run_dev(['git', 'add', '-A'])
    run_dev(['git', 'commit', '-q', '-m', patch_id])
    run_dev(['half_orm', 'dev', 'patch', 'merge'], input_text='y\n')
    run_dev(['git', 'checkout', 'ho-release/0.1.1'])
    return run_dev(['half_orm', 'dev', 'release', 'promote', 'hotfix'])


@pytest.mark.integration
class TestUpgradeToHotfix:

    def test_promote_hotfix_publishes_a_production_branch(self, production_environment):
        env = production_environment
        run_dev, dev = env['run_dev'], env['dev_env']
        result = _hotfix(run_dev, dev['project_dir'], '10-fix',
                         'ALTER TABLE public.users ADD COLUMN fixed BOOLEAN;')

        heads = run_dev(['git', 'ls-remote', '--heads', 'origin']).stdout
        assert 'ho-prod-0.1.1.post1' in heads
        assert 'ho-staged/10-fix' not in heads and 'ho-release/0.1.1' not in heads
        assert 'You are on ho-prod' in result.stdout
        assert 'back on' not in result.stdout
        assert run_dev(['git', 'branch', '--show-current']).stdout.strip() == 'ho-prod'
        assert _last_release(run_dev, dev['db_name']) == '0|1|1|post|1'

    def test_upgrade_applies_the_hotfix_once(self, production_environment):
        env = production_environment
        run_dev, run_prod, db = env['run_dev'], env['run_prod'], env['prod_db_name']
        _hotfix(run_dev, env['dev_env']['project_dir'], '10-fix',
                'ALTER TABLE public.users ADD COLUMN fixed BOOLEAN;')
        # A production database from before the 'post' extension
        _psql(run_prod, db, OLD_HALF_ORM_META)

        result = run_prod(['half_orm', 'dev', 'upgrade', '--skip-backup', '--yes'], check=False)

        assert result.returncode == 0, result.stdout + result.stderr
        assert _psql(run_prod, db, "select count(*) from information_schema.columns "
                                   "where table_name = 'users' and column_name = 'fixed'") == '1'
        assert _last_release(run_prod, db) == '0|1|1|post|1'
        again = run_prod(['half_orm', 'dev', 'upgrade', '--skip-backup', '--yes'], check=False)
        assert again.returncode == 0, again.stdout + again.stderr
        assert _last_release(run_prod, db) == '0|1|1|post|1'
        assert _psql(run_prod, db, "select count(*) from half_orm_meta.hop_release "
                                   "where pre_release = 'post'") == '1'


@pytest.mark.integration
class TestLastReleaseOrder:

    def test_rc_final_post_numbers(self, initialized_project):
        env = initialized_project
        run, db = env['run'], env['db_name']
        # The updates run on a new database, and again without harm
        from half_orm_dev.database import HALF_ORM_META_UPDATES
        run(['psql', '-X', '-q', '-v', 'ON_ERROR_STOP=1', '-d', db, '-f', HALF_ORM_META_UPDATES])

        def insert(pre, num):
            _psql(run, db, f"insert into half_orm_meta.hop_release (major, minor, patch, "
                           f"pre_release, pre_release_num) values (1, 0, 0, '{pre}', '{num}')")

        insert('rc', '1')
        assert _last_release(run, db) == '1|0|0|rc|1'
        insert('', '')
        assert _last_release(run, db) == '1|0|0||'
        insert('rc', '2')  # a late candidate does not hide the release
        assert _last_release(run, db) == '1|0|0||'
        insert('post', '9')
        insert('post', '10')
        assert _last_release(run, db) == '1|0|0|post|10'


@pytest.mark.integration
class TestRollbackToHotfix:

    def test_rollback_returns_to_the_previous_hotfix(self, production_environment):
        env = production_environment
        run_dev, run_prod, db = env['run_dev'], env['run_prod'], env['prod_db_name']
        project_dir = env['dev_env']['project_dir']
        try:
            _hotfix(run_dev, project_dir, '10-fix', 'ALTER TABLE public.users ADD COLUMN fixed BOOLEAN;')
            run_prod(['half_orm', 'dev', 'upgrade', '--yes'])
            _hotfix(run_dev, project_dir, '11-fix', 'ALTER TABLE public.users ADD COLUMN again BOOLEAN;')
            run_prod(['half_orm', 'dev', 'upgrade', '--yes'])  # snapshot of 0.1.1.post1
            assert _last_release(run_prod, db) == '0|1|1|post|2'

            result = run_prod(['half_orm', 'dev', 'rollback', '--yes'], check=False)

            assert result.returncode == 0, result.stdout + result.stderr
            assert 'Warning' not in result.stdout + result.stderr
            assert _last_release(run_prod, db) == '0|1|1|post|1'
            assert run_prod(['git', 'branch', '--show-current']).stdout.strip() == 'ho-prod-0.1.1.post1'
            assert _psql(run_prod, db, "select count(*) from information_schema.columns "
                                       "where table_name = 'users' and column_name = 'again'") == '0'
        finally:
            for snapshot in (f'{db}_hop_snap_0_1_1', f'{db}_hop_snap_0_1_1_post1'):
                run_prod(['dropdb', '--if-exists', '--force', snapshot], check=False)
