"""The test half-orm-dev generates for each relation, kept as written (#76).

`tests/<schema>/<table>/test_<schema>_<table>.py` is written from
`templates/relation_test`. Formatters and linters run on `tests/` used to
rewrite it, so half-orm-dev could not tell an untouched file from a modified
one, nor ever update the tests it generates. Now:

- the file starts with directives that formatters and linters respect
  (`# fmt: off`, `# isort: skip_file`, `# ruff: noqa`);
- it carries a fingerprint, `# half-orm-dev: sha256=<hash>`, the hash of the
  rest of the file: valid, the file is exactly what half-orm-dev wrote,
  whatever its version;
- `generate()` rewrites a file whose fingerprint is valid when the template
  changed, and stops, naming them, on files whose fingerprint is missing or
  invalid, unless they are a version half-orm-dev wrote before fingerprints
  existed, formatting aside: those are rewritten (the migration of existing
  projects, on every branch where the package is generated).
"""

import ast
import hashlib
import inspect
import os
from pathlib import Path

from .utils import TEMPLATE_DIRS

FINGERPRINT_PREFIX = '# half-orm-dev: sha256='
_PREVIOUS_DIR = os.path.join(TEMPLATE_DIRS, 'relation_test_previous')


def _read(path):
    with open(path, encoding='utf-8') as file_:
        return file_.read()


def template():
    "The current template."
    return _read(os.path.join(TEMPLATE_DIRS, 'relation_test'))


def previous_templates():
    "The templates of the versions written before fingerprints, oldest first."
    return [_read(os.path.join(_PREVIOUS_DIR, name))
            for name in sorted(os.listdir(_PREVIOUS_DIR))]


def _normalize(text):
    return text.replace('\r\n', '\n').replace('\r', '\n')


def _digest(body):
    return hashlib.sha256(_normalize(body).encode('utf-8')).hexdigest()


def _split(text):
    """(body, fingerprint): the file without its fingerprint line, and the
    hash that line gives (None without one)."""
    lines = _normalize(text).split('\n')
    for i, line in enumerate(lines):
        if line.startswith(FINGERPRINT_PREFIX):
            return '\n'.join(lines[:i] + lines[i + 1:]), line[len(FINGERPRINT_PREFIX):].strip()
    return '\n'.join(lines), None


def render(module, class_name, package_name, source=None):
    """The file half-orm-dev writes for a relation: the template filled, with
    its fingerprint after the directives."""
    body = (source or template()).format(
        package_name=package_name, module=module, class_name=class_name)
    lines = body.split('\n')
    at = 0
    while at < len(lines) and lines[at].startswith('#'):
        at += 1
    lines.insert(at, FINGERPRINT_PREFIX + _digest(body))
    return '\n'.join(lines)


def fingerprint_is_valid(text):
    "Whether the file is exactly what half-orm-dev wrote."
    body, fingerprint = _split(text)
    return fingerprint is not None and fingerprint == _digest(body)


def is_generated(text):
    """Whether a test file is one half-orm-dev generates (fingerprinted, or
    of a version written before fingerprints)."""
    first = _normalize(text).lstrip().split('\n', 1)[0]
    return FINGERPRINT_PREFIX in text or 'DO NOT EDIT' in first


class _Normalized(ast.NodeTransformer):
    "Docstrings reindented, as black does; nothing else changes."
    def _docstring(self, node):
        body = getattr(node, 'body', None)
        if (body and isinstance(body[0], ast.Expr)
                and isinstance(body[0].value, ast.Constant)
                and isinstance(body[0].value.value, str)):
            body[0].value.value = '\n'.join(
                line.rstrip() for line in inspect.cleandoc(body[0].value.value).split('\n'))
        self.generic_visit(node)
        return node

    visit_Module = visit_FunctionDef = visit_AsyncFunctionDef = visit_ClassDef = _docstring


def _shape(text):
    """What formatting cannot change: the AST, docstrings normalized, with
    the top-level imports as a set (their order is the formatter's)."""
    try:
        tree = _Normalized().visit(ast.parse(text))
    except SyntaxError:
        return None
    imports = sorted(ast.dump(node) for node in tree.body
                     if isinstance(node, (ast.Import, ast.ImportFrom)))
    rest = [ast.dump(node) for node in tree.body
            if not isinstance(node, (ast.Import, ast.ImportFrom))]
    return imports, rest


def is_a_known_version(text, module, class_name, package_name):
    """Whether the file is, formatting aside, a version half-orm-dev wrote
    for this relation (the current template or a previous one)."""
    shape = _shape(text)
    if shape is None:
        return False
    for source in [template()] + previous_templates():
        expected = source.format(package_name=package_name, module=module, class_name=class_name)
        if _shape(expected) == shape:
            return True
    return False


def state(path, module, class_name, package_name):
    """What to do with the generated test at path:

    - 'write': missing, or written by half-orm-dev and out of date, or of a
      version written before fingerprints: (re)written;
    - 'keep': up to date;
    - 'modified': changed by hand, left as it is.
    """
    path = Path(path)
    if not path.exists():
        return 'write'
    text = path.read_text(encoding='utf-8')
    expected = render(module, class_name, package_name)
    if _normalize(text) == expected:
        return 'keep'
    if fingerprint_is_valid(text):
        return 'write'
    if FINGERPRINT_PREFIX not in text and is_a_known_version(text, module, class_name, package_name):
        return 'write'
    return 'modified'


class ModifiedGeneratedTestsError(Exception):
    """Generated test files were changed: half-orm-dev neither checks nor
    updates them any more, so nothing was generated."""

    def __init__(self, files):
        self.files = sorted(files)
        listed = '\n'.join(f'  • {name}' for name in self.files)
        super().__init__(
            "These test files are generated by half-orm-dev, and were changed "
            "since it wrote them:\n"
            f"{listed}\n\n"
            "half-orm-dev checks them and updates them, so nothing was generated. "
            "For each file:\n"
            "  1. move the tests you added to another file of the same directory "
            "(for instance test_<schema>_<table>_model.py);\n"
            "  2. delete the generated file: the next `half_orm dev patch apply` "
            "writes it again.\n"
            "A formatter (ruff, black, isort) does not change them: they start "
            "with directives it respects.")
