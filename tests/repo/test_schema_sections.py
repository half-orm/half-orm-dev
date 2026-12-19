"""
Where the data of a release is loaded in its schema: before the indexes,
constraints and triggers, as pg_dump does.
"""
from pathlib import Path
from unittest.mock import Mock

import pytest

from half_orm_dev.schema_restore import SchemaRestore
from half_orm_dev.schema_sections import split_at_post_data


def _object(name, type_, sql):
    return f'--\n-- Name: {name}; Type: {type_}; Schema: public; Owner: -\n--\n\n{sql}\n\n\n'


TABLE = _object('t', 'TABLE', 'CREATE TABLE public.t (id integer);')
KEY = _object('t t_pkey', 'CONSTRAINT', 'ALTER TABLE ONLY public.t ADD PRIMARY KEY (id);')
TRIGGER = _object('t touch', 'TRIGGER', 'CREATE TRIGGER touch ...;')


@pytest.mark.parametrize('type_', [
    'CONSTRAINT', 'FK CONSTRAINT', 'CHECK CONSTRAINT', 'INDEX', 'INDEX ATTACH',
    'TRIGGER', 'RULE', 'POLICY', 'ROW SECURITY', 'STATISTICS', 'EVENT TRIGGER'])
def test_cut_at_the_first_post_data_object(type_):
    before, after = split_at_post_data(TABLE + _object('x', type_, 'X;') + TRIGGER)

    assert 'CREATE TABLE' in before
    assert after.startswith(f'-- Name: x; Type: {type_};')
    assert 'CREATE TRIGGER' in after


def test_nothing_is_lost():
    schema = TABLE + KEY + TRIGGER
    assert ''.join(split_at_post_data(schema)) == schema


def test_a_schema_without_post_data_objects():
    assert split_at_post_data(TABLE) == (TABLE, '')


FAKE = '\n--\n-- Name: x; Type: INDEX; Schema: public; Owner: -\n--\n'


@pytest.mark.parametrize('sql', [
    f'CREATE FUNCTION public.f() AS $${FAKE}$$;',
    f"CREATE FUNCTION public.f() AS $_$ it's $$ {FAKE}$_$;",
    f"COMMENT ON TABLE public.t IS 'it''s {FAKE}';",
    f"COMMENT ON TABLE public.t IS E'it\\'s {FAKE}';",
    f'CREATE TABLE public."a""b{FAKE}" (id integer);',
    f"CREATE TABLE public.a$b$c (x text DEFAULT '$b$ {FAKE}');",
])
def test_a_text_that_looks_like_a_header_is_not_one(sql):
    before, after = split_at_post_data(_object('f', 'FUNCTION', sql) + KEY)

    assert sql in before
    assert after.startswith('-- Name: t t_pkey; Type: CONSTRAINT;')


def test_the_snapshot_is_loaded_in_the_order_of_pg_dump(tmp_path):
    schema, data = tmp_path / 'schema-1.0.0.sql', tmp_path / 'data-1.0.0.sql'
    schema.write_text(TABLE + KEY + TRIGGER)
    data.write_text('COPY public.t (id) FROM stdin;\n1\n\\.\n')
    repo, scripts = Mock(), []
    repo.database_name = 'test_database'
    repo.model.execute_query.return_value = []
    repo.database.execute_pg_command.side_effect = (
        lambda *args: scripts.append(Path(args[args.index('-f') + 1]).read_text()))

    SchemaRestore(repo)._restore_snapshot(schema, data)

    positions = [scripts[0].index(text) for text in (
        'CREATE TABLE public.t', 'COPY public.t', 'ADD PRIMARY KEY', 'CREATE TRIGGER',
        'REFRESH MATERIALIZED VIEW', 'half_orm_meta-updates.sql')]
    assert positions == sorted(positions)
