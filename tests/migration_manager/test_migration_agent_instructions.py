"""Migration 2.0.0a9: AGENTS.md and CLAUDE.md for existing projects (#86)."""

import importlib.util
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import half_orm_dev
from half_orm_dev.repo import Repo

SCRIPT = (Path(half_orm_dev.__file__).parent / 'migrations' / '2' / '0' / '0' / 'a9'
          / '00_agent_instructions.py')


def _migration():
    spec = importlib.util.spec_from_file_location('migration_a9_agents', SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _repo(tmp_path):
    repo = Repo.__new__(Repo)
    repo._Repo__base_dir = str(tmp_path)
    repo._Repo__config = SimpleNamespace(package_name='blog')
    return repo


def test_missing_files_are_written_staged_and_synced(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    hgit = Mock()
    monkeypatch.setattr(Repo, 'hgit', property(lambda self: hgit), raising=False)
    result = _migration().migrate(repo)
    assert (tmp_path / 'AGENTS.md').is_file() and (tmp_path / 'CLAUDE.md').is_file()
    assert result == {'sync_files': ['AGENTS.md', 'CLAUDE.md']}
    assert [call.args for call in hgit.add.call_args_list] == [('AGENTS.md',), ('CLAUDE.md',)]


def test_existing_files_are_left_untouched(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    hgit = Mock()
    monkeypatch.setattr(Repo, 'hgit', property(lambda self: hgit), raising=False)
    (tmp_path / 'AGENTS.md').write_text('ours\n')
    result = _migration().migrate(repo)
    assert (tmp_path / 'AGENTS.md').read_text() == 'ours\n'
    assert result == {'sync_files': ['CLAUDE.md']}
