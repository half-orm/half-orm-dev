"""
A new module starts with an empty Fkeys in the class-level developer zone,
and its docstring says where the aliases go.

Before, the zone was empty and the docstring (half_orm's repr) said to
copy/paste the Fkeys dictionary without saying where: pasted right after the
docstring, outside the marks, the aliases were erased by the next generation.
"""
import inspect
import string
from collections import defaultdict

from half_orm import utils
from half_orm.relation import Relation

import half_orm_dev.modules as _mod

_assemble = _mod.__dict__['__assemble_module_template']
_get_fkeys = _mod.__dict__['__get_fkeys']


def _module(path):
    "The module generated at `path`, with blanks for the generated parts."
    template = _assemble(str(path))
    return string.Formatter().vformat(template, (), defaultdict(str, class_name='Post'))


def _zone(text):
    "The class-level developer zone of a module."
    return _mod._user_code_zones(text)[1]


def test_a_new_module_has_an_empty_fkeys_in_its_zone(tmp_path):
    text = _module(tmp_path / 'post.py')
    assert _zone(text) == '    Fkeys = {\n    }\n'
    assert f'    {utils.BEGIN_CODE}    Fkeys = {{\n    }}\n    {utils.END_CODE}' in text


def test_aliases_added_to_it_are_kept(tmp_path):
    path = tmp_path / 'post.py'
    text = _module(path).replace(
        '    Fkeys = {\n',
        "    Fkeys = {\n        'fk_author': 'post_author_id_fkey',\n")
    path.write_text(text)
    assert "'fk_author': 'post_author_id_fkey'" in _zone(_module(path))


def test_an_existing_module_without_fkeys_is_not_changed(tmp_path):
    path = tmp_path / 'post.py'
    text = _module(tmp_path / 'new.py').replace(_mod.NEW_CLASS_ATTRIBUTES, '')
    path.write_text(text)
    assert _zone(_module(path)) == ''


def test_the_empty_fkeys_reads_as_no_alias(tmp_path):
    path = tmp_path / 'post.py'
    path.write_text("class Post:\n" + _mod.NEW_CLASS_ATTRIBUTES)
    assert _get_fkeys(None, 'Post', str(path)) == {}


def test_a_module_with_only_the_empty_fkeys_is_pristine(tmp_path):
    "Deleting it, when its relation is dropped, loses nothing."
    path = tmp_path / 'post.py'
    path.write_text(_module(tmp_path / 'new.py'))
    assert _mod._module_is_pristine(str(path)) is True


def test_an_alias_in_it_is_not_pristine(tmp_path):
    path = tmp_path / 'post.py'
    path.write_text(_module(tmp_path / 'new.py').replace(
        '    Fkeys = {\n', "    Fkeys = {\n        'fk_author': 'post_author_id_fkey',\n"))
    assert _mod._module_is_pristine(str(path)) is False


def test_the_docstring_says_where_the_aliases_go():
    doc = f"    Some relation.\n{_mod._FKEYS_USAGE_HALF_ORM}\n\n    Fkeys = {{\n    }}"
    result = _mod._point_fkeys_to_the_zone(doc)
    assert _mod._FKEYS_USAGE in result
    assert _mod._FKEYS_USAGE_HALF_ORM not in result


def test_half_orm_still_words_it_this_way():
    "If half_orm rewords its repr, the replacement silently stops: say so."
    assert _mod._FKEYS_USAGE_HALF_ORM.strip() in inspect.getsource(Relation.__repr__)
