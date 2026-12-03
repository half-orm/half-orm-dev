"""
Tests for migration 2.0.0a6: a pyproject.toml Homepage setuptools accepts.

Covers half_orm_dev/migrations/2/0/0/a6/00_valid_pyproject_homepage.py.
"""

import importlib.util
from pathlib import Path
from unittest.mock import Mock

import pytest

pytestmark = pytest.mark.compat("2.0.0a6")

MIGRATION_PATH = (
    Path(__file__).resolve().parents[2]
    / "half_orm_dev" / "migrations" / "2" / "0" / "0" / "a6"
    / "00_valid_pyproject_homepage.py"
)

PYPROJECT = (
    '[project]\nname = "p"\n\n'
    '[project.urls]\nHomepage = "{homepage}"\n\n'
    '[tool.setuptools.packages.find]\nwhere = ["."]\n'
)


def _migration():
    spec = importlib.util.spec_from_file_location("valid_pyproject_homepage", MIGRATION_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def repo(tmp_path):
    repo = Mock()
    repo.base_dir = str(tmp_path)
    return repo


def _pyproject(repo, homepage):
    path = Path(repo.base_dir) / "pyproject.toml"
    path.write_text(PYPROJECT.format(homepage=homepage))
    return path


def test_local_path_removed_with_a_local_origin(repo):
    repo.git_origin = "/srv/git/project.git"
    path = _pyproject(repo, "/srv/git/project")

    result = _migration().migrate(repo)

    assert "Homepage" not in path.read_text()
    assert "[tool.setuptools.packages.find]" in path.read_text()
    repo.stage_maintenance_file.assert_called_once_with("pyproject.toml")
    assert result == {"sync_files": ["pyproject.toml"]}


def test_local_path_rewritten_from_a_network_origin(repo):
    """The origin moved to a server, the Homepage stayed a path."""
    repo.git_origin = "git@git.example.com:team/project.git"
    path = _pyproject(repo, "/srv/git/project")

    _migration().migrate(repo)

    assert 'Homepage = "https://git.example.com/team/project"' in path.read_text()


def test_valid_homepage_left_alone(repo):
    repo.git_origin = "/srv/git/project.git"
    path = _pyproject(repo, "https://project.example.org")
    before = path.read_text()

    assert _migration().migrate(repo) == {}

    assert path.read_text() == before
    repo.stage_maintenance_file.assert_not_called()


def test_no_pyproject_nothing_to_do(repo):
    repo.git_origin = "/srv/git/project.git"
    assert _migration().migrate(repo) == {}


def test_it_runs_on_the_way_from_2_0_0a5_to_2_0_0a6():
    from half_orm_dev.migration_manager import MigrationManager

    manager = MigrationManager.__new__(MigrationManager)
    manager._migrations_root = MIGRATION_PATH.parents[4]  # migrations/

    pending = manager.get_pending_migrations("2.0.0-a5", "2.0.0-a6")

    assert [(v, d) for v, d in pending] == [("2.0.0a6", MIGRATION_PATH.parent)]
