"""
Tests for mirrors: clones whose origin is not the reference repository.

A mirror is not refused, but nothing is pushed from it: patch numbers are
reserved and branches locked in the reference repository, and a push to
anything else would make them meaningless.
"""

from unittest.mock import Mock, patch

import pytest

from half_orm_dev.hgit import HGit, MirrorRepositoryError, same_repository

REFERENCE = "git@git.example.com:team/project.git"


class TestSameRepository:

    @pytest.mark.parametrize('url_a, url_b', [
        (REFERENCE, REFERENCE),
        (REFERENCE, "https://git.example.com/team/project.git"),
        (REFERENCE, "https://git.example.com/team/project"),
        (REFERENCE, "ssh://git@git.example.com:2222/team/project.git"),
        (REFERENCE, "git@GIT.EXAMPLE.COM:team/project.git/"),
        ("/srv/git/project.git", "file:///srv/git/project.git"),
        ("/srv/git/project.git", "/srv/git/project.git/"),
        ("/srv/git/project.git", "/srv/git/project"),
    ])
    def test_same(self, url_a, url_b):
        assert same_repository(url_a, url_b)

    @pytest.mark.parametrize('url_a, url_b', [
        (REFERENCE, "git@git.example.com:other/project.git"),
        (REFERENCE, "git@mirror.example.com:team/project.git"),
        (REFERENCE, "/home/dev/project"),
        ("/srv/git/project.git", "/srv/git/other.git"),
        (REFERENCE, ""),
        ("", ""),
    ])
    def test_different(self, url_a, url_b):
        assert not same_repository(url_a, url_b)

    def test_home_relative_path(self, monkeypatch, tmp_path):
        monkeypatch.setenv('HOME', str(tmp_path))
        assert same_repository("~/repos/project.git", f"{tmp_path}/repos/project.git")


def _hgit(remote_url, git_origin=REFERENCE):
    """An HGit on a clone whose origin is `remote_url`."""
    repo = Mock()
    repo.git_origin = git_origin
    repo.base_dir = "/tmp/project"
    with patch('git.Repo') as git_repo_cls, \
            patch.object(HGit, 'capture_branches_snapshot', return_value={}):
        git_repo = Mock()
        git_repo.git.remote.return_value = remote_url
        git_repo.active_branch = "ho-patch/42-feature"
        git_repo_cls.return_value = git_repo
        hgit = HGit(repo)
    return hgit, git_repo


class TestMirrorDetection:

    def test_reference_written_differently_is_not_a_mirror(self):
        hgit, _ = _hgit("https://git.example.com/team/project.git")
        assert not hgit.is_mirror

    def test_other_origin_is_a_mirror(self):
        hgit, _ = _hgit("/home/dev/project")
        assert hgit.is_mirror
        assert hgit.origin_url == REFERENCE
        assert hgit.remote_origin == "/home/dev/project"

    def test_empty_git_origin_is_an_error(self):
        with pytest.raises(SystemExit):
            _hgit("/home/dev/project", git_origin="")


class TestMirrorPushes:
    """Every write to origin goes through push() or _push(), and is refused."""

    @pytest.mark.parametrize('write', [
        lambda hgit: hgit.push('origin', 'ho-prod'),
        lambda hgit: hgit.push_branch('ho-patch/42-feature'),
        lambda hgit: hgit.push_tag('ho-patch/42'),
        lambda hgit: hgit.delete_remote_tag('ho-patch/42'),
        lambda hgit: hgit.delete_remote_branch('ho-patch/42-feature'),
    ])
    def test_write_is_refused(self, write):
        hgit, git_repo = _hgit("/home/dev/project")

        with pytest.raises(MirrorRepositoryError, match="mirror"):
            write(hgit)

        git_repo.git.push.assert_not_called()
        git_repo.remote.return_value.push.assert_not_called()

    def test_lock_release_does_not_swallow_the_refusal(self):
        """Lock clean-up treats a failed push as best effort, not this."""
        hgit, git_repo = _hgit("/home/dev/project")

        with pytest.raises(MirrorRepositoryError):
            hgit.release_branch_lock('lock-ho-prod-1704123456789')

        git_repo.git.push.assert_not_called()

    def test_reference_still_pushes(self):
        hgit, git_repo = _hgit(REFERENCE)
        git_repo.remote.return_value.push.return_value = []

        hgit.push_branch('ho-patch/42-feature')

        git_repo.remote.return_value.push.assert_called_once()
