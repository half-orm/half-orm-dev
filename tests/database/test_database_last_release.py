"""The version of the database: X.Y.Z, X.Y.Z.postN for a hotfix (#68), X.Y.Z-rcN (#69)."""

from unittest.mock import Mock, PropertyMock, patch

import pytest

from half_orm_dev.database import Database


@pytest.mark.parametrize('release, expected', [
    ({'major': 1, 'minor': 3, 'patch': 5, 'pre_release': '', 'pre_release_num': ''}, '1.3.5'),
    ({'major': 1, 'minor': 3, 'patch': 5, 'pre_release': 'post', 'pre_release_num': '2'}, '1.3.5.post2'),
    ({'major': 1, 'minor': 3, 'patch': 6, 'pre_release': 'rc', 'pre_release_num': '1'}, '1.3.6-rc1'),
])
def test_last_release_s(release, expected):
    database = Database.__new__(Database)
    with patch.object(Database, 'last_release', new_callable=PropertyMock, return_value=release):
        assert database.last_release_s == expected
