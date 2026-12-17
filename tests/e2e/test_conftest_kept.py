"""
tests/conftest.py is kept as half-orm-dev wrote it: the tests need it.

A conftest.py never changed since `init` (an older version) is rewritten
with the current template, which brings the tx / atx fixtures; the
project's fixtures go in tests/custom_conftest.py, which it imports; a
conftest.py changed by hand stops `patch apply`.
"""
import pytest

from half_orm_dev import generated_tests


@pytest.mark.e2e
def test_conftest_rewritten_extended_and_protected(project_with_release):
    env = project_with_release
    run = env['run']
    project_dir = env['project_dir']
    db = env['db_name']
    conftest = project_dir / 'tests' / 'conftest.py'

    # ── A conftest.py of an older version, never changed: rewritten
    run(['half_orm', 'dev', 'patch', 'create', '1-author'])
    conftest.write_text(generated_tests.previous_conftest_templates()[3].format(
        package_name=db, hop_release='2.0.0-a6'))
    (project_dir / 'Patches' / '1-author' / '01_author.sql').write_text(
        "CREATE TABLE author (id SERIAL PRIMARY KEY, name TEXT NOT NULL UNIQUE);\n")
    run(['half_orm', 'dev', 'patch', 'apply'])
    written = conftest.read_text()
    assert generated_tests.fingerprint_is_valid(written)
    assert 'def tx():' in written

    # ── The project's fixtures, in tests/custom_conftest.py
    (project_dir / 'tests' / 'custom_conftest.py').write_text(
        "import pytest\n\n\n@pytest.fixture\ndef alice_name():\n    return 'alice'\n")
    (project_dir / 'tests' / 'public' / 'author' / 'test_public_author_model.py').write_text(
        "from half_orm.testing import rejected\n"
        f"from {db} import MODEL\n"
        f"from {db}.public.author import Author\n\n\n"
        "def test_two_authors_cannot_share_a_name(tx, alice_name):\n"
        "    Author(name=alice_name).ho_insert()\n"
        "    with rejected(MODEL, constraint='author_name_key'):\n"
        "        Author(name=alice_name).ho_insert()\n")
    tested = run(['pytest', '-q', 'tests/public/author/test_public_author_model.py'], check=False)
    assert tested.returncode == 0, tested.stdout + tested.stderr

    # ── Changed by hand: patch apply stops and names it
    conftest.write_text(written + "\n\n@pytest.fixture\ndef mine():\n    return 1\n")
    refused = run(['half_orm', 'dev', 'patch', 'apply'], check=False)
    output = refused.stdout + refused.stderr
    assert refused.returncode != 0, output
    assert 'tests/conftest.py' in output and 'custom_conftest.py' in output, output

    # ── Deleted, it is written again
    conftest.unlink()
    run(['half_orm', 'dev', 'patch', 'apply'])
    assert conftest.read_text() == written
