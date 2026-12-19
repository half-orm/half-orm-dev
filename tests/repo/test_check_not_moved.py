"""An origin the project has left is not used any more (#101)."""
from unittest.mock import Mock

import pytest

from half_orm_dev.errors import RepoError
from half_orm_dev.origin_sync import OriginSync


def _origin_sync(tmp_path, git_origin, remote):
    (tmp_path / '.hop').mkdir()
    (tmp_path / '.hop' / 'config').write_text(
        f'[halfORM]\nhop_version = 2.2.0\ngit_origin = {git_origin}\n')
    repo = Mock(base_dir=str(tmp_path))
    repo.hgit.remote_origin = remote
    return OriginSync(repo)


def test_moved(tmp_path):
    with pytest.raises(RepoError, match='git remote set-url origin git@new.org:a/b.git'):
        _origin_sync(tmp_path, 'git@new.org:a/b.git', 'git@old.org:a/b.git').check_not_moved()


def test_same_repository_written_another_way(tmp_path):
    _origin_sync(tmp_path, 'git@host.org:a/b.git', 'https://host.org/a/b').check_not_moved()


def test_update_production_stops_there():
    """`upgrade` would otherwise answer that there is nothing new."""
    from half_orm_dev.production import Production
    repo = Mock()
    repo.state_is_shared = True
    repo.origin_sync.check_not_moved.side_effect = RepoError('moved')
    production = Production.__new__(Production)
    production._repo = repo
    with pytest.raises(RepoError, match='moved'):
        production.update_production()
