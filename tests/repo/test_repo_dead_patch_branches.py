"""
Repo.dead_patch_branches: the ho-patch/X of patches already merged (#82).
"""
from unittest.mock import Mock

import git
import pytest

from half_orm_dev.origin_sync import OriginSync
from half_orm_dev.repo import Repo


RELEASES = {
    '0.1.0.txt': '1-first\n',
    '0.2.0-rc1.txt': '2-second\n',
    '0.3.0-patches.toml': (
        '[patches]\n'
        '"3-merged" = { status = "staged", merge_commit = "abc" }\n'
        '"4-in-progress" = { status = "candidate" }\n'),
}


@pytest.fixture
def repo(tmp_path):
    releases = tmp_path / '.hop' / 'releases'
    releases.mkdir(parents=True)
    for name, content in RELEASES.items():
        (releases / name).write_text(content)
    git_repo = git.Repo.init(tmp_path)
    git_repo.git.config('user.email', 'test@example.com')
    git_repo.git.config('user.name', 'Test')
    git_repo.git.add('.hop')
    git_repo.git.commit('-m', 'releases')
    git_repo.git.branch('-M', 'ho-prod')

    r = Mock(spec=Repo)
    r.base_dir = str(tmp_path)
    r.hgit = Mock()
    r.hgit._HGit__git_repo = git_repo
    r.dead_patch_branches = OriginSync(r).dead_patch_branches
    return r, git_repo, releases


EXPECTED = {
    'ho-patch/1-first': 'in release 0.1.0',
    'ho-patch/2-second': 'in release 0.2.0-rc1',
    'ho-patch/3-merged': 'merged into release 0.3.0',
}


def test_from_the_working_tree(repo):
    r, _, _ = repo
    assert r.dead_patch_branches() == EXPECTED


def test_from_a_ref(repo):
    r, git_repo, releases = repo
    # The working tree moves on; the ref still says what was committed.
    (releases / '0.3.0-patches.toml').write_text(
        '[patches]\n"4-in-progress" = { status = "staged", merge_commit = "def" }\n')

    assert r.dead_patch_branches('ho-prod') == EXPECTED
    assert 'ho-patch/4-in-progress' in r.dead_patch_branches()


def test_unknown_ref(repo):
    r, _, _ = repo
    assert r.dead_patch_branches('origin/ho-prod') == {}
