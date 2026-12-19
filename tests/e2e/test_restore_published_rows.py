"""
A release is restored with the rows it published.

The data was loaded after the whole schema: it fired the triggers and was
checked against the foreign keys. `patch apply`, `clone` and `restore` then
gave other rows than the published ones, with exit code 0, or failed.
"""
import pytest

from tests.e2e.conftest import pg_port, run_cmd

TOUCH = """
CREATE TABLE public.account (id int PRIMARY KEY, name text, updated_at timestamptz);
INSERT INTO public.account VALUES (1, 'a', '2020-01-01 00:00:00+00');
CREATE FUNCTION public.touch() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN NEW.updated_at := now(); RETURN NEW; END $$;
CREATE TRIGGER touch BEFORE INSERT OR UPDATE ON public.account
FOR EACH ROW EXECUTE FUNCTION public.touch();
"""
AUDIT = """
CREATE TABLE public.{table} (id int PRIMARY KEY);
CREATE TABLE public.{table}_log ({key}account_id int);
CREATE FUNCTION public.{table}_audit() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN INSERT INTO public.{table}_log (account_id) VALUES (NEW.id); RETURN NULL; END $$;
CREATE TRIGGER audit AFTER INSERT ON public.{table}
FOR EACH ROW EXECUTE FUNCTION public.{table}_audit();
INSERT INTO public.{table} VALUES (1), (2);
"""
SEARCH_PATH = """
CREATE TABLE public.setting (value int);
INSERT INTO public.setting VALUES (3);
CREATE TABLE public.event (id int);
CREATE FUNCTION public.read_setting() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN PERFORM value FROM setting; RETURN NEW; END $$;
CREATE TRIGGER read_setting BEFORE INSERT ON public.event
FOR EACH ROW EXECUTE FUNCTION public.read_setting();
INSERT INTO public.event VALUES (1);
"""
CYCLE = """
CREATE TABLE public.team (id int PRIMARY KEY, leader_id int);
CREATE TABLE public.member (id int PRIMARY KEY, team_id int REFERENCES public.team (id));
INSERT INTO public.team VALUES (1, 1);
INSERT INTO public.member VALUES (1, 1);
ALTER TABLE public.team ADD FOREIGN KEY (leader_id) REFERENCES public.member (id);
"""
MATVIEWS = """
CREATE TABLE public.sale (id int PRIMARY KEY, amount int);
INSERT INTO public.sale VALUES (1, 10), (2, 20);
CREATE MATERIALIZED VIEW public."Z total" AS SELECT sum(amount) AS total FROM public.sale;
CREATE MATERIALIZED VIEW public.a_double AS SELECT total * 2 AS double FROM public."Z total";
"""

# What each query must give, published then restored.
PUBLISHED = {
    "SELECT updated_at = '2020-01-01 00:00:00+00' FROM public.account": 't',
    'SELECT account_id FROM public.plain_log ORDER BY 1': '1\n2',
    'SELECT id, account_id FROM public.keyed_log ORDER BY 1': '1|1\n2|2',
    'SELECT id FROM public.event': '1',
    'SELECT leader_id, team_id FROM public.team, public.member': '1|1',
    'SELECT total, double FROM public."Z total", public.a_double': '30|60',
    "SELECT count(*) FROM pg_trigger WHERE NOT tgisinternal"
    " AND tgrelid IN ('public.account'::regclass, 'public.plain'::regclass,"
    " 'public.keyed'::regclass, 'public.event'::regclass)": '4',
}


def _rows(env, database):
    return {
        query: run_cmd(
            ['psql', '-X', '-U', env['db_user'], '-h', 'localhost', '-d', database,
             '-tAc', query], env=env['env']).stdout.strip()
        for query in PUBLISHED}


@pytest.mark.e2e
def test_the_restored_rows_are_the_published_ones(project_with_release, e2e_databases):
    env = project_with_release
    run, project_dir = env['run'], env['project_dir']

    run(['half_orm', 'dev', 'patch', 'create', '1-rows'])
    directory = project_dir / 'Patches' / '1-rows'
    for number, sql in enumerate((
            TOUCH, AUDIT.format(table='plain', key=''),
            AUDIT.format(table='keyed', key='id serial PRIMARY KEY, '),
            SEARCH_PATH, CYCLE, MATVIEWS)):
        (directory / f'{number:02}.sql').write_text(sql)
    run(['half_orm', 'dev', 'patch', 'apply'])
    assert _rows(env, env['db_name']) == PUBLISHED
    run(['git', 'add', '-A'])
    run(['git', 'commit', '--no-verify', '-m', 'rows'])
    run(['half_orm', 'dev', 'patch', 'merge', '--force'])
    run(['half_orm', 'dev', 'release', 'promote', 'prod'])

    # patch apply of the next release
    run(['half_orm', 'dev', 'release', 'create', 'minor'])
    run(['half_orm', 'dev', 'patch', 'create', '2-next'])
    run(['half_orm', 'dev', 'patch', 'apply'])
    assert _rows(env, env['db_name']) == PUBLISHED

    # restore
    run(['half_orm', 'dev', 'restore', '0.1.0'])
    assert _rows(env, env['db_name']) == PUBLISHED

    # clone
    clone_db = f"{env['db_name']}_clone"
    e2e_databases.append(clone_db)
    config_dir = env['work_dir'] / 'clone_config'
    config_dir.mkdir()
    (config_dir / clone_db).write_text(
        f"[database]\nname = {clone_db}\nuser = {env['db_user']}\n"
        f"password = {env['db_password']}\nhost = localhost\nport = {pg_port()}\n")
    clone_work_dir = env['work_dir'] / 'clone'
    clone_work_dir.mkdir()
    run_cmd(['half_orm', 'dev', 'clone', str(env['git_origin']), '--database-name', clone_db,
             '--user', env['db_user'], '--password', env['db_password']],
            cwd=clone_work_dir, env={**env['env'], 'HALFORM_CONF_DIR': str(config_dir)})
    assert _rows(env, clone_db) == PUBLISHED
