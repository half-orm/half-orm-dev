"""
compat(2.2.0a1, #94): a sync interrupted by an earlier half_orm_dev, which
left .git/hop-sync-lock, stops the commands that change the origin.
"""
import json
from unittest.mock import Mock

import pytest

from half_orm_dev import sync_lock
from half_orm_dev.origin_sync import OriginSync
from half_orm_dev.repo import Repo, RepoError

pytestmark = pytest.mark.compat("2.2.0a1")

LOCK_TAG = 'lock-ho-release-0.2.0-1765870920000'
INFO = {'tag': LOCK_TAG, 'command': 'half_orm dev patch merge', 'started': '2026-12-16 08:42'}


@pytest.fixture
def lock_file(tmp_path):
    (tmp_path / '.git').mkdir()
    return tmp_path / '.git' / 'hop-sync-lock'


def test_no_lock_file(tmp_path, lock_file):
    assert sync_lock.read(str(tmp_path)) is None


def test_read(tmp_path, lock_file):
    lock_file.write_text(json.dumps(INFO))
    assert sync_lock.read(str(tmp_path)) == INFO


def test_read_the_file_of_before_80(tmp_path, lock_file):
    "The lock tag only."
    lock_file.write_text(LOCK_TAG + '\n')
    assert sync_lock.read(str(tmp_path)) == {'tag': LOCK_TAG}


def test_before_the_migration_the_version_of_the_repository_finishes_it():
    text = sync_lock.describe(INFO, '2.1.0-a1')

    assert "'half_orm dev patch merge', started on 2026-12-16 08:42," in text
    assert LOCK_TAG in text
    assert 'pip install half-orm-dev==2.1.0-a1' in text
    assert 'half_orm dev recover' in text


def test_after_the_migration_the_branches_go_back_on_the_origin():
    text = sync_lock.describe({'tag': LOCK_TAG}, None)

    assert 'pip install' not in text
    assert 'git reset --hard origin/<branch>' in text
    assert 'rm .git/hop-sync-lock' in text


@pytest.mark.parametrize('migrated', [False, True])
def test_check_ready_to_change_origin_refuses(tmp_path, lock_file, migrated):
    lock_file.write_text(json.dumps(INFO))
    repo = Mock(spec=Repo)
    repo.base_dir = str(tmp_path)
    repo.hgit = Mock()
    repo.config = Mock(hop_version='2.1.0-a1')
    repo.needs_migration = Mock(return_value=not migrated)

    with pytest.raises(RepoError) as err:
        OriginSync(repo).check_ready_to_change_origin()

    assert ('pip install half-orm-dev==2.1.0-a1' in str(err.value)) is not migrated
