"""
The generated test of a relation is kept as half-orm-dev wrote it (#76).

It starts with directives formatters respect, and carries a fingerprint.
`patch apply` rewrites a file of a version written before fingerprints,
formatting aside (the migration of existing projects); a file changed by
hand is left as it is, the version half-orm-dev writes going next to it as
<file>.honew (#95); deleted, the file is written again.
"""
import pytest

from half_orm_dev import generated_tests


@pytest.mark.e2e
def test_generated_test_is_checked_and_rewritten(project_with_release):
    env = project_with_release
    run = env['run']
    project_dir = env['project_dir']
    db = env['db_name']

    run(['half_orm', 'dev', 'patch', 'create', '1-author'])
    (project_dir / 'Patches' / '1-author' / '01_author.sql').write_text(
        "CREATE TABLE author (id SERIAL PRIMARY KEY, name TEXT);\n")
    run(['half_orm', 'dev', 'patch', 'apply'])

    test_file = project_dir / 'tests' / 'public' / 'author' / 'test_public_author.py'
    written = test_file.read_text()
    assert written.startswith('# fmt: off\n# isort: skip_file\n# ruff: noqa\n')
    assert generated_tests.fingerprint_is_valid(written)

    # ── A file of a version before fingerprints, reformatted: rewritten
    old = generated_tests.previous_templates()[-1].format(
        package_name=db, module=f'{db}.public.author', class_name='Author')
    test_file.write_text(old.replace("'Fkeys'", '"Fkeys"') + '\n')
    run(['half_orm', 'dev', 'patch', 'apply'])
    assert test_file.read_text() == written

    # ── Changed by hand: patch apply goes on, and writes the .honew (#95)
    test_file.write_text(written + '\n\ndef test_mine():\n    assert True\n')
    applied = run(['half_orm', 'dev', 'patch', 'apply'])
    output = applied.stdout + applied.stderr
    assert 'tests/public/author/test_public_author.py.honew' in output, output
    assert 'def test_mine' in test_file.read_text(), "the file is left as it is"
    honew = test_file.with_name(test_file.name + '.honew')
    assert honew.read_text() == written

    # ── Deleted, it is written again, and the .honew goes
    test_file.unlink()
    run(['half_orm', 'dev', 'patch', 'apply'])
    assert test_file.read_text() == written
    assert not honew.exists()
