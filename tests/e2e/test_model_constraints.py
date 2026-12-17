"""
The model of a patch is tested first (#83).

`patch apply` writes tests/<schema>/<table>/constraints.txt, the constraints
of each table, and lists the named ones no test mentions: a reminder, never
a refusal. The patch README says where those tests go, and the generated
conftest gives them a transaction rolled back per test (tx).
"""
import pytest


@pytest.mark.e2e
def test_constraints_file_and_warning(project_with_release):
    env = project_with_release
    run = env['run']
    project_dir = env['project_dir']
    db = env['db_name']

    run(['half_orm', 'dev', 'patch', 'create', '1-author'])
    readme = (project_dir / 'Patches' / '1-author' / 'README.md').read_text()
    assert '## Tests of the model' in readme

    (project_dir / 'Patches' / '1-author' / '01_author.sql').write_text(
        "CREATE TABLE author (\n"
        "    id SERIAL PRIMARY KEY,\n"
        "    name TEXT NOT NULL UNIQUE,\n"
        "    age INT CHECK (age > 0)\n"
        ");\n")
    applied = run(['half_orm', 'dev', 'patch', 'apply'])

    # ── The trace of the model, next to the generated test
    tests_dir = project_dir / 'tests' / 'public' / 'author'
    trace = (tests_dir / 'constraints.txt').read_text()
    assert 'author_name_key\tUNIQUE (name)' in trace
    assert 'author_age_check\tCHECK ((age > 0))' in trace
    assert 'author_pkey\tPRIMARY KEY (id)' in trace
    assert 'NOT NULL\tid, name' in trace

    # ── The reminder: both named constraints, not the primary key
    output = applied.stdout
    assert 'not tested' in output, output
    assert 'author_name_key' in output and 'author_age_check' in output, output
    assert 'author_pkey' not in output.split('not tested', 1)[1], output

    # ── Tests of the model, with the generated tx fixture
    (tests_dir / 'test_public_author_model.py').write_text(
        "from half_orm.testing import rejected\n"
        f"from {db} import MODEL\n"
        f"from {db}.public.author import Author\n"
        "\n\n"
        "def test_two_authors_cannot_share_a_name(tx):\n"
        "    Author(name='alice').ho_insert()\n"
        "    with rejected(MODEL, constraint='author_name_key'):\n"
        "        Author(name='alice').ho_insert()\n"
        "\n\n"
        "def test_an_age_is_positive(tx):\n"
        "    with rejected(MODEL, constraint='author_age_check'):\n"
        "        Author(name='bob', age=0).ho_insert()\n")
    again = run(['half_orm', 'dev', 'patch', 'apply'])
    assert 'not tested' not in again.stdout, again.stdout
    assert (tests_dir / 'constraints.txt').read_text() == trace

    # ── The merge runs them; the rows they wrote are gone
    run(['git', 'add', '.'])
    run(['git', 'commit', '-m', 'author and the tests of its model'])
    merged = run(['half_orm', 'dev', 'patch', 'merge'], input_text='y\n')
    assert 'not tested' not in merged.stdout, merged.stdout
    assert 'Tests passed' in merged.stdout, merged.stdout
