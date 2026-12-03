"""
End-to-end tests: staging servers (#69).

- `clone --staging` makes a read-only server recorded in an uncommitted
  .hop/staging;
- on it, `upgrade` takes the release candidates as targets, applies only
  the patches the database lacks (a non-idempotent CREATE TABLE replayed
  would fail), checks out the candidate, and `rollback` returns to a
  previous candidate;
- a production server never sees the candidates;
- `upgrade --from-dump` replaces the staging database with a dump of
  production, saved first, then upgrades it; a production server refuses it.
"""

import os

import pytest

from tests.e2e.conftest import run_cmd, pg_port

pytestmark = pytest.mark.e2e


def _merged_patch(run, project_dir, release, patch_id, sql):
    run(['git', 'checkout', f'ho-release/{release}'])
    run(['half_orm', 'dev', 'patch', 'create', patch_id])
    (project_dir / 'Patches' / patch_id / '01.sql').write_text(sql)
    applied = run(['half_orm', 'dev', 'patch', 'apply'], check=False)
    assert applied.returncode == 0, applied.stdout + applied.stderr
    run(['git', 'add', '-A'])
    run(['git', 'commit', '-q', '-m', patch_id])
    result = run(['half_orm', 'dev', 'patch', 'merge'], input_text='y\n', check=False)
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.fixture
def servers(initialized_project, e2e_databases):
    """0.1.0 in production; 0.1.1 with candidates rc1 (table a) and rc2
    (table b); a staging and a production server cloned at 0.1.0."""
    env = initialized_project
    run, project_dir, work_dir = env['run'], env['project_dir'], env['work_dir']
    run(['git', 'checkout', 'ho-prod'])
    run(['half_orm', 'dev', 'release', 'create', 'minor'])
    _merged_patch(run, project_dir, '0.1.0', '1-base',
                  'CREATE TABLE public.base (id INT PRIMARY KEY, label TEXT);')
    run(['half_orm', 'dev', 'release', 'promote', 'prod'])
    run(['git', 'checkout', 'ho-prod'])
    run(['half_orm', 'dev', 'release', 'create', 'patch'])
    _merged_patch(run, project_dir, '0.1.1', '2-a', 'CREATE TABLE public.a (id INT);')
    run(['half_orm', 'dev', 'release', 'promote', 'rc'])
    _merged_patch(run, project_dir, '0.1.1', '3-b', 'CREATE TABLE public.b (id INT);')
    run(['half_orm', 'dev', 'release', 'promote', 'rc'])

    conf_dir = work_dir.parent / '.half_orm_servers'
    conf_dir.mkdir(exist_ok=True)
    server_env = {**os.environ, **env['env'], 'HALFORM_CONF_DIR': str(conf_dir)}
    servers = {}
    for kind in ('staging', 'production'):
        db = f"{env['db_name']}_{kind}"
        e2e_databases.append(db)
        (conf_dir / db).write_text(
            f"[database]\nname = {db}\nuser = {env['db_user']}\nhost = localhost\n"
            f"port = {pg_port()}\npassword = {env['db_password']}\nproduction = True\n")
        result = run_cmd(
            ['half_orm', 'dev', 'clone', str(env['git_origin']), '--database-name', db,
             '--user', env['db_user'], '--password', env['db_password'],
             '--dest-dir', kind, f'--{kind}'],
            cwd=str(work_dir), env=server_env, input_text='y\n', check=False)
        assert result.returncode == 0, result.stdout + result.stderr
        directory = work_dir / kind

        def run_on(cmd, input_text=None, check=True, _dir=directory):
            return run_cmd(cmd, cwd=str(_dir), env=server_env, input_text=input_text, check=check)
        servers[kind] = {'db': db, 'dir': directory, 'run': run_on}
    servers['dev'] = env
    yield servers
    for kind in ('staging', 'production'):
        db = servers[kind]['db']
        snapshots = run_cmd(['psql', '-Atc', f"select datname from pg_database "
                                             f"where datname like '{db}_hop_snap_%'", 'postgres'],
                            env=server_env, check=False).stdout.split()
        for snapshot in snapshots:
            run_cmd(['dropdb', '--if-exists', '--force', snapshot], env=server_env, check=False)


def _psql(server, sql):
    return server['run'](['psql', '-X', '-At', '-v', 'ON_ERROR_STOP=1', '-d', server['db'],
                          '-c', sql]).stdout.strip()


def _tables(server):
    return _psql(server, "select string_agg(tablename, ' ' order by tablename) "
                         "from pg_tables where schemaname = 'public'")


def _version(server):
    return _psql(server, 'select major, minor, patch, pre_release, pre_release_num '
                         'from "half_orm_meta.view".hop_last_release')


def _upgrade(server, *args, check=True):
    result = server['run'](['half_orm', 'dev', 'upgrade', '--yes', *args], check=False)
    if check:
        assert result.returncode == 0, result.stdout + result.stderr
    return result


@pytest.mark.integration
class TestStagingServer:

    def test_staging_is_read_only_and_uncommitted(self, servers):
        staging = servers['staging']
        assert (staging['dir'] / '.hop' / 'staging').exists()
        assert staging['run'](['git', 'status', '--porcelain']).stdout == ''
        result = staging['run'](['git', 'commit', '--allow-empty', '-m', 'x'], check=False)
        assert result.returncode != 0

    def test_upgrade_through_the_candidates(self, servers):
        staging = servers['staging']
        _upgrade(staging, '--skip-backup', '--to-release', '0.1.1-rc1')
        assert _tables(staging) == 'a base'
        assert _version(staging) == '0|1|1|rc|1'
        assert staging['run'](['git', 'branch', '--show-current']).stdout.strip() == \
            'ho-prod-0.1.1-rc1'

        # rc2 adds b only: replaying 2-a would fail (CREATE TABLE a)
        _upgrade(staging, '--skip-backup')
        assert _tables(staging) == 'a b base'
        assert _version(staging) == '0|1|1|rc|2'

        dev = servers['dev']
        dev['run'](['git', 'checkout', 'ho-release/0.1.1'])
        dev['run'](['half_orm', 'dev', 'release', 'promote', 'prod'], input_text='y\n')
        _upgrade(staging, '--skip-backup')
        assert _version(staging) == '0|1|1||'
        assert staging['run'](['git', 'branch', '--show-current']).stdout.strip() == \
            'ho-prod-0.1.1'

    def test_production_never_sees_the_candidates(self, servers):
        production = servers['production']
        result = _upgrade(production, '--dry-run')
        assert 'rc' not in result.stdout
        assert 'already at latest' in result.stdout

    def test_rollback_to_a_previous_candidate(self, servers):
        staging = servers['staging']
        _upgrade(staging, '--to-release', '0.1.1-rc1')
        _upgrade(staging)  # snapshot of 0.1.1-rc1
        assert _version(staging) == '0|1|1|rc|2'

        result = staging['run'](['half_orm', 'dev', 'rollback', '--yes'], check=False)

        assert result.returncode == 0, result.stdout + result.stderr
        assert _version(staging) == '0|1|1|rc|1'
        assert _tables(staging) == 'a base'
        assert staging['run'](['git', 'branch', '--show-current']).stdout.strip() == \
            'ho-prod-0.1.1-rc1'


@pytest.mark.integration
class TestUpgradeFromDump:

    def test_staging_gets_production_data_then_upgrades(self, servers, tmp_path):
        staging, production = servers['staging'], servers['production']
        _psql(production, "insert into public.base values (1, 'from production')")
        _upgrade(staging, '--skip-backup', '--to-release', '0.1.1-rc1')
        _psql(staging, "insert into public.base values (2, 'staging only')")
        dump = tmp_path / 'prod.sql'
        production['run'](['pg_dump', '--no-owner', '--no-privileges', '-f', str(dump),
                           production['db']])

        result = _upgrade(staging, '--from-dump', str(dump))

        assert 'saved' in result.stdout
        assert _psql(staging, 'select label from public.base order by id') == 'from production'
        assert _tables(staging) == 'a b base'
        assert _version(staging) == '0|1|1|rc|2'
        # The staging database before the dump, kept for rollback
        snapshots = _psql(staging, f"select datname from pg_database "
                                   f"where datname = '{staging['db']}_hop_snap_0_1_1_rc1'")
        assert snapshots == f"{staging['db']}_hop_snap_0_1_1_rc1"

    def test_production_refuses_a_dump(self, servers, tmp_path):
        production = servers['production']
        dump = tmp_path / 'prod.sql'
        production['run'](['pg_dump', '--no-owner', '--no-privileges', '-f', str(dump),
                           production['db']])
        _psql(production, "insert into public.base values (3, 'kept')")

        result = _upgrade(production, '--from-dump', str(dump), check=False)

        assert result.returncode != 0
        assert 'staging servers only' in result.stdout + result.stderr
        assert _psql(production, 'select count(*) from public.base') == '1'
