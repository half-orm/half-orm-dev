"""
Migration 2.1.0a1: the state of the project (.hop/) in ho-state, checked out
at .hop/ (#92). On real git repositories: a bare origin and two clones.
"""
import importlib.util
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from half_orm_dev.git_transaction import GitTransaction
from half_orm_dev.hop_state import HopState

SCRIPT = (Path(__file__).resolve().parents[2] / 'half_orm_dev' / 'migrations'
          / '2' / '1' / '0' / 'a1' / '00_ho_state.py')
BRANCHES = ('ho-prod', 'ho-release/0.1.0', 'ho-patch/1-first')


def git(cwd, *args, check=True):
    result = subprocess.run(['git', *args], cwd=cwd, capture_output=True, text=True)
    if check and result.returncode != 0:
        raise AssertionError(f"git {' '.join(args)}: {result.stderr}")
    return result.stdout


def _load():
    spec = importlib.util.spec_from_file_location('migration_2_1_0a1', SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _clone(origin, path):
    git(origin.parent, 'clone', '-q', str(origin), str(path))
    git(path, 'config', 'user.name', 'test')
    git(path, 'config', 'user.email', 'test@example.org')
    for branch in BRANCHES[1:]:
        git(path, 'branch', '-q', '--track', branch, f'origin/{branch}')
    return path


@pytest.fixture
def project(tmp_path):
    """A repository of 2.0: .hop/ tracked on every branch."""
    origin = tmp_path / 'origin.git'
    git(tmp_path, 'init', '-q', '--bare', '-b', 'ho-prod', str(origin))
    a = tmp_path / 'a'
    git(tmp_path, 'init', '-q', '-b', 'ho-prod', str(a))
    git(a, 'config', 'user.name', 'test')
    git(a, 'config', 'user.email', 'test@example.org')
    hop = a / '.hop'
    (hop / 'releases').mkdir(parents=True)
    (hop / 'model').mkdir()
    (hop / 'config').write_text('[halfORM]\nhop_version = 2.0.0-a9\n')
    (hop / 'releases' / '0.1.0-patches.toml').write_text('[patches]\n')
    (hop / 'model' / 'schema-0.0.0.sql').write_text('-- schema\n')
    os.symlink('schema-0.0.0.sql', hop / 'model' / 'schema.sql')
    (a / 'app.py').write_text('print(1)\n')
    (a / '.gitignore').write_text('*.pyc\n.hop/local_config\n.hop/production\n')
    git(a, 'add', '.')
    git(a, 'commit', '-q', '-m', 'init')
    git(a, 'branch', 'ho-release/0.1.0')
    git(a, 'branch', 'ho-patch/1-first')
    git(a, 'remote', 'add', 'origin', str(origin))
    git(a, 'push', '-q', 'origin', *BRANCHES)
    for branch in BRANCHES:
        git(a, 'branch', '-q', '--set-upstream-to', f'origin/{branch}', branch)
    (hop / 'local_config').write_text('[halfORM]\ndevel = True\n')
    b = _clone(origin, tmp_path / 'b')
    (b / '.hop' / 'local_config').write_text('[halfORM]\ndevel = True\n')
    return SimpleNamespace(origin=origin, a=a, b=b)


def _migrate(base):
    repo = SimpleNamespace(base_dir=str(base), transaction=lambda: GitTransaction(str(base)))
    return _load().migrate(repo)


def test_ho_state_is_made_from_the_hop_of_ho_prod(project):
    _migrate(project.a)

    files = git(project.origin, 'ls-tree', '-r', 'ho-state').splitlines()
    by_path = {line.split('\t')[1]: line.split()[0] for line in files}
    assert set(by_path) == {'README.md', '.gitignore', 'config', 'releases/0.1.0-patches.toml',
                            'model/schema-0.0.0.sql', 'model/schema.sql'}
    assert by_path['model/schema.sql'] == '120000'  # the symlink is kept


def test_no_branch_tracks_hop_any_more(project):
    _migrate(project.a)

    for branch in BRANCHES:
        assert git(project.origin, 'ls-tree', branch, '.hop') == '', branch
        gitignore = git(project.origin, 'show', f'{branch}:.gitignore').splitlines()
        assert '/.hop/' in gitignore
        assert '.hop/local_config' not in gitignore
        assert '*.pyc' in gitignore
        assert git(project.origin, 'show', f'{branch}:app.py') == 'print(1)\n'


def test_the_clone_gets_the_worktree_and_keeps_its_local_files(project):
    _migrate(project.a)

    a = project.a
    assert HopState(str(a)).is_worktree()
    assert (a / '.hop' / 'config').read_text().startswith('[halfORM]')
    assert (a / '.hop' / 'local_config').read_text() == '[halfORM]\ndevel = True\n'
    assert os.readlink(a / '.hop' / 'model' / 'schema.sql') == 'schema-0.0.0.sql'
    assert git(a, 'status', '--porcelain') == ''
    assert git(a / '.hop', 'status', '--porcelain') == ''
    assert git(a, 'branch', '--show-current').strip() == 'ho-prod'


def test_another_clone_follows_without_losing_anything(project):
    _migrate(project.a)

    b = project.b
    git(b, 'fetch', '-q', 'origin')
    _load().migrate(SimpleNamespace(base_dir=str(b), transaction=lambda: GitTransaction(str(b))))
    assert HopState(str(b)).is_worktree()
    # Its code branches move to the migrated ones: .hop/ stays.
    git(b, 'merge', '-q', '--ff-only', 'origin/ho-prod')
    git(b, 'checkout', '-q', 'ho-patch/1-first')
    git(b, 'merge', '-q', '--ff-only', 'origin/ho-patch/1-first')
    assert (b / '.hop' / 'config').exists()
    assert (b / '.hop' / 'releases' / '0.1.0-patches.toml').exists()
    assert (b / '.hop' / 'local_config').read_text() == '[halfORM]\ndevel = True\n'
    assert git(b / '.hop', 'status', '--porcelain') == ''
    assert git(b, 'status', '--porcelain') == ''


def test_migrated_twice_changes_nothing(project):
    _migrate(project.a)
    before = git(project.origin, 'for-each-ref', '--format=%(refname) %(objectname)')

    _migrate(project.a)

    assert git(project.origin, 'for-each-ref', '--format=%(refname) %(objectname)') == before


def test_a_clone_with_local_work_keeps_it_and_its_state(project):
    b = project.b
    git(b, 'checkout', '-q', 'ho-patch/1-first')
    (b / 'work.sql').write_text('-- work\n')
    git(b, 'add', 'work.sql')
    git(b, 'commit', '-q', '-m', 'local work, not pushed')
    _migrate(project.a)

    git(b, 'fetch', '-q', 'origin')
    _load().migrate(SimpleNamespace(base_dir=str(b), transaction=lambda: GitTransaction(str(b))))

    assert HopState(str(b)).is_worktree()
    assert (b / '.hop' / 'config').exists()
    # Out of the index only, the change the migration made on the origin:
    # the merge of the migrated branch goes through, the state stays.
    git(b, 'commit', '-q', '-m', 'stop tracking .hop/')
    git(b, 'merge', '-q', '--no-edit', 'origin/ho-patch/1-first')
    assert (b / 'work.sql').exists()
    assert (b / '.hop' / 'config').exists()
    assert (b / '.hop' / 'local_config').exists()
    assert git(b / '.hop', 'status', '--porcelain') == ''


def test_commits_not_pushed_are_kept(project):
    """A patch branch ahead of its origin, current or not, keeps its own
    commits; its next push is a fast forward. A local branch with no origin
    loses .hop/ too."""
    a = project.a
    git(a, 'checkout', '-q', 'ho-patch/1-first')
    (a / 'work.py').write_text('print(2)\n')
    git(a, 'add', 'work.py')
    git(a, 'commit', '-q', '-m', 'work not pushed')
    current_work = git(a, 'rev-parse', 'HEAD').strip()
    git(a, 'checkout', '-q', '-b', 'ho-patch/2-local')
    (a / 'local.py').write_text('print(3)\n')
    git(a, 'add', 'local.py')
    git(a, 'commit', '-q', '-m', 'local only')
    git(a, 'checkout', '-q', 'ho-release/0.1.0')
    git(a, 'commit', '-q', '--allow-empty', '-m', 'release work not pushed')
    release_work = git(a, 'rev-parse', 'HEAD').strip()
    git(a, 'checkout', '-q', 'ho-patch/1-first')

    _migrate(a)

    assert git(a, 'rev-parse', '--abbrev-ref', 'HEAD').strip() == 'ho-patch/1-first'
    assert (a / 'work.py').read_text() == 'print(2)\n'
    for branch, work in (('ho-patch/1-first', current_work), ('ho-release/0.1.0', release_work)):
        git(a, 'merge-base', '--is-ancestor', work, branch)
        git(a, 'merge-base', '--is-ancestor', f'origin/{branch}', branch)
        assert git(a, 'ls-tree', branch, '.hop') == '', branch
        assert '/.hop/' in git(a, 'show', f'{branch}:.gitignore')
    assert git(a, 'ls-tree', 'ho-patch/2-local', '.hop') == ''
    assert git(a, 'show', 'ho-patch/2-local:local.py') == 'print(3)\n'
    assert git(a, 'status', '--porcelain') == ''
    git(a, 'push', '-q', 'origin', 'ho-patch/1-first', 'ho-release/0.1.0')
