"""constraints.txt: the constraints of a relation, and those no test names."""

from pathlib import Path

from half_orm_dev import constraints


class _Cursor:
    def __init__(self, rows):
        self._rows = rows

    def fetchall(self):
        return self._rows


class _Model:
    "Answers the two catalog queries of render() with the given rows."
    def __init__(self, constraint_rows, not_null_rows):
        self._answers = {'conname': constraint_rows, 'attname': not_null_rows}

    def execute_query(self, query, values):
        assert values == ('blog', 'author')
        key = 'conname' if 'pg_constraint' in query else 'attname'
        return _Cursor(self._answers[key])


AUTHOR = [
    {'conname': 'author_age_check', 'contype': 'c', 'definition': 'CHECK ((age > 0))'},
    {'conname': 'author_name_key', 'contype': 'u', 'definition': 'UNIQUE (name)'},
    {'conname': 'author_pkey', 'contype': 'p', 'definition': 'PRIMARY KEY (id)'},
]
NOT_NULL = [{'attname': 'id'}, {'attname': 'name'}]


def _write_author(tests_dir):
    directory = tests_dir / 'blog' / 'author'
    constraints.write(directory, constraints.render(_Model(AUTHOR, NOT_NULL), 'blog', 'author'))
    return directory / constraints.FILE_NAME


def test_render_lists_the_constraints_and_the_not_null_columns():
    content = constraints.render(_Model(AUTHOR, NOT_NULL), 'blog', 'author')
    assert content == (
        '# Constraints of blog.author, written by half-orm-dev at each patch apply: do not edit.\n'
        'author_age_check\tCHECK ((age > 0))\n'
        'author_name_key\tUNIQUE (name)\n'
        'author_pkey\tPRIMARY KEY (id)\n'
        'NOT NULL\tid, name\n')


def test_a_relation_without_constraints_has_no_file(tmp_path):
    assert constraints.render(_Model([], []), 'blog', 'author') is None
    path = _write_author(tmp_path)
    constraints.write(path.parent, None)
    assert not path.exists()


def test_the_file_is_left_alone_when_nothing_changed(tmp_path):
    path = _write_author(tmp_path)
    before = path.stat().st_mtime_ns
    _write_author(tmp_path)
    assert path.stat().st_mtime_ns == before


def test_obsolete_files_are_removed_and_others_kept(tmp_path):
    kept = _write_author(tmp_path)
    gone = tmp_path / 'blog' / 'post' / constraints.FILE_NAME
    constraints.write(gone.parent, kept.read_text().replace('blog.author', 'blog.post'))
    mine = tmp_path / 'notes' / constraints.FILE_NAME
    mine.parent.mkdir()
    mine.write_text('my own file\n')
    constraints.remove_obsolete(tmp_path, [kept])
    assert kept.exists() and not gone.exists()
    assert mine.exists(), "a file half-orm-dev did not write is not removed"


def test_untested_constraints_are_the_named_ones_no_test_mentions(tmp_path):
    _write_author(tmp_path)
    names = [name for _, name, *_ in constraints.untested(tmp_path)]
    assert names == ['author_age_check', 'author_name_key']   # not the primary key


def test_a_test_that_names_a_constraint_covers_it(tmp_path):
    path = _write_author(tmp_path)
    (path.parent / 'test_blog_author_model.py').write_text(
        "def test_name(tx):\n    with rejected(MODEL, constraint='author_name_key'): ...\n"
        "# author_age_check: not tested, the age comes from the identity provider\n")
    assert constraints.untested(tmp_path) == []


def test_generated_tests_do_not_count(tmp_path):
    path = _write_author(tmp_path)
    (path.parent / 'test_blog_author.py').write_text(
        '"""Basic test file for the blog.author module. DO NOT EDIT\n'
        'author_name_key author_age_check"""\n')
    assert len(constraints.untested(tmp_path)) == 2


def test_the_warning_lists_the_changed_relations_and_counts_the_others(tmp_path):
    author = _write_author(tmp_path)
    post = tmp_path / 'blog' / 'post' / constraints.FILE_NAME
    constraints.write(post.parent, author.read_text().replace('blog.author', 'blog.post'))
    lines = constraints.warning(tmp_path, changed=[post])
    text = '\n'.join(lines)
    assert 'blog.post' in text and 'author_name_key' in text
    assert 'and 2 untested constraint(s) in 1 other relation(s)' in text
    assert lines[0].startswith('⚠ 2 constraint(s)')


def test_no_warning_when_everything_is_tested(tmp_path):
    path = _write_author(tmp_path)
    (path.parent / 'test_model.py').write_text('author_name_key author_age_check')
    assert constraints.warning(tmp_path) == []


def test_without_tests_directory_nothing_is_reported(tmp_path):
    assert constraints.warning(tmp_path / 'tests') == []
