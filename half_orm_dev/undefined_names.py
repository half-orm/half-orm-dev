"""Undefined names in the project's Python code (#77).

A typo in a name, a forgotten import, a name half-orm-dev removed from the
generated modules: certain to fail at run time, and found at once by a
static check. pyflakes is run on the Python files of the repository, and
only its certain errors are kept: undefined names, local variables used
before assignment, undefined names in `__all__`. Unused imports and style
are out of scope. A line marked `# noqa: F821` (or `# noqa`) is skipped:
a name injected at run time.

Shown, never blocking, by the pre-commit hook (staged files), `patch
apply`, `migrate` and `check`; a refusal at `patch merge`, like the tests.

    python -m half_orm_dev.undefined_names [--staged]

prints the errors of the repository the current directory is in (of its
staged files with --staged) and always exits 0: the hook only shows them.
"""

import ast
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

from pyflakes import checker, messages

from half_orm_dev.errors import HalfORMDevError

_CERTAIN = (messages.UndefinedName, messages.UndefinedLocal, messages.UndefinedExport)
_NOQA = re.compile(r'#\s*noqa(?::\s*(?P<codes>[A-Z0-9, ]+))?\s*$', re.IGNORECASE)


@dataclass(frozen=True)
class UndefinedName:
    "An undefined name, where it is."
    path: str
    line: int
    message: str

    def __str__(self):
        return f'{self.path}:{self.line}: {self.message}'


def _skipped(line):
    "Whether a source line is marked # noqa (all) or # noqa: F821."
    match = _NOQA.search(line)
    if not match:
        return False
    codes = match.group('codes')
    return codes is None or 'F821' in codes.upper().replace(' ', '').split(',')


def check_source(source, path):
    "The undefined names of one file's source."
    try:
        tree = ast.parse(source, filename=path)
    except SyntaxError:
        # Not this check's business: the tests and the interpreter say it.
        return []
    lines = source.splitlines()
    found = []
    for message in checker.Checker(tree, filename=path).messages:
        if not isinstance(message, _CERTAIN):
            continue
        text = lines[message.lineno - 1] if 0 < message.lineno <= len(lines) else ''
        if _skipped(text):
            continue
        found.append(UndefinedName(path, message.lineno, message.message % message.message_args))
    return sorted(found, key=lambda item: (item.path, item.line))


def _git(base_dir, *args):
    return subprocess.run(
        ['git', *args], cwd=base_dir, capture_output=True, text=True, check=True).stdout


def python_files(base_dir):
    """The Python files of the repository: tracked, or new and not ignored
    (written and not committed yet)."""
    try:
        names = _git(base_dir, 'ls-files', '--cached', '--others', '--exclude-standard',
                     '--', '*.py').splitlines()
    except (subprocess.CalledProcessError, OSError):
        return []     # not a git repository: no file of the project to check
    return sorted({name for name in names if (Path(base_dir) / name).is_file()})


def check_repository(base_dir):
    "The undefined names of every Python file of the repository."
    found = []
    for name in python_files(base_dir):
        try:
            source = (Path(base_dir) / name).read_text(encoding='utf-8')
        except (OSError, UnicodeDecodeError):
            continue
        found.extend(check_source(source, name))
    return found


def check_staged(base_dir):
    "The undefined names of the staged Python files, as staged."
    names = _git(base_dir, 'diff', '--cached', '--name-only', '--diff-filter=ACMR',
                 '--', '*.py').splitlines()
    found = []
    for name in names:
        try:
            source = _git(base_dir, 'show', f':{name}')
        except subprocess.CalledProcessError:
            continue
        found.extend(check_source(source, name))
    return found


def report(found, header='Undefined names in the Python code (certain to fail at run time):'):
    """The lines that show them, or [] if there are none."""
    if not found:
        return []
    return ([f'⚠ {header}']
            + [f'  {item}' for item in found]
            + ['  A name injected at run time is marked `# noqa: F821` on its line.'])


class UndefinedNamesError(HalfORMDevError):
    "patch merge refuses code with undefined names."

    def __init__(self, found):
        self.found = found
        listed = '\n'.join(f'  • {item}' for item in found)
        super().__init__(
            "Undefined names in the Python code of the repository: the patch is "
            "not merged.\n"
            f"{listed}\n\n"
            "Each one fails at run time (a typo, a missing import, a name removed "
            "from the generated modules). Fix them on the patch branch, commit, "
            "and merge again. A name injected at run time is marked "
            "`# noqa: F821` on its line.")


def main(argv=None):
    "Print the undefined names; always exit 0 (the hook only shows them)."
    argv = sys.argv[1:] if argv is None else argv
    try:
        base_dir = _git('.', 'rev-parse', '--show-toplevel').strip()
        found = check_staged(base_dir) if '--staged' in argv else check_repository(base_dir)
    except Exception:  # pylint: disable=broad-except
        return 0
    for line in report(found):
        print(line, file=sys.stderr)
    return 0


if __name__ == '__main__':
    sys.exit(main())
