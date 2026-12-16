"""
Recovery refs (refs/hop/sync/before/<branch>) do not outlive the command
that wrote them (#81).
"""
from unittest.mock import Mock

import git
import pytest

from half_orm_dev.repo import Repo


@pytest.fixture
def repo(tmp_path):
    """A Repo bound to a real git repository with one commit."""
    git_repo = git.Repo.init(tmp_path)
    git_repo.git.config('user.email', 'test@example.com')
    git_repo.git.config('user.name', 'Test')
    (tmp_path / 'README').write_text('x\n')
    git_repo.git.add('README')
    git_repo.git.commit('-m', 'init')

    r = Mock(spec=Repo)
    r.base_dir = str(tmp_path)
    r.hgit = Mock()
    r.hgit._HGit__git_repo = git_repo
    r.hgit.push_branch = Mock()
    r.push_synced_branch = Repo.push_synced_branch.__get__(r, Repo)
    r.drop_leftover_recovery_refs = Repo.drop_leftover_recovery_refs.__get__(r, Repo)
    return r, git_repo, tmp_path


def refs(git_repo):
    return git_repo.git.for_each_ref(
        '--format=%(refname)', 'refs/hop/sync/before/').split()


def test_push_synced_branch_drops_the_ref(repo):
    r, git_repo, _ = repo
    git_repo.git.update_ref('refs/hop/sync/before/ho-prod', 'HEAD')

    r.push_synced_branch('ho-prod')

    r.hgit.push_branch.assert_called_once_with('ho-prod')
    assert refs(git_repo) == []


def test_push_refused_keeps_the_ref(repo):
    r, git_repo, _ = repo
    git_repo.git.update_ref('refs/hop/sync/before/ho-prod', 'HEAD')
    r.hgit.push_branch.side_effect = git.GitCommandError('push', 1)

    with pytest.raises(git.GitCommandError):
        r.push_synced_branch('ho-prod')

    assert refs(git_repo) == ['refs/hop/sync/before/ho-prod']


def test_leftover_refs_dropped_when_no_sync_is_pending(repo):
    r, git_repo, _ = repo
    for branch in ('ho-prod', 'ho-release/0.2.0', 'ho-patch/2-feature'):
        git_repo.git.update_ref(f'refs/hop/sync/before/{branch}', 'HEAD')

    dropped = r.drop_leftover_recovery_refs()

    assert sorted(dropped) == ['ho-patch/2-feature', 'ho-prod', 'ho-release/0.2.0']
    assert refs(git_repo) == []


def test_refs_kept_while_a_sync_is_pending(repo):
    """With .git/hop-sync-lock, the refs are what 'recover' needs."""
    r, git_repo, tmp_path = repo
    git_repo.git.update_ref('refs/hop/sync/before/ho-prod', 'HEAD')
    (tmp_path / '.git' / 'hop-sync-lock').write_text('lock-ho-prod-1\n')

    assert r.drop_leftover_recovery_refs() == []
    assert refs(git_repo) == ['refs/hop/sync/before/ho-prod']
