"""
Migration 2.0.0a6 — a pyproject.toml Homepage setuptools accepts

The Homepage of pyproject.toml was the git origin, as is when it was no
network URL: a local path, typically a bare repository on the same disk.
setuptools refuses it ("`project.urls.Homepage` must be url"), so
`pip install -e .` failed -- and with it the project's .venv, which
half_orm dev now installs again when the dependencies change.

This migration rewrites a Homepage that is no URL from the git origin, or
removes it when the origin has no URL either. A valid Homepage, whatever
it is, is left alone.
"""

from pathlib import Path

from half_orm_dev.config import (
    _git_origin_to_https, _homepage_is_valid, _set_pyproject_homepage,
)


def get_description():
    return "pyproject.toml: Homepage that is no URL rewritten from the git origin, or removed"


def migrate(repo):
    pyproject_path = Path(repo.base_dir) / 'pyproject.toml'
    if not pyproject_path.exists():
        return {}
    content = pyproject_path.read_text()
    if _homepage_is_valid(content):
        return {}

    homepage = _git_origin_to_https(repo.git_origin)
    pyproject_path.write_text(_set_pyproject_homepage(content, homepage))
    repo.stage_maintenance_file('pyproject.toml')
    if homepage:
        print(f"  ✓ pyproject.toml Homepage → '{homepage}'")
    else:
        print("  ✓ pyproject.toml Homepage removed (the git origin is no URL)")
    return {'sync_files': ['pyproject.toml']}
