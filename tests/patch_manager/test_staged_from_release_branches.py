"""
Since 2.1 (#93), patch merge copies Patches/staged/<id> to no other branch:
patch apply reads each merged patch of its release context on the branch of
its release. On a real git repository.
"""
import subprocess
from types import SimpleNamespace

import git
import pytest

from half_orm_dev.patch_manager import PatchManager


def run(cwd, *args):
    subprocess.run(['git', *args], cwd=cwd, check=True, capture_output=True)


@pytest.fixture
def project(tmp_path):
    base = tmp_path / 'p'
    base.mkdir()
    run(base, 'init', '-q', '-b', 'ho-prod')
    run(base, 'config', 'user.name', 't')
    run(base, 'config', 'user.email', 't@example.org')
    (base / 'app.py').write_text('')
    run(base, 'add', '.')
    run(base, 'commit', '-q', '-m', 'init')
    run(base, 'branch', 'ho-patch/2-beta')
    run(base, 'switch', '-q', '-c', 'ho-release/0.1.0')
    staged = base / 'Patches' / 'staged' / '1-alpha'
    staged.mkdir(parents=True)
    (staged / '01_alpha.sql').write_text('CREATE TABLE alpha ();\n')
    run(base, 'add', '.')
    run(base, 'commit', '-q', '-m', 'alpha staged')
    return base


def _manager(base, branch, shared=True):
    run(base, 'switch', '-q', branch)
    repo = SimpleNamespace(state_is_shared=shared)
    repo.hgit = SimpleNamespace(branch=branch, _HGit__git_repo=git.Repo(base))
    manager = PatchManager.__new__(PatchManager)
    manager._repo = repo
    manager._base_dir = str(base)
    return manager


def test_on_a_patch_branch_read_on_the_release_branch(project):
    manager = _manager(project, 'ho-patch/2-beta')
    assert not (project / 'Patches').exists()
    sources = manager._staged_from_release_branches([('1-alpha', '0.1.0')])
    assert (sources['1-alpha'] / '01_alpha.sql').read_text() == 'CREATE TABLE alpha ();\n'
    manager._staged_sources = sources
    root = sources['1-alpha'].parents[3]
    manager._release_staged_sources()
    assert not root.exists()
    assert manager._staged_sources == {}


def test_on_its_release_branch_the_working_tree(project):
    manager = _manager(project, 'ho-release/0.1.0')
    assert manager._staged_from_release_branches([('1-alpha', '0.1.0')]) == {}


def test_before_2_1_the_working_tree(project):
    manager = _manager(project, 'ho-patch/2-beta', shared=False)
    assert manager._staged_from_release_branches([('1-alpha', '0.1.0')]) == {}


def test_not_on_its_release_branch_either(project):
    manager = _manager(project, 'ho-patch/2-beta')
    assert manager._staged_from_release_branches([('9-ghost', '0.1.0')]) == {}
