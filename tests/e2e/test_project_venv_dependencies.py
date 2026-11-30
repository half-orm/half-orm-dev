"""
End-to-end test: a dependency added to the project reaches its .venv.

The project's .venv was only installed at clone: a release adding a
dependency to pyproject.toml left it missing, for the application as for
the patch scripts, which moreover ran with half_orm_dev's own interpreter.
Applying a patch now installs the dependencies again when they changed,
and runs the patch scripts in .venv.

Needs the package index: building the project and the dependency uses
setuptools in an isolated build environment.
"""

import pytest

from tests.e2e.conftest import make_project_venv, make_local_package, add_dependency

pytestmark = pytest.mark.e2e

PATCH_ID = '1-new-dependency'
STAMP = '.venv/.hop-dependencies'


def test_new_dependency_is_installed_and_used_by_patch_scripts(project_with_release):
    env = project_with_release
    run = env['run']
    project_dir = env['project_dir']
    venv_python = make_project_venv(project_dir)
    dependency = make_local_package(project_dir.parent.parent / 'hop_e2e_dep')

    run(['half_orm', 'dev', 'patch', 'create', PATCH_ID])
    add_dependency(project_dir, f"hop-e2e-dep @ {dependency.as_uri()}")
    (project_dir / 'Patches' / PATCH_ID / '01_use_dependency.py').write_text(
        "import sys\n"
        "import hop_e2e_dep\n"
        "print(hop_e2e_dep.VALUE, 'with', sys.executable)\n")
    run(['git', 'add', '.'])
    run(['git', 'commit', '-m', 'new dependency'])

    result = run(['half_orm', 'dev', 'patch', 'apply'], check=False)
    assert result.returncode == 0, result.stdout + result.stderr

    assert f"imported from hop_e2e_dep with {venv_python}" in result.stdout
    stamp = project_dir / STAMP
    installed_at = stamp.stat().st_mtime_ns

    # Unchanged dependencies: nothing installed again.
    run(['half_orm', 'dev', 'patch', 'apply'])

    assert stamp.stat().st_mtime_ns == installed_at


def test_without_venv_nothing_is_created(project_with_release):
    """A developer managing their own environment is left alone."""
    env = project_with_release
    run = env['run']
    project_dir = env['project_dir']

    run(['half_orm', 'dev', 'patch', 'create', PATCH_ID])
    run(['half_orm', 'dev', 'patch', 'apply'])

    assert not (project_dir / '.venv').exists()
