"""
A generated file changed by hand is left as it is, and the version
half-orm-dev would write goes next to it, as <file>.honew (#95): the
generation goes on, `patch merge` refuses while there are any.
"""
import subprocess
from pathlib import Path
from unittest.mock import Mock

from half_orm_dev import generated_tests as gt
from half_orm_dev import modules


def _git_repo(path):
    subprocess.run(['git', 'init', '-q', str(path)], check=True)
    return path


def test_the_honew_is_next_to_the_file():
    assert gt.honew_path('tests/conftest.py') == Path('tests/conftest.py.honew')


def test_a_honew_is_written_for_each_modified_file(tmp_path):
    conftest = tmp_path / 'tests' / 'conftest.py'
    test = tmp_path / 'tests' / 'blog' / 'post' / 'test_blog_post.py'
    for path in (conftest, test):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('# mine\n')

    files = gt.write_honew(tmp_path, {conftest: 'conftest\n', test: 'test\n'})

    assert files == ['tests/blog/post/test_blog_post.py', 'tests/conftest.py']
    assert (tmp_path / 'tests' / 'conftest.py.honew').read_text() == 'conftest\n'
    assert (test.parent / 'test_blog_post.py.honew').read_text() == 'test\n'
    assert conftest.read_text() == '# mine\n'  # left as it is


def test_a_honew_without_reason_is_removed(tmp_path):
    """The file is the generated one again, or its relation was dropped."""
    restored = tmp_path / 'tests' / 'conftest.py.honew'
    dropped = tmp_path / 'tests' / 'blog' / 'old' / 'test_blog_old.py.honew'
    for path in (restored, dropped):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('stale\n')

    assert gt.write_honew(tmp_path, {}) == []
    assert not restored.exists() and not dropped.exists()


def test_the_honew_files_are_excluded_from_git_once(tmp_path):
    _git_repo(tmp_path)
    conftest = tmp_path / 'tests' / 'conftest.py'
    conftest.parent.mkdir()
    conftest.write_text('# mine\n')

    gt.write_honew(tmp_path, {conftest: 'conftest\n'})
    gt.write_honew(tmp_path, {conftest: 'conftest\n'})

    exclude = (tmp_path / '.git' / 'info' / 'exclude').read_text()
    assert exclude.count('*.honew') == 1
    status = subprocess.run(['git', 'status', '--porcelain', '--untracked-files=all'],
                            cwd=tmp_path, capture_output=True, text=True).stdout
    assert 'honew' not in status
    assert not (tmp_path / '.gitignore').exists()  # nothing to commit


def test_outside_git_the_honew_is_written_all_the_same(tmp_path):
    conftest = tmp_path / 'tests' / 'conftest.py'
    conftest.parent.mkdir()
    conftest.write_text('# mine\n')
    assert gt.write_honew(tmp_path, {conftest: 'conftest\n'}) == ['tests/conftest.py']


def test_the_warning_names_the_files_and_what_to_do():
    message = gt.honew_warning(['tests/conftest.py'])
    assert 'tests/conftest.py  →  tests/conftest.py.honew' in message
    assert 'left as they are' in message
    assert 'patch merge` refuses' in message
    assert 'tests/custom_conftest.py' in message


def test_a_modified_conftest_is_reported_with_the_version_to_write(tmp_path):
    repo = Mock(base_dir=str(tmp_path))
    repo.database.model._relations.return_value = []
    conftest = tmp_path / 'tests' / 'conftest.py'
    conftest.parent.mkdir()
    conftest.write_text(gt.render_conftest('blog') + '\n\n@pytest.fixture\ndef mine(): ...\n')

    modified = modules._modified_generated_tests(repo, str(tmp_path / 'blog'), 'blog')

    assert modified == {conftest: gt.render_conftest('blog')}


def test_a_conftest_as_written_is_not_reported(tmp_path):
    repo = Mock(base_dir=str(tmp_path))
    repo.database.model._relations.return_value = []
    conftest = tmp_path / 'tests' / 'conftest.py'
    conftest.parent.mkdir()
    conftest.write_text(gt.render_conftest('blog'))

    assert modules._modified_generated_tests(repo, str(tmp_path / 'blog'), 'blog') == {}
