"""The constraints of each relation, and whether the tests name them.

`patch apply` writes, next to the generated test of each table,
`tests/<schema>/<table>/constraints.txt`: its constraints as PostgreSQL
renders them, sorted by name, and its NOT NULL columns. The content only
changes when a constraint does, so the diff of the file in a commit is what
the patch changed in the model, and its history is that of the relation.

From these files, `untested()` lists the named constraints (UNIQUE, CHECK,
FOREIGN KEY, EXCLUDE) that no test file mentions: the model of a patch is
tested first (see "Test the model first" in Concepts). It is a reminder,
never a refusal: naming a constraint in a comment of a test is enough, for
one that is deliberately left untested.
"""

import os
from pathlib import Path

from . import generated_tests

FILE_NAME = 'constraints.txt'
HEADER = '# Constraints of {fqtn}, written by half-orm-dev at each patch apply: do not edit.\n'
_HEADER_START = '# Constraints of '

# contype -> the word of the file. The primary key is listed but not
# checked: testing it teaches nothing. NOT NULL has no useful name.
KINDS = {
    'p': 'PRIMARY KEY',
    'u': 'UNIQUE',
    'c': 'CHECK',
    'f': 'FOREIGN KEY',
    'x': 'EXCLUDE',
}
CHECKED = ('u', 'c', 'f', 'x')

_CONSTRAINTS = """
select c.conname, c.contype, pg_get_constraintdef(c.oid) as definition
from pg_constraint c
    join pg_class r on r.oid = c.conrelid
    join pg_namespace n on n.oid = r.relnamespace
where n.nspname = %s and r.relname = %s and c.contype in ('p', 'u', 'c', 'f', 'x')
order by c.conname
"""

_NOT_NULL = """
select a.attname
from pg_attribute a
    join pg_class r on r.oid = a.attrelid
    join pg_namespace n on n.oid = r.relnamespace
where n.nspname = %s and r.relname = %s
    and a.attnum > 0 and not a.attisdropped and a.attnotnull
order by a.attnum
"""


def render(model, schema, table):
    """The content of the constraints file of schema.table, or None when the
    relation has no constraint and no NOT NULL column (a view)."""
    constraints = [
        (row['conname'], row['contype'], row['definition'])
        for row in model.execute_query(_CONSTRAINTS, (schema, table)).fetchall()]
    not_null = [
        row['attname']
        for row in model.execute_query(_NOT_NULL, (schema, table)).fetchall()]
    if not constraints and not not_null:
        return None
    lines = [HEADER.format(fqtn=f'{schema}.{table}')]
    for name, _, definition in constraints:
        lines.append(f'{name}\t{definition}\n')
    if not_null:
        lines.append(f'NOT NULL\t{", ".join(not_null)}\n')
    return ''.join(lines)


def write(directory, content):
    """Write (or remove, when content is None) the constraints file of a
    relation. Touches the file only if its content changes."""
    path = Path(directory) / FILE_NAME
    if content is None:
        if _is_ours(path):
            path.unlink()
        return
    if path.exists() and path.read_text(encoding='utf-8') == content:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding='utf-8')


def _is_ours(path):
    "A constraints file written by half-orm-dev (not a file of the developer)."
    try:
        with open(path, encoding='utf-8') as file_:
            return file_.readline().startswith(_HEADER_START)
    except OSError:
        return False


def files(tests_dir):
    "The constraints files under tests_dir."
    return sorted(path for path in Path(tests_dir).rglob(FILE_NAME) if _is_ours(path))


def remove_obsolete(tests_dir, expected):
    "Remove the constraints files of relations that no longer exist."
    expected = {Path(path).resolve() for path in expected}
    for path in files(tests_dir):
        if path.resolve() not in expected:
            path.unlink()


def parse(path):
    """(fqtn, [(name, definition)]) of a constraints file: its named
    constraints, the NOT NULL line left out."""
    with open(path, encoding='utf-8') as file_:
        header = file_.readline()
        fqtn = header[len(_HEADER_START):].split(',', 1)[0]
        entries = []
        for line in file_:
            name, _, definition = line.rstrip('\n').partition('\t')
            if name != 'NOT NULL':
                entries.append((name, definition))
    return fqtn, entries


def _kind(definition):
    for code, word in KINDS.items():
        if definition.startswith(word):
            return code
    return None


def _tests_text(tests_dir):
    """The text of the test files the developer writes: every .py under
    tests/, but the generated tests."""
    texts = []
    for root, dirs, names in os.walk(tests_dir):
        dirs[:] = [name for name in dirs if name != '__pycache__']
        for name in names:
            if not name.endswith('.py'):
                continue
            try:
                with open(os.path.join(root, name), encoding='utf-8') as file_:
                    text = file_.read()
            except (OSError, UnicodeDecodeError):
                continue
            if generated_tests.is_generated(text):
                continue
            texts.append(text)
    return '\n'.join(texts)


def untested(tests_dir):
    """[(fqtn, name, definition, path)] of the named constraints (UNIQUE,
    CHECK, FOREIGN KEY, EXCLUDE) no test file mentions."""
    tests_dir = Path(tests_dir)
    if not tests_dir.is_dir():
        return []
    text = _tests_text(tests_dir)
    result = []
    for path in files(tests_dir):
        fqtn, entries = parse(path)
        for name, definition in entries:
            if _kind(definition) in CHECKED and name not in text:
                result.append((fqtn, name, definition, path))
    return result


def warning(tests_dir, changed=None):
    """The lines of the warning about untested constraints, or [] if every
    named constraint is mentioned by a test.

    changed: the constraints files the patch changed (paths). Their
    relations are listed in full; the others are only counted. None lists
    everything.
    """
    missing = untested(tests_dir)
    if not missing:
        return []
    if changed is not None:
        changed = {Path(path).resolve() for path in changed}
        shown = [item for item in missing if item[3].resolve() in changed]
    else:
        shown = missing
    others = [item for item in missing if item not in shown]
    lines = []
    if shown:
        lines.append(f'⚠ {len(shown)} constraint(s) of the relations of this patch '
                     'are not tested (no test names them):')
        width = max(len(fqtn) for fqtn, *_ in shown)
        for fqtn, name, definition, _ in shown:
            lines.append(f'  {fqtn.ljust(width)}  {name}  {definition}')
    if others:
        relations = len({fqtn for fqtn, *_ in others})
        prefix = 'and' if shown else '⚠'
        lines.append(f'{prefix} {len(others)} untested constraint(s) in {relations} '
                     'other relation(s): see the constraints.txt files under tests/.')
    lines.append('Test the model first: see "Tests block integration" in the Concepts '
                 'of half-orm-dev.')
    return lines
