"""Undefined names in the project's code: only pyflakes' certain errors (#77)."""

import subprocess

from half_orm_dev import undefined_names as un

TRENDING = '''
class Post:
    @classmethod
    def trending(cls, days):
        return MODEL.execute_function('blog.get_trending_posts', dayz)
'''


def _names(found):
    return [item.message for item in found]


def test_undefined_names_are_found():
    found = un.check_source(TRENDING, 'blog/blog/post.py')
    assert _names(found) == ["undefined name 'MODEL'", "undefined name 'dayz'"]
    assert str(found[0]) == "blog/blog/post.py:5: undefined name 'MODEL'"


def test_a_local_used_before_assignment_and_an_undefined_export():
    source = "__all__ = ['missing']\n\ndef f():\n    x = 1\n    def g():\n        print(y)\n        y = 2\n"
    messages = _names(un.check_source(source, 'm.py'))
    assert "undefined name 'missing' in __all__" in messages
    assert any("'y'" in message for message in messages)


def test_unused_imports_and_style_are_left_out():
    assert un.check_source('import os\nimport sys\nx=1\n', 'm.py') == []


def test_string_annotations_are_checked():
    assert _names(un.check_source("def f(x: 'UUID'):\n    pass\n", 'm.py')) == [
        "undefined name 'UUID'"]


def test_noqa_skips_the_line():
    source = ("def f():\n"
              "    return injected  # noqa: F821\n"
              "def g():\n"
              "    return other  # noqa\n"
              "def h():\n"
              "    return third  # noqa: E501\n")
    assert _names(un.check_source(source, 'm.py')) == ["undefined name 'third'"]


def test_a_syntax_error_is_not_this_check_s_business():
    assert un.check_source('def f(:\n', 'm.py') == []


def _repo(tmp_path):
    subprocess.run(['git', 'init', '-q', str(tmp_path)], check=True)
    return tmp_path


def test_the_repository_tracked_and_new_files_not_ignored(tmp_path):
    repo = _repo(tmp_path)
    (repo / '.gitignore').write_text('build/\n')
    (repo / 'pkg').mkdir()
    (repo / 'pkg' / 'post.py').write_text(TRENDING)
    (repo / 'build').mkdir()
    (repo / 'build' / 'gen.py').write_text('print(nowhere)\n')
    found = un.check_repository(repo)
    assert {item.path for item in found} == {'pkg/post.py'}


def test_staged_files_are_checked_as_staged(tmp_path):
    repo = _repo(tmp_path)
    (repo / 'post.py').write_text(TRENDING)
    subprocess.run(['git', 'add', 'post.py'], cwd=repo, check=True)
    (repo / 'post.py').write_text('x = 1\n')       # fixed, but not staged
    assert len(un.check_staged(repo)) == 2


def test_outside_a_git_repository_nothing_is_checked(tmp_path):
    assert un.check_repository(tmp_path) == []


def test_the_report_and_the_merge_error():
    found = un.check_source(TRENDING, 'blog/blog/post.py')
    lines = un.report(found)
    assert lines[0].startswith('⚠ Undefined names')
    assert "  blog/blog/post.py:5: undefined name 'MODEL'" in lines
    assert un.report([]) == []
    message = str(un.UndefinedNamesError(found))
    assert 'not merged' in message and "undefined name 'dayz'" in message
    assert '# noqa: F821' in message


def test_main_always_exits_0(tmp_path, monkeypatch, capsys):
    repo = _repo(tmp_path)
    (repo / 'post.py').write_text(TRENDING)
    subprocess.run(['git', 'add', 'post.py'], cwd=repo, check=True)
    monkeypatch.chdir(repo)
    assert un.main(['--staged']) == 0
    assert "undefined name 'MODEL'" in capsys.readouterr().err
