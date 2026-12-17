"""
The generated test of a relation is kept as half-orm-dev wrote it (#76).

It starts with directives formatters respect, and carries a fingerprint.
`patch apply` rewrites a file of a version written before fingerprints,
formatting aside (the migration of existing projects), and stops, naming
it, on a file changed by hand; deleted, the file is written again.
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

    # ── Changed by hand: patch apply stops and names it
    test_file.write_text(written + '\n\ndef test_mine():\n    assert True\n')
    module = project_dir / db / 'public' / 'author.py'
    module_before = module.read_text()
    refused = run(['half_orm', 'dev', 'patch', 'apply'], check=False)
    output = refused.stdout + refused.stderr
    assert refused.returncode != 0, output
    assert 'tests/public/author/test_public_author.py' in output, output
    assert 'delete the generated file' in output, output
    assert 'def test_mine' in test_file.read_text(), "the file is left as it is"
    assert module.read_text() == module_before

    # ── Deleted, it is written again
    test_file.unlink()
    run(['half_orm', 'dev', 'patch', 'apply'])
    assert test_file.read_text() == written
