"""
Tests for migration 2.0.0a6: duplicated or nested patch directories are
reported, read from git without checkout, never removed (#62).

Covers half_orm_dev/migrations/2/0/0/a6/01_report_patch_directories.py.
"""

import importlib.util
from pathlib import Path
from unittest.mock import Mock

import git
import pytest

pytestmark = pytest.mark.compat("2.0.0a6")

MIGRATION_PATH = (
    Path(__file__).resolve().parents[2]
    / "half_orm_dev" / "migrations" / "2" / "0" / "0" / "a6"
    / "01_report_patch_directories.py"
)


def _migration():
    spec = importlib.util.spec_from_file_location("report_patch_directories", MIGRATION_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _commit_tree(git_repo, base: Path, files):
    for path in files:
        target = base / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(path)
    git_repo.git.add('-A')
    git_repo.git.commit('-q', '-m', 'tree')


@pytest.fixture
def project(tmp_path):
    git_repo = git.Repo.init(tmp_path, initial_branch='ho-prod')
    git_repo.git.config('user.email', 'test@example.com')
    git_repo.git.config('user.name', 'test')
    repo = Mock()
    repo.hgit._HGit__git_repo = git_repo
    repo.hgit.branch_exists = Mock(
        side_effect=lambda b: b in [h.name for h in git_repo.heads])
    repo.hgit.get_active_branches_status = Mock(return_value={
        'release_branches': [{'name': 'ho-release/1.0.0'}],
        'patch_branches': [],
    })
    return repo, git_repo, tmp_path


def test_clean_tree_has_no_anomaly(project):
    repo, git_repo, base = project
    _commit_tree(git_repo, base, [
        'Patches/1-a/01.sql', 'Patches/staged/2-b/01.sql',
        'Patches/orphaned/3-c/01.sql', 'Patches/README',
    ])

    assert _migration().anomalies(git_repo, 'ho-prod') == []


def test_duplicate_and_nested_found(project):
    repo, git_repo, base = project
    _commit_tree(git_repo, base, [
        'Patches/1-a/01.sql', 'Patches/staged/1-a/01.sql',
        'Patches/staged/2-b/2-b/01.sql',
    ])

    assert _migration().anomalies(git_repo, 'ho-prod') == [
        '1-a duplicated: Patches/1-a, Patches/staged/1-a',
        '2-b nested: Patches/staged/2-b/2-b',
    ]


def test_unreadable_ref_has_no_anomaly(project):
    repo, git_repo, base = project
    _commit_tree(git_repo, base, ['Patches/1-a/01.sql'])

    assert _migration().anomalies(git_repo, 'no-such-branch') == []


def test_every_active_branch_reported_nothing_changed(project, capsys):
    repo, git_repo, base = project
    _commit_tree(git_repo, base, ['Patches/staged/1-a/01.sql'])
    git_repo.git.checkout('-q', '-b', 'ho-release/1.0.0')
    _commit_tree(git_repo, base, ['Patches/1-a/01.sql'])
    git_repo.git.checkout('-q', 'ho-prod')
    head = git_repo.head.commit.hexsha

    assert _migration().migrate(repo) == {}

    out = capsys.readouterr().out
    assert 'ho-release/1.0.0\n    • 1-a duplicated: Patches/1-a, Patches/staged/1-a' in out
    assert '  ho-prod\n' not in out
    assert git_repo.head.commit.hexsha == head
    assert git_repo.git.status('--porcelain') == ''
    assert not (base / 'Patches' / '1-a').exists()


def test_nothing_printed_without_anomaly(project, capsys):
    repo, git_repo, base = project
    _commit_tree(git_repo, base, ['Patches/1-a/01.sql'])

    assert _migration().migrate(repo) == {}

    assert capsys.readouterr().out == ''


def test_failure_never_blocks_the_migration(capsys):
    repo = Mock()
    repo.hgit.get_active_branches_status.side_effect = RuntimeError("no origin")

    assert _migration().migrate(repo) == {}

    assert "not checked: no origin" in capsys.readouterr().out
