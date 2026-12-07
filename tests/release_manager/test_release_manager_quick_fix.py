"""quick-fix (#78): the files a quick-fix cannot change."""

from unittest.mock import Mock

import pytest

from half_orm_dev.release_manager import ReleaseManager


@pytest.fixture
def manager():
    repo = Mock()
    repo.name = 'blog'
    manager = ReleaseManager.__new__(ReleaseManager)
    manager._repo = repo
    return manager


@pytest.mark.parametrize('path', [
    'Patches/42-fix/01.sql', '.hop/config', '.hop/releases/0.1.0-patches.toml',
    'blog/ho_baseclasses.py', 'blog/ho_typeddicts.py', 'blog/__init__.py',
    'blog/public/__init__.py',
])
def test_files_of_half_orm_dev(manager, path):
    assert manager._is_hop_owned(path)


@pytest.mark.parametrize('path', [
    'README.md', 'docs/index.md', 'blog/public/post.py', 'scripts/cron.py',
    'tests/blog/test_x.py', 'other/__init__.py', 'Patches.md',
])
def test_files_of_the_developers(manager, path):
    assert not manager._is_hop_owned(path)
