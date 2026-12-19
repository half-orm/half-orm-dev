#!/usr/bin/env python3
#-*- coding: utf-8 -*-
# pylint: disable=invalid-name, protected-access

"""
Generates/Patches/Synchronizes a hop Python package with a PostgreSQL database
with the `hop` command.

Initiate a new project and repository with the `hop create <project_name>` command.
The <project_name> directory should not exist when using this command.

In the dbname directory generated, the hop command helps you patch, test and
deal with CI.

TODO:
On the 'devel' or any private branch hop applies patches if any, runs tests.
On the 'main' or 'master' branch, hop checks that your git repo is in sync with
the remote origin, synchronizes with devel branch if needed and tags your git
history with the last release applied.
"""

import importlib
import inspect
import os
import re
import shutil
import sys
import time
import re as _re
from keyword import iskeyword
from pathlib import Path
from typing import Any

from half_orm.pg_meta import camel_case

from half_orm_dev import constraints, generated_tests
from half_orm_dev.errors import HalfORMDevError
from half_orm.model_errors import UnknownRelation
from half_orm.sql_adapter import SQL_ADAPTER

from half_orm import utils
from .utils import TEMPLATE_DIRS, hop_version

def read_template(file_name):
    "helper"
    with open(os.path.join(TEMPLATE_DIRS, file_name), encoding='utf-8') as file_:
        return file_.read()

NO_APAPTER = {}
HO_DATACLASSES = []
HO_DATACLASSES_IMPORTS = set()
HO_TYPEDICTS: list = []
HO_TYPEDICTS_IMPORTS: set = set()
HO_BASECLASSES: list = []
HO_BASECLASSES_DICT_NAMES: set = set()
INIT_MODULE_TEMPLATE = read_template('init_module_template')
MODULE_TEMPLATE_1 = read_template('module_template_1')
MODULE_TEMPLATE_2 = read_template('module_template_2')
MODULE_TEMPLATE_3 = read_template('module_template_3')
WARNING_TEMPLATE = read_template('warning')
SQL_ADAPTER_TEMPLATE = read_template('sql_adapter')
SKIP = re.compile('[A-Z]')
# The constraints files written by the current generate().
CONSTRAINTS_FILES = []
# The generated tests changed by hand, of the last generate() (#95)
HONEW_FILES = []

# The class-level developer zone of a new module: an empty Fkeys laid out
# like the one of the docstring, so its lines are copied in as they are.
# (Its braces are escaped with the rest of the zone before formatting.)
NEW_CLASS_ATTRIBUTES = "    Fkeys = {\n    }\n"

MODULE_FORMAT = (
    "{rt1}" +
    "{bc_}{global_user_s_code}{ec_}" +
    "{rt2}" +
    "    {bc_}{user_s_class_attr}    {ec_}" +
    "{rt3}\n        " +
    "{bc_}{user_s_code}")
AP_EPILOG = """"""
INIT_PY = '__init__.py'
CONFTEST_PY = 'conftest.py'
DO_NOT_REMOVE = [INIT_PY]
TEST_PREFIX = 'test_'
TEST_SUFFIX = '.py'

MODEL = None


def _to_valid_identifier(name: str) -> str:
    """Return a valid Python identifier from a PostgreSQL relation/schema name.

    Rules applied in order:
    - Non-alphanumeric characters (except '_') → replaced by '_'
    - Starts with a digit → prefixed with '_'
    - Python keyword → suffixed with '_'
    """
    sanitized = _re.sub(r'[^a-zA-Z0-9_]', '_', name)
    if sanitized and sanitized[0].isdigit():
        sanitized = f'_{sanitized}'
    if iskeyword(sanitized):
        sanitized = f'{sanitized}_'
    return sanitized


def _safe_identifier(name: str) -> str:
    """Return `name` if it can be written as a Python identifier, else a
    sanitized form of it.

    Schema, relation and constraint names are read from the database, and
    PostgreSQL accepts anything in a quoted name -- a quote, a slash, a
    newline. Written as they are into a class statement, an attribute or a
    path, they are code or a directory of the database's choosing rather than
    a name. A name that already is an identifier is returned untouched, so
    what is generated for an ordinary schema does not change.
    """
    name = str(name)
    if name.isidentifier() and not iskeyword(name):
        return name
    return _to_valid_identifier(name) or '_'


def _docstring_safe(text: str) -> str:
    """Escape `text` so that it can only ever be the content of a
    triple-quoted docstring.

    Relation and column comments end up in the docstring of the generated
    class. A comment holding three quotes used to close it, and the rest of
    the comment became statements of the class body, run at import. The
    backslash is escaped first: it would otherwise undo the escaping of the
    quotes -- and was already turning a comment such as `C:\new` into a
    line break.
    """
    return str(text).replace('\\', '\\\\').replace('"""', '\\"\\"\\"')


def __get_test_directory_path(schema_name, table_name, base_dir):
    """
    Calculate the test directory path for a given schema and table.

    Args:
        schema_name: PostgreSQL schema name (e.g., 'public')
        table_name: PostgreSQL table name (e.g., 'user_profiles')
        base_dir: Project base directory path

    Returns:
        Path: tests/schema_name/table_name/

    Example:
        __get_test_directory_path('public', 'user_profiles', '/path/to/project')
        # Returns: Path('/path/to/project/tests/public/user_profiles')
    """
    base_path = Path(base_dir)
    tests_dir = base_path / 'tests'

    # Convert schema name: dots to underscores, keep original underscores
    schema_dir_name = schema_name.replace('.', '_')

    # Table name: keep underscores as-is
    table_dir_name = table_name

    return tests_dir / schema_dir_name / table_dir_name


def __get_test_file_path(schema_name, table_name, base_dir, package_name):
    """
    Calculate the complete test file path for a given schema and table.

    Args:
        schema_name: PostgreSQL schema name (e.g., 'public')
        table_name: PostgreSQL table name (e.g., 'user_profiles')
        base_dir: Project base directory path
        package_name: Python package name

    Returns:
        Path: Complete path to test file

    Example:
        __get_test_file_path('public', 'user_profiles', '/path', 'mydb')
        # Returns: Path('/path/tests/public/user_profiles/test_public_user_profiles.py')
    """
    test_dir = __get_test_directory_path(schema_name, table_name, base_dir)

    # Convert schema and table names for filename
    schema_file_name = schema_name.replace('.', '_')
    table_file_name = table_name

    # Construct filename: test_<schema>_<table>.py
    test_filename = f"{TEST_PREFIX}{schema_file_name}_{table_file_name}{TEST_SUFFIX}"

    return test_dir / test_filename


def __get_full_class_name(schemaname, relationname):
    schemaname = ''.join([elt.capitalize() for elt in schemaname.split('.')])
    relationname = ''.join([elt.capitalize() for elt in relationname.split('_')])
    # Every generated class name is built on this one: DC_*, BC_*, *Dict.
    return _safe_identifier(f'{schemaname}{relationname}')


def __get_dataclass_name(relation) -> str:
    """Name of the DC_* class of `relation`.

    Same formula as Relation._ho_dataclass_name(), through
    __get_full_class_name so that the result is always an identifier.
    """
    return f'DC_{__get_full_class_name(*list(relation._t_fqrn)[1:])}'


def __attribute_line(indent: str, attr_name: str, statement: str) -> str:
    """Return `statement`, or a comment in its place when `attr_name` cannot
    be an attribute.

    The name is shown through repr(): a name holding a line break must not
    get to end the comment it is quoted in.
    """
    if attr_name.isidentifier() and not iskeyword(attr_name):
        return f'{indent}{statement}'
    return f'{indent}# FIX ME! {attr_name!r} is not a valid identifier in Python.'


def __get_field_desc(field_name, field):
    #TODO: REFACTOR
    sql_type = field._metadata['fieldtype']
    field_desc = SQL_ADAPTER.get(sql_type)
    if field_desc is None:
        if not NO_APAPTER.get(sql_type):
            NO_APAPTER[sql_type] = 0
        NO_APAPTER[sql_type] += 1
        field_desc = Any
    if field_desc.__module__ != 'builtins':
        HO_DATACLASSES_IMPORTS.add(field_desc.__module__)
        ext = 'Any'
        if hasattr(field_desc, '__name__'):
            ext = field_desc.__name__
        field_desc = f'{field_desc.__module__}.{ext}'
    else:
        field_desc = field_desc.__name__
    if field._metadata['fieldtype'][0] == '_':
        value = 'dataclasses.field(default_factory=list)'
    else:
        value = 'dataclasses.field(default=None)'
        field_desc = f'Optional[{field_desc}]'
    field_desc = f'{field_desc} = {value}'
    field_desc = f"    {field_name}: {field_desc}"
    error = utils.check_attribute_name(field_name)
    if error:
        field_desc = f'# {field_desc} FIX ME! {error}'
    return field_desc


def __gen_dataclass(relation, fkeys):
    rel = relation()
    dc_name = __get_dataclass_name(relation)
    fields = []
    post_init = ['    def __post_init__(self) -> None:']
    for field_name, field in rel._ho_fields.items():
        fields.append(__get_field_desc(field_name, field))
        post_init.append(f'        self.{field_name}: Optional[Field] = None')

    # Invert user-defined aliases: constraint_name → alias
    aliases = {constraint: alias for alias, constraint in fkeys.items() if alias != ''}
    for constraint_name, fkey in rel._ho_fkeys.items():
        if constraint_name in aliases:
            attr_name = aliases[constraint_name]
        elif constraint_name.startswith('_reverse_fkey_'):
            attr_name = 'rfk_' + constraint_name[len('_reverse_fkey_'):]
        else:
            attr_name = 'fk_' + constraint_name
        try:
            fk_fqrn = list(fkey()._t_fqrn)
            fdc_name = f'DC_{__get_full_class_name(fk_fqrn[1], fk_fqrn[2])}'
        except Exception:
            fdc_name = dc_name  # fallback: host class
        # A constraint may be named anything, and so may an alias.
        post_init.append(__attribute_line(
            '        ', attr_name, f"self.{attr_name} = {fdc_name}"))
    return '\n'.join([f'@dataclasses.dataclass\nclass {dc_name}(DC_Relation):'] + fields + post_init)


def __get_type_annotation(field) -> tuple:
    """Return (type_str, extra_imports) for a TypedDict field annotation.

    Array types (SQL prefix '_') map to List[T].
    """
    sql_type = field._metadata['fieldtype']
    is_array = sql_type.startswith('_')
    base_sql_type = sql_type[1:] if is_array else sql_type

    py_type = SQL_ADAPTER.get(base_sql_type)
    imports: set = set()

    if py_type is None or py_type is Any:
        type_str = 'Any'
    elif py_type.__module__ != 'builtins':
        imports.add(py_type.__module__)
        name = py_type.__name__ if hasattr(py_type, '__name__') else 'Any'
        type_str = f'{py_type.__module__}.{name}'
    else:
        type_str = py_type.__name__

    if is_array:
        return f'List[{type_str}]', imports
    return type_str, imports


def __json_scalar_type(sql_type_name: str) -> str:
    """Map a JSON schema scalar type name to a Python type string.

    Updates HO_TYPEDICTS_IMPORTS as needed.
    """
    py_type = SQL_ADAPTER.get(sql_type_name.lower())
    if py_type is None or py_type is Any:
        return 'Any'
    if py_type.__module__ != 'builtins':
        HO_TYPEDICTS_IMPORTS.add(py_type.__module__)
        name = py_type.__name__ if hasattr(py_type, '__name__') else 'Any'
        return f'{py_type.__module__}.{name}'
    return py_type.__name__


def __gen_json_typedicts(name_prefix: str, schema) -> tuple:
    """Recursively generate TypedDict classes from a Field.json_schema structure.

    Returns (class_strings, top_class_name).
    class_strings are in dependency order (nested classes before the class using them).

    YAML value conventions:
        scalar string  → SQL type name  (e.g. 'text', 'integer', 'uuid')
        [scalar]       → List[T]
        [dict]         → List[NestedDict]
        dict           → NestedDict
    """
    if not isinstance(schema, dict):
        return [], 'Any'

    classes = []
    fields = []

    for key, val in schema.items():
        # The keys come from a column comment. One that is not an identifier
        # cannot be a TypedDict field, and written as it is would be a
        # statement of the class body.
        if not isinstance(key, str) or not key.isidentifier() or iskeyword(key):
            fields.append(
                f"    # FIX ME! {key!r} is not a valid identifier in Python.")
            continue
        if isinstance(val, str):
            type_str = __json_scalar_type(val)
            fields.append(f"    {key}: Optional[{type_str}]")
        elif isinstance(val, list) and len(val) == 1:
            item = val[0]
            if isinstance(item, str):
                inner = __json_scalar_type(item)
                fields.append(f"    {key}: Optional[List[{inner}]]")
            elif isinstance(item, dict):
                child_prefix = name_prefix + ''.join(w.capitalize() for w in key.split('_'))
                nested, child_name = __gen_json_typedicts(child_prefix, item)
                classes.extend(nested)
                fields.append(f"    {key}: Optional[List['{child_name}']]")
            else:
                fields.append(f"    {key}: Optional[Any]")
        elif isinstance(val, dict):
            child_prefix = name_prefix + ''.join(w.capitalize() for w in key.split('_'))
            nested, child_name = __gen_json_typedicts(child_prefix, val)
            classes.extend(nested)
            fields.append(f"    {key}: Optional['{child_name}']")
        else:
            fields.append(f"    {key}: Optional[Any]")

    class_name = f'{name_prefix}Dict'
    if not any(not line.lstrip().startswith('#') for line in fields):
        # Nothing but comments, or nothing at all: a class needs a statement.
        fields.append('    pass')
    body = '\n'.join(fields)
    classes.append(f'class {class_name}(TypedDict, total=False):\n{body}')
    return classes, class_name


def __gen_typedict(relation, fkeys) -> list:
    """Generate TypedDict class(es) for a relation.

    Returns a list of class strings: nested JSON TypedDicts first, then the main class.
    Only database columns are included — FK accessor attributes are not part of a row dict.
    json/jsonb fields with a json_schema generate nested TypedDict classes.
    """
    rel = relation()
    t_qrn = list(rel._t_fqrn)[1:]
    dict_class_name = f'{__get_full_class_name(*t_qrn)}Dict'

    extra_classes = []
    fields = []
    for field_name, field in rel._ho_fields.items():
        json_schema = getattr(field, 'json_schema', None)
        if json_schema is not None and isinstance(json_schema, dict):
            field_cc = ''.join(w.capitalize() for w in field_name.split('_'))
            json_classes, top_name = __gen_json_typedicts(
                f'{dict_class_name[:-4]}{field_cc}', json_schema
            )
            extra_classes.extend(json_classes)
            type_str = top_name
        else:
            type_str, imports = __get_type_annotation(field)
            HO_TYPEDICTS_IMPORTS.update(imports)
        line = f"    {field_name}: Optional[{type_str}]"
        error = utils.check_attribute_name(field_name)
        if error:
            line = f"# {line}  # FIX ME! {error}"
        fields.append(line)

    body = '\n'.join(fields) if fields else '    pass'
    main_class = f'class {dict_class_name}(TypedDict, total=False):\n{body}'
    return extra_classes + [main_class]


def __gen_typedicts(package_dir: str, package_name: str) -> None:
    with open(os.path.join(package_dir, "ho_typeddicts.py"), "w", encoding='utf-8') as file_:
        file_.write(f"# TypedDicts for {package_name}\n\n")
        file_.write("from __future__ import annotations\n")
        file_.write("from typing import TypedDict, Optional, List, Any\n")
        td_imports = sorted(HO_TYPEDICTS_IMPORTS)
        for mod in td_imports:
            file_.write(f"import {mod}\n")
        file_.write("\n")
        for td in HO_TYPEDICTS:
            file_.write(f"\n{td}\n")


class UncommittedModulesError(HalfORMDevError):
    """generate() would delete modules holding work git cannot give back."""

    def __init__(self, modules):
        self.modules = sorted(modules)
        listed = "\n".join(f"  • {module}" for module in self.modules)
        super().__init__(
            "These modules correspond to no relation in the database, and hold "
            "code that git cannot give back:\n"
            f"{listed}\n\n"
            "Generating the package would delete them, so nothing was modified.\n"
            "A module whose table is created by a patch not applied here (another "
            "patch, or this one not applied yet) is in this case. Before retrying:\n"
            "  - commit the work, if it belongs to this branch;\n"
            "  - or move the file out of the package, to bring it back later;\n"
            "  - or apply the patch that creates the relation first.")


def _module_is_pristine(module_path) -> bool:
    """True if the module holds generated code only, so deleting it loses
    nothing. A file that is not a generated module at all counts as not
    pristine: nothing is known about what it holds."""
    try:
        zones = _user_code_zones(utils.read(module_path))
    except (OSError, ValueError, IndexError):
        return False
    global_code, class_attr, body = zones
    # The empty Fkeys a new module starts with is generated, not written.
    class_attr = class_attr.replace(NEW_CLASS_ATTRIBUTES, '', 1)
    return not any(zone.strip() for zone in (global_code, class_attr, body))


def _module_is_committed(repo, relative_path) -> bool:
    """True if git can give the file back after deletion. Anything that
    cannot be answered - no repository, git failing - counts as False, so
    the caller errs on the side of keeping the file."""
    hgit = getattr(repo, 'hgit', None)
    if hgit is None:
        return False
    try:
        return hgit.file_is_committed(relative_path)
    except Exception:  # pylint: disable=broad-except
        return False


def _obsolete_files(package_dir, expected):
    """Files that __update_init_files would delete: under the package's
    subdirectories, matching no expected module (same rules as
    __get_modules_list)."""
    obsolete = []
    for dir_, _, files in os.walk(package_dir):
        if dir_ == package_dir:
            continue
        if re.findall(SKIP, dir_.replace(package_dir, '')):
            continue
        for file_ in files:
            if re.findall(SKIP, file_):
                continue
            path_ = os.path.join(dir_, file_)
            if (path_ not in expected and file_ not in DO_NOT_REMOVE
                    and path_.find('__pycache__') == -1):
                obsolete.append(path_)
    return obsolete


def _check_obsolete_modules(repo, package_dir, expected):
    """Refuse to go on when deleting the obsolete modules would lose work.

    A module is deleted when its relation is absent from the database. The
    database is not always a superset of the package: `patch apply` rebuilds
    it from the production baseline, so a module written for a table created
    by another patch matches no relation. Its deletion is safe only if the
    module holds generated code only, or if git can give it back.

    Raises:
        UncommittedModulesError: listing the modules whose work would be lost
    """
    at_risk = [
        os.path.relpath(path_, repo.base_dir)
        for path_ in _obsolete_files(package_dir, expected)
        if not _module_is_pristine(path_)
        and not _module_is_committed(repo, os.path.relpath(path_, repo.base_dir))
    ]
    if at_risk:
        raise UncommittedModulesError(at_risk)


def __get_modules_list(dir, files_list, files):
    all_ = []
    for file_ in files:
        if re.findall(SKIP, file_):
            continue
        path_ = os.path.join(dir, file_)
        if path_ not in files_list and file_ not in DO_NOT_REMOVE:
            if path_.find('__pycache__') == -1:
                # Warn user - file does not correspond to a relation in the database
                sys.stderr.write(f"WARNING: '{path_}' does not correspond to a relation. Removing.\n")
            os.remove(path_)
            continue
        if (re.findall('.py$', file_) and
                file_ != INIT_PY and
                file_ != '__pycache__'):
            all_.append(file_.replace('.py', ''))
    all_.sort()
    return all_


def __update_init_files(package_dir, files_list, warning):
    """Update __all__ lists in __init__ files.
    """
    for dir, _, files in os.walk(package_dir):
        if dir == package_dir:
            continue
        reldir = dir.replace(package_dir, '')
        if re.findall(SKIP, reldir):
            continue
        all_ = __get_modules_list(dir, files_list, files)
        dirs = next(os.walk(dir))[1]

        if len(all_) == 0 and dirs == ['__pycache__']:
            shutil.rmtree(dir)
        else:
            with open(os.path.join(dir, INIT_PY), 'w', encoding='utf-8') as init_file:
                init_file.write(f'"""{warning}"""\n\n')
                all_ = ",\n    ".join([f"'{elt}'" for elt in all_])
                init_file.write(f'__all__ = [\n    {all_}\n]\n')

def __get_fkeys(repo, class_name, module_path):
    """Read the Fkeys dict from the module file using AST, without importing.

    Importing via importlib requires the project package to be on sys.path,
    which is not guaranteed during `hop migrate`.  Parsing with ast reads
    directly from the file on disk regardless of installation state.
    """
    if not os.path.exists(module_path):
        return {}
    try:
        import ast
        source = utils.read(module_path)
        tree = ast.parse(source)
        for node in ast.walk(tree):
            if isinstance(node, ast.ClassDef) and node.name == class_name:
                for stmt in node.body:
                    if (isinstance(stmt, ast.Assign)
                            and len(stmt.targets) == 1
                            and isinstance(stmt.targets[0], ast.Name)
                            and stmt.targets[0].id == 'Fkeys'):
                        return ast.literal_eval(stmt.value)
    except Exception as e:
        print(
            f"  ⚠  Could not read existing Fkeys aliases from {module_path}: {e}\n"
            f"  Any developer-authored aliases for {class_name} will be reset to defaults.",
            file=sys.stderr
        )
    return {}


# The sentence of half_orm's repr, as it lands in the docstring (4 spaces),
# and what the docstring says instead: where the aliases go.
_FKEYS_USAGE_HALF_ORM = (
    "    Copy/paste the Fkeys dictionary and replace the key with the alias "
    "you want to use instead.")
_FKEYS_USAGE = (
    "    Copy the aliases you need into the Fkeys of the class, between the "
    "PLACE YOUR CODE marks below.")


def _point_fkeys_to_the_zone(documentation: str) -> str:
    """Say in the docstring where the Fkeys aliases go.

    half_orm's repr, which the docstring is made of, says to copy/paste the
    Fkeys dictionary, without saying where: pasted outside the marks, the
    aliases are overwritten by the next generation. Left as it is if half_orm
    words it otherwise.
    """
    return documentation.replace(_FKEYS_USAGE_HALF_ORM, _FKEYS_USAGE)


def __apply_fkey_aliases_to_doc(documentation: str, rel, existing_fkeys: dict) -> str:
    """Replace the Fkeys block in the docstring using the developer's aliases.

    For each constraint already aliased in existing_fkeys the alias is preserved.
    New constraints (not yet aliased) fall back to the default rfk_/fk_ name.
    This prevents spurious diffs when generate() runs automatically on branches
    where the developer has already defined aliases.
    """
    import re
    if not rel._ho_fkeys:
        return documentation

    # Invert existing_fkeys: constraint_name → alias (skip empty aliases)
    aliases = {constraint: alias for alias, constraint in existing_fkeys.items() if alias}

    # documentation adds 4 spaces to each line from str(rel), so Fkeys = { is at 4 spaces
    lines = ["    Fkeys = {"]
    for constraint_name in rel._ho_fkeys:
        if constraint_name in aliases:
            key = aliases[constraint_name]
        elif constraint_name.startswith('_reverse_fkey_'):
            key = 'rfk_' + constraint_name[len('_reverse_fkey_'):]
        else:
            key = 'fk_' + constraint_name
        lines.append(f"        '{key}': '{constraint_name}',")
    lines.append("    }")
    new_block = '\n'.join(lines)

    # A function, not the string: in a replacement string a backslash is an
    # escape, and constraint names are not ours to vouch for.
    return re.sub(
        r'    Fkeys = \{[^}]*\}',
        lambda _match: new_block,
        documentation,
        flags=re.DOTALL,
    )


ALT_BEGIN_CODE = "#>>> PLACE YOUR CODE BELLOW THIS LINE. DO NOT REMOVE THIS LINE!\n"


def _user_code_zones(module_code: str) -> tuple:
    """The three developer-owned zones of a generated module, in file order:
    module-level code, class attributes, and the class body.

    They are what a regeneration carries over, and what a deletion destroys.

    Raises:
        ValueError: if the file is not a generated module (markers missing)
    """
    if module_code.find(ALT_BEGIN_CODE) != -1:
        module_code = module_code.replace(ALT_BEGIN_CODE, utils.BEGIN_CODE)
    if module_code.count(utils.BEGIN_CODE) < 3:
        raise ValueError("not a generated module: user-code markers missing")
    global_user_s_code = module_code.rsplit(utils.END_CODE)[0].split(utils.BEGIN_CODE)[1]
    user_s_class_attr = module_code.split(utils.BEGIN_CODE)[2].split(f'    {utils.END_CODE}')[0]
    user_s_code = module_code.rsplit(utils.BEGIN_CODE, 1)[1]
    return global_user_s_code, user_s_class_attr, user_s_code


def __assemble_module_template(module_path):
    """Construct the module after slicing it if it already exists."""
    user_s_code = ""
    global_user_s_code = "\n"
    module_template = MODULE_FORMAT
    # A new class starts with an empty Fkeys in its zone: it shows where the
    # aliases go, which pasted outside the marks would be overwritten.
    user_s_class_attr = NEW_CLASS_ATTRIBUTES
    if os.path.exists(module_path):
        global_user_s_code, user_s_class_attr, user_s_code = _user_code_zones(
            utils.read(module_path))
        user_s_code = user_s_code.replace('{', '{{').replace('}', '}}')
        global_user_s_code = global_user_s_code.replace('{', '{{').replace('}', '}}')

    user_s_class_attr = user_s_class_attr.replace('{', '{{').replace('}', '}}')
    return module_template.format(
        rt1=MODULE_TEMPLATE_1, rt2=MODULE_TEMPLATE_2, rt3=MODULE_TEMPLATE_3,
        bc_=utils.BEGIN_CODE, ec_=utils.END_CODE,
        global_user_s_code=global_user_s_code,
        user_s_class_attr=user_s_class_attr,
        user_s_code=user_s_code)


def _relation_module(repo, relation, package_dir):
    """The relation instance and the path parts of its module, or None when
    the relation gets no module (hop internals, or a class half_orm cannot
    build).

    Shared by generate()'s pre-check and by the generation itself, so both
    agree on which modules the database accounts for.
    """
    _, fqtn = relation
    path = list(fqtn)
    if path[1].find('half_orm_meta') == 0:
        # hop internal. do nothing
        return None
    fqtn = '.'.join(path[1:])
    try:
        rel = repo.database.model.get_relation_class(fqtn)()
    except (TypeError, UnknownRelation) as err:
        sys.stderr.write(f"{err}\n{fqtn}\n")
        sys.stderr.flush()
        return None

    path[0] = package_dir
    # One directory per dotted part of the schema name, each of them a name
    # and nothing else: left as it was, a schema called `/tmp/x` sent the
    # module there, os.path.join dropping everything before an absolute part.
    path[1] = os.sep.join(_safe_identifier(part) for part in path[1].split('.'))

    path = [_to_valid_identifier(elt).lower() if i >= 2 else elt for i, elt in enumerate(path)]
    return rel, path


def _generated_test(repo, path, package_name):
    """(test file path, module dotted path, class name) of the generated
    test of the relation whose module path parts are `path`."""
    class_name = camel_case(path[-1])
    if class_name and class_name[0].isdigit():
        class_name = f'_{class_name}'
    schema_name = path[1].replace(os.sep, '.')
    table_name = path[-1]
    test_file_path = __get_test_file_path(schema_name, table_name, repo.base_dir, package_name)
    module_dotpath = '.'.join([package_name] + schema_name.split('.') + [table_name])
    return test_file_path, module_dotpath, class_name


def stage_generated_tests(git, base_dir):
    """Stage what generate() wrote under tests/: the constraints files and
    the generated tests, new, changed or removed. A test of the developer
    that is not tracked yet is left out.

    git: a GitPython `Git` (repo.git).
    """
    tests_dir = Path(base_dir) / 'tests'
    if not tests_dir.is_dir():
        return
    git.add('-u', '--', 'tests')
    new = []
    for name in git.ls_files('--others', '--exclude-standard', '--', 'tests').splitlines():
        path = Path(base_dir) / name
        if path.name == constraints.FILE_NAME:
            new.append(name)
        elif path.suffix == '.py':
            try:
                if generated_tests.is_generated(path.read_text(encoding='utf-8')):
                    new.append(name)
            except (OSError, UnicodeDecodeError):
                pass
    if new:
        git.add('--', *new)


def _modified_generated_tests(repo, package_dir, package_name):
    """The generated test files changed by hand (#76), with what
    half-orm-dev would write instead: {path: content}."""
    modified = {}
    for relation in repo.database.model._relations():
        found = _relation_module(repo, relation, package_dir)
        if found is None:
            continue
        test_file_path, module_dotpath, class_name = _generated_test(
            repo, found[1], package_name)
        if generated_tests.state(test_file_path, module_dotpath, class_name,
                                 package_name) == 'modified':
            modified[Path(test_file_path)] = generated_tests.render(
                module_dotpath, class_name, package_name)
    conftest_path = Path(repo.base_dir) / 'tests' / CONFTEST_PY
    if generated_tests.conftest_state(conftest_path, package_name) == 'modified':
        modified[conftest_path] = generated_tests.render_conftest(package_name)
    return modified


def __update_this_module(
        repo, relation, package_dir, package_name):
    """Updates the module and generates corresponding test file."""
    found = _relation_module(repo, relation, package_dir)
    if found is None:
        return None
    rel, path = found
    fqtn = '.'.join(list(relation[1])[1:])

    fields = []
    kwargs = []
    arg_names = []
    type_import_modules: set = set()
    for key, value in rel._ho_fields.items():
        error = utils.check_attribute_name(key)
        if not error:
            fields.append(f"self.{key}: Field = None")
            kwarg_type = 'typing.Any'
            if hasattr(value.py_type, '__name__'):
                mod = getattr(value.py_type, '__module__', 'builtins')
                if mod and mod != 'builtins':
                    type_import_modules.add(mod)
                    kwarg_type = f'{mod}.{value.py_type.__name__}'
                else:
                    kwarg_type = str(value.py_type.__name__)
            kwargs.append(f"{key}: 'typing.Optional[{kwarg_type}]'=None")
            arg_names.append(f'{key}={key}')
    type_imports = '\n'.join(f'import {m}' for m in sorted(type_import_modules))
    fields = "\n        ".join(fields)
    kwargs.append('**kwargs')
    kwargs = ", ".join(kwargs)
    arg_names = ", ".join(arg_names)

    class_name = camel_case(path[-1])
    if class_name and class_name[0].isdigit():
        class_name = f'_{class_name}'
    module_path = f"{os.path.join(*path)}.py"
    path_1 = os.path.join(*path[:-1])
    if not os.path.exists(path_1):
        os.makedirs(path_1)

    # Read user-defined Fkeys aliases (for docstring and dataclass generation).
    existing_fkeys = __get_fkeys(repo, class_name, module_path)

    module_template = __assemble_module_template(module_path)

    t_qrn = list(rel._t_fqrn)[1:]
    full_name = __get_full_class_name(*t_qrn)
    dict_class_name = f'{full_name}Dict'
    bc_name = f'BC_{full_name}'

    # Generate Python module
    with open(module_path, 'w', encoding='utf-8') as file_:
        documentation = "\n".join([line and f"    {line}" or "" for line in str(rel).split("\n")[1:]])
        documentation = __apply_fkey_aliases_to_doc(documentation, rel, existing_fkeys)
        documentation = _point_fkeys_to_the_zone(documentation)
        file_.write(
            module_template.format(
                hop_release = hop_version(),
                # Both land inside a docstring, and both are database text:
                # the relation's comment, and its qualified name.
                module=_docstring_safe(f"{package_name}.{fqtn}"),
                package_name=package_name,
                documentation=_docstring_safe(documentation),
                class_name=class_name,
                dc_name=__get_dataclass_name(rel),
                dict_class_name=dict_class_name,
                bc_name=bc_name,
                fqtn=fqtn,
                kwargs=kwargs,
                arg_names=arg_names,
                type_imports=type_imports,
                warning=WARNING_TEMPLATE.format(package_name=package_name)))

    # Generate test file in tests/ directory structure
    test_file_path, module_dotpath, _ = _generated_test(repo, path, package_name)

    # The constraints of the relation, next to its test: a trace of the
    # model, which changes only when a constraint does.
    _, schema_name_db, table_name_db = rel._t_fqrn
    constraints.write(
        test_file_path.parent,
        constraints.render(repo.database.model, schema_name_db, table_name_db))
    CONSTRAINTS_FILES.append(test_file_path.parent / constraints.FILE_NAME)

    # Written if missing, out of date or of a version before fingerprints;
    # a test changed by hand is left as it is (its .honew is written by generate()).
    if generated_tests.state(test_file_path, module_dotpath, class_name,
                             package_name) == 'write':
        test_file_path.parent.mkdir(parents=True, exist_ok=True)
        with open(test_file_path, 'w', encoding='utf-8') as file_:
            file_.write(generated_tests.render(module_dotpath, class_name, package_name))

    HO_DATACLASSES.append(__gen_dataclass(rel, existing_fkeys))
    HO_TYPEDICTS.extend(__gen_typedict(rel, existing_fkeys))
    HO_BASECLASSES.append(__gen_baseclass(rel, existing_fkeys))

    return module_path


_TYPING_NAMES = frozenset(('Any', 'Dict', 'Iterator', 'List', 'Optional', 'Tuple', 'Union'))


def __gen_dc_relation() -> tuple:
    """Introspect Relation to generate DC_Relation with signatures and docstrings.

    Returns (class_str, frozenset of typing names needed).
    """
    from half_orm.relation import Relation

    def _fmt_doc(doc: str) -> str:
        lines = doc.splitlines()
        if len(lines) == 1:
            return f'        """{doc}"""'
        parts = [f'        """{lines[0]}']
        for line in lines[1:]:
            parts.append(f'        {line}' if line.strip() else '')
        parts.append('        """')
        return '\n'.join(parts)

    method_blocks = []
    for name in sorted(dir(Relation)):
        if not name.startswith('ho_'):
            continue
        raw = inspect.getattr_static(Relation, name)
        is_classmethod = isinstance(raw, classmethod)
        underlying = raw.__func__ if isinstance(raw, (classmethod, staticmethod)) else raw
        if not callable(underlying):
            continue
        is_async = inspect.iscoroutinefunction(underlying)
        try:
            sig_str = str(inspect.signature(underlying))
        except (ValueError, TypeError):
            continue
        doc = inspect.getdoc(underlying)
        block = []
        if is_classmethod:
            block.append('    @classmethod')
        prefix = '    async def' if is_async else '    def'
        block.append(f'{prefix} {name}{sig_str}:  # type: ignore[empty-body]')
        if doc:
            block.append(_fmt_doc(doc))
        block.append('        ...')
        method_blocks.append('\n'.join(block))

    full_body = '\n\n'.join(method_blocks)
    needed_typing = frozenset(t for t in _TYPING_NAMES if t in full_body)
    class_str = (
        'class DC_Relation:\n'
        '    # auto-generated by half-orm-dev — do not edit\n\n'
        + full_body + '\n'
    )
    return class_str, needed_typing


# The BC_* overrides exist for one reason: narrow the return type to the
# table's own TypedDict so an IDE resolves it. Everything else about them —
# the parameter list and the super() call — is Relation's, and is therefore
# read off Relation itself rather than hand-copied. Hand-copying is what
# broke: json_agg, added to Relation.ho_select/.ho_aselect in half_orm
# 0.18.6, was transcribed into the ho_select override only, and since an
# override shadows the real method, every async list query passing
# json_agg= raised TypeError.
#
# (method, narrowed return annotation, needs `# type: ignore[override]`)
_BC_OVERRIDES = (
    ('ho_select',  'Iterator[{d}]', False),
    ('ho_get',     '{d}',           True),
    ('ho_insert',  '{d}',           True),
    ('ho_aselect', 'List[{d}]',     False),
    ('ho_aget',    '{d}',           True),
    ('ho_ainsert', '{d}',           True),
)


def _bc_override(name: str, return_annotation: str, override_ignore: bool) -> str:
    """One BC_ override: Relation's own parameter list, the narrowed return
    annotation, and a super() call forwarding every parameter it declares.

    Annotations are rendered by inspect, exactly as __gen_dc_relation does,
    and are safe under the `from __future__ import annotations` the
    generated module starts with — they are never evaluated at runtime.
    """
    from half_orm.relation import Relation

    underlying = inspect.getattr_static(Relation, name)
    sig = inspect.signature(underlying)
    params = str(sig.replace(return_annotation=inspect.Signature.empty))

    forwarded = []
    for param in sig.parameters.values():
        if param.name == 'self':
            continue
        if param.kind is param.VAR_POSITIONAL:
            forwarded.append(f'*{param.name}')
        elif param.kind is param.VAR_KEYWORD:
            forwarded.append(f'**{param.name}')
        elif param.kind is param.KEYWORD_ONLY:
            forwarded.append(f'{param.name}={param.name}')
        else:
            forwarded.append(param.name)

    is_async = inspect.iscoroutinefunction(underlying)
    def_ = 'async def' if is_async else 'def'
    await_ = 'await ' if is_async else ''
    ignore = '  # type: ignore[override]' if override_ignore else ''
    return '\n'.join([
        f'    {def_} {name}{params} -> {return_annotation}:{ignore}',
        f'        return {await_}super().{name}({", ".join(forwarded)})'
        f'  # type: ignore[return-value]',
    ])


# Emitted near the top of every generated ho_baseclasses.py.
#
# ho_baseclasses.py builds one base class per relation *at import time*, from
# the schema as it stood at the last generation — and the database does not
# always match. `patch apply` rebuilds it from the production baseline and
# replays the staged patches one by one, so a table created by a later patch
# is still missing while an earlier patch's Python script imports the package.
# Resolving that base eagerly aborted the whole apply with UnknownRelation.
#
# A missing relation now degrades to a placeholder that raises only if
# something actually instantiates it, and every occurrence is logged, so the
# drift is never silent.
BC_BASE_HELPER = '''def _bc_base(fqrn: str):
    """Base class for *fqrn*, or a placeholder when it is not in the database.

    The generated code describes the schema as of the last generation; the
    database it runs against may be older (mid-migration, or rebuilt from the
    production baseline by `half_orm dev patch apply`).
    """
    try:
        return MODEL.get_relation_class(fqrn, fields_aliases=None)
    except UnknownRelation as exc:
        # Bind it under a name that survives the except block, so the
        # placeholder below can re-raise it from its closure.
        error = exc
        sys.stderr.write(
            f"half-orm: relation '{fqrn}' is not in the database - generated code "
            f"is ahead of the schema. Using a placeholder base class.\\n")

        class _MissingRelation:
            """Stands in for a relation absent from the database.

            Importing the module keeps working; using the class does not.
            """
            _ho_missing_fqrn = fqrn

            def __init__(self, *args, **kwargs):
                # Re-raise half_orm's own error: it carries the message
                # built from the (dbname, schema, relation) triple.
                raise error

        return _MissingRelation
'''


def __gen_baseclass(relation, fkeys) -> str:
    """Generate a BC_* base class string with TypedDict-typed method overrides."""
    rel = relation()
    t_qrn = list(rel._t_fqrn)[1:]
    full_name = __get_full_class_name(*t_qrn)
    fqtn = '.'.join(t_qrn)
    bc_name = f'BC_{full_name}'
    dc_name = __get_dataclass_name(rel)
    d = f'{full_name}Dict'
    HO_BASECLASSES_DICT_NAMES.add(d)

    header = [
        f"class {bc_name}(",
        # repr(): a quote in a schema or relation name closed the literal.
        f"    _bc_base({fqtn!r}),  # type: ignore[misc]",
        f"    {dc_name}",
        f"):",
    ]
    # __iter__ is not a Relation ho_* method — no signature to inherit.
    blocks = [
        f"    def __iter__(self) -> Iterator[{d}]:\n"
        f"        return super().__iter__()  # type: ignore[return-value]",
    ]
    blocks += [
        _bc_override(name, ret.format(d=d), override_ignore)
        for name, ret, override_ignore in _BC_OVERRIDES
    ]
    return '\n'.join(header + ['\n\n'.join(blocks)])


def __reset_baseclasses(repo, package_dir):
    with open(os.path.join(package_dir, "ho_baseclasses.py"), "w", encoding='utf-8') as file_:
        for relation in repo.database.model._relations():
            t_qrn = relation[1][1:]
            if t_qrn[0].find('half_orm') == 0:
                continue
            full_name = __get_full_class_name(*t_qrn)
            file_.write(f'class DC_{full_name}: ...\n')
            file_.write(f'class BC_{full_name}: ...\n')


def __gen_baseclasses(package_dir, package_name):
    dc_relation_str, dc_typing = __gen_dc_relation()
    with open(os.path.join(package_dir, "ho_baseclasses.py"), "w", encoding='utf-8') as file_:
        file_.write("# DO NOT EDIT — auto-generated by half-orm-dev\n\n")
        file_.write("from __future__ import annotations\n")
        typing_names = sorted(dc_typing | {'Iterator', 'List', 'Optional', 'TYPE_CHECKING'})
        file_.write(f"from typing import {', '.join(typing_names)}\n")
        file_.write("import dataclasses\n")
        file_.write("import sys\n")
        file_.write("from half_orm.field import Field  # type: ignore[import-not-found]\n")
        file_.write("from half_orm.model_errors import UnknownRelation  # type: ignore[import-not-found]\n")
        for mod in sorted(HO_DATACLASSES_IMPORTS):
            file_.write(f"import {mod}\n")
        file_.write(f"from {package_name} import MODEL  # type: ignore[import-not-found]\n")
        if HO_BASECLASSES_DICT_NAMES:
            file_.write("if TYPE_CHECKING:\n")
            file_.write(f"    from {package_name}.ho_typeddicts import (\n")
            for name in sorted(HO_BASECLASSES_DICT_NAMES):
                file_.write(f"        {name},\n")
            file_.write("    )\n")
        file_.write("\n\n")
        file_.write(BC_BASE_HELPER)
        file_.write("\n")
        file_.write(dc_relation_str)
        for dc in HO_DATACLASSES:
            file_.write(f"\n\n{dc}\n")
        for bc in HO_BASECLASSES:
            file_.write(f"\n\n{bc}\n")


def generate(repo):
    """Synchronize the modules with the structure of the relation in PG."""
    # Reset accumulators — allows safe repeated calls in the same process
    HO_DATACLASSES.clear()
    HO_DATACLASSES_IMPORTS.clear()
    HO_TYPEDICTS.clear()
    HO_TYPEDICTS_IMPORTS.clear()
    HO_BASECLASSES.clear()
    HO_BASECLASSES_DICT_NAMES.clear()
    NO_APAPTER.clear()
    CONSTRAINTS_FILES.clear()
    HONEW_FILES.clear()

    package_name = repo.name
    base_dir = Path(repo.base_dir)
    package_dir = base_dir / package_name
    files_list = []

    try:
        sql_adapter_module = importlib.import_module('.sql_adapter', package_name)
        SQL_ADAPTER.update(sql_adapter_module.SQL_ADAPTER)
    except ModuleNotFoundError as exc:
        package_dir.mkdir(parents=True, exist_ok=True)
        with open(package_dir / 'sql_adapter.py', "w", encoding='utf-8') as file_:
            file_.write(SQL_ADAPTER_TEMPLATE)
        sys.stderr.write(f"{exc}\n")
    except AttributeError as exc:
        sys.stderr.write(f"{exc}\n")

    repo.database.model.reconnect(reload=True)

    # Before writing anything: a module the database no longer accounts for
    # is deleted further down, and must not take uncommitted work with it.
    if package_dir.exists():
        expected = set()
        for relation in repo.database.model._relations():
            found = _relation_module(repo, relation, str(package_dir))
            if found is not None:
                expected.add(f"{os.path.join(*found[1])}.py")
        _check_obsolete_modules(repo, str(package_dir), expected)

    # Generated tests changed by hand are left as they are, the version
    # half-orm-dev would write goes next to each as .honew (#95); `patch
    # merge` refuses while there are any (HONEW_FILES).
    HONEW_FILES[:] = generated_tests.write_honew(
        base_dir, _modified_generated_tests(repo, str(package_dir), package_name))

    if not package_dir.exists():
        package_dir.mkdir(parents=True)

    __reset_baseclasses(repo, str(package_dir))
    # Remove legacy ho_dataclasses.py if present (merged into ho_baseclasses.py)
    legacy = Path(package_dir) / "ho_dataclasses.py"
    if legacy.exists():
        legacy.unlink()

    # Generate package __init__.py
    _with_half_orm_meta = getattr(repo, 'with_half_orm_meta', False)
    if _with_half_orm_meta is True:
        with_meta_kwarg = ", with_half_orm_meta=True"
    elif _with_half_orm_meta:
        # comma-separated allowlist of "half_orm_meta.<schema>.<relname>"
        # dotted names — forwarded verbatim, Model does the parsing.
        with_meta_kwarg = f", with_half_orm_meta={_with_half_orm_meta!r}"
    else:
        with_meta_kwarg = ""
    with open(package_dir / INIT_PY, 'w', encoding='utf-8') as file_:
        file_.write(INIT_MODULE_TEMPLATE.format(package_name=package_name, with_meta_kwarg=with_meta_kwarg))

    # Generate tests/conftest.py instead of package/base_test.py
    tests_dir = base_dir / 'tests'
    tests_dir.mkdir(exist_ok=True)

    # Fingerprinted like the generated tests (#76): written if missing, out
    # of date or of a version before fingerprints; a conftest.py changed by
    # hand is left as it is (its .honew is written above).
    conftest_path = tests_dir / CONFTEST_PY
    if generated_tests.conftest_state(conftest_path, package_name) == 'write':
        with open(conftest_path, 'w', encoding='utf-8') as file_:
            file_.write(generated_tests.render_conftest(package_name))

    warning = WARNING_TEMPLATE.format(package_name=package_name)

    # Generate modules for each relation
    for relation in repo.database.model._relations():
        module_path = __update_this_module(repo, relation, str(package_dir), package_name)
        if module_path:
            files_list.append(module_path)
            # Tests are no longer added to files_list (they live in tests/ directory)

    __gen_typedicts(str(package_dir), package_name)
    __gen_baseclasses(str(package_dir), package_name)
    constraints.remove_obsolete(tests_dir, CONSTRAINTS_FILES)

    if len(NO_APAPTER):
        print("MISSING ADAPTER FOR SQL TYPE")
        print(f"Add the following items to __SQL_ADAPTER in {package_dir / 'sql_adapter.py'}")
        for key in NO_APAPTER.keys():
            print(f"  '{key}': typing.Any,")

    __update_init_files(str(package_dir), files_list, warning)

    if HONEW_FILES:
        sys.stderr.write(f"\n{generated_tests.honew_warning(HONEW_FILES)}\n\n")