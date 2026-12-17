"""The generated test of a relation: directives, fingerprint, and the
versions written before fingerprints, formatting aside (#76)."""

import pytest

from half_orm_dev import generated_tests as gt

ARGS = ('blog.blog.post', 'Post', 'blog')


def _render():
    return gt.render(*ARGS)


def _formatted(text):
    "What ruff / black / isort did to the files: quotes, blank lines, import order."
    text = text.replace("'Fkeys'", '"Fkeys"').replace('    \n', '\n')
    lines = text.split('\n')
    imports = [line for line in lines if line.startswith(('from ', 'import '))]
    if len(imports) == 2:
        first = lines.index(imports[0])
        second = lines.index(imports[1])
        lines[first], lines[second] = lines[second], lines[first]
        lines.insert(second + 1, '')
    return '\n'.join(lines).rstrip('\n') + '\n'


def test_the_file_starts_with_the_directives_and_the_fingerprint():
    lines = _render().split('\n')
    assert lines[:3] == ['# fmt: off', '# isort: skip_file', '# ruff: noqa']
    assert lines[3].startswith(gt.FINGERPRINT_PREFIX)
    assert gt.fingerprint_is_valid(_render())


def test_line_endings_do_not_change_the_fingerprint():
    assert gt.fingerprint_is_valid(_render().replace('\n', '\r\n'))


def test_a_missing_file_is_written(tmp_path):
    assert gt.state(tmp_path / 'test.py', *ARGS) == 'write'


def test_the_file_as_written_is_kept(tmp_path):
    path = tmp_path / 'test.py'
    path.write_text(_render())
    assert gt.state(path, *ARGS) == 'keep'


def test_a_fingerprinted_file_of_another_template_is_rewritten(tmp_path):
    "The template changed since: half-orm-dev updates its test."
    path = tmp_path / 'test.py'
    path.write_text(gt.render(*ARGS, source=gt.previous_templates()[0]))
    assert gt.fingerprint_is_valid(path.read_text())
    assert gt.state(path, *ARGS) == 'write'


@pytest.mark.parametrize('index', range(len(gt.previous_templates())))
def test_a_reformatted_file_of_a_version_before_fingerprints_is_rewritten(tmp_path, index):
    source = gt.previous_templates()[index]
    path = tmp_path / 'test.py'
    path.write_text(_formatted(source.format(
        package_name='blog', module='blog.blog.post', class_name='Post')))
    assert gt.state(path, *ARGS) == 'write'


def test_an_added_test_makes_the_file_modified(tmp_path):
    path = tmp_path / 'test.py'
    path.write_text(_render() + '\n\ndef test_mine():\n    assert True\n')
    assert gt.state(path, *ARGS) == 'modified'


def test_an_old_version_with_an_added_test_is_modified(tmp_path):
    path = tmp_path / 'test.py'
    old = gt.previous_templates()[-1].format(
        package_name='blog', module='blog.blog.post', class_name='Post')
    path.write_text(old + '\n\ndef test_mine():\n    assert True\n')
    assert gt.state(path, *ARGS) == 'modified'


def test_a_fingerprinted_file_reformatted_is_modified(tmp_path):
    "Its fingerprint no longer matches: half-orm-dev did not write it so."
    path = tmp_path / 'test.py'
    path.write_text(_render().replace("'Fkeys'", '"Fkeys"'))
    assert gt.state(path, *ARGS) == 'modified'


def test_generated_files_are_recognized():
    assert gt.is_generated(_render())
    assert gt.is_generated(gt.previous_templates()[0].format(
        package_name='blog', module='blog.blog.post', class_name='Post'))
    assert not gt.is_generated('from blog import MODEL\n\ndef test_mine(): ...\n')


def test_the_error_names_the_files_and_the_two_fixes():
    message = str(gt.ModifiedGeneratedTestsError(['tests/blog/post/test_blog_post.py']))
    assert 'tests/blog/post/test_blog_post.py' in message
    assert 'move what you added to another file' in message
    assert 'tests/custom_conftest.py' in message
    assert 'replace the file with its .honew' in message


# ── tests/conftest.py ─────────────────────────────────────────────────────

def test_the_conftest_is_fingerprinted_and_imports_custom_conftest():
    text = gt.render_conftest('blog')
    assert text.startswith('# fmt: off\n# isort: skip_file\n# ruff: noqa\n')
    assert gt.fingerprint_is_valid(text)
    assert 'from custom_conftest import *' in text
    assert 'def tx():' in text and 'async def atx():' in text


def test_the_conftest_as_written_is_kept(tmp_path):
    path = tmp_path / 'conftest.py'
    path.write_text(gt.render_conftest('blog'))
    assert gt.conftest_state(path, 'blog') == 'keep'


@pytest.mark.parametrize('index', range(len(gt.previous_conftest_templates())))
def test_a_conftest_never_changed_since_init_is_rewritten(tmp_path, index):
    "Whatever version wrote it, and reformatted or not."
    source = gt.previous_conftest_templates()[index]
    path = tmp_path / 'conftest.py'
    path.write_text(source.format(package_name='blog', hop_release='0.17.2')
                    .replace('"session"', "'session'"))
    assert gt.conftest_state(path, 'blog') == 'write'


def test_a_conftest_with_fixtures_added_is_modified(tmp_path):
    source = gt.previous_conftest_templates()[-1]
    path = tmp_path / 'conftest.py'
    path.write_text(source.format(package_name='blog', hop_release='2.0.0-a8')
                    + '\n\n@pytest.fixture\ndef mine():\n    return 1\n')
    assert gt.conftest_state(path, 'blog') == 'modified'


def test_the_conftest_of_another_package_is_modified(tmp_path):
    path = tmp_path / 'conftest.py'
    path.write_text(gt.previous_conftest_templates()[-1].format(
        package_name='other', hop_release='2.0.0-a8'))
    assert gt.conftest_state(path, 'blog') == 'modified'
