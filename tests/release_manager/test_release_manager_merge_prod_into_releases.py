"""
ho-prod merged into the releases in preparation (#72): which conflicts
half_orm_dev settles itself, and which it leaves to the developers.
"""

from unittest.mock import Mock

from git.exc import GitCommandError

from half_orm_dev.release_manager import ReleaseManager


def _manager(conflicted, on_ho_prod):
    git = Mock()
    git.diff.return_value = '\n'.join(conflicted)

    def cat_file(_flag, ref):
        if ref.split(':', 1)[1] not in on_ho_prod:
            raise GitCommandError('cat-file', 128)
    git.cat_file.side_effect = cat_file
    repo = Mock()
    repo.name = 'blog'
    repo.hgit._HGit__git_repo.git = git
    manager = ReleaseManager.__new__(ReleaseManager)
    manager._repo = repo
    return manager, git


def test_owned_files_are_settled_with_ho_prod():
    conflicted = ['.hop/config', '.hop/releases/0.0.1-patches.toml',
                  'blog/ho_baseclasses.py', 'blog/ho_typeddicts.py',
                  'blog/public/__init__.py']
    manager, git = _manager(conflicted, on_ho_prod={
        '.hop/config', 'blog/ho_baseclasses.py', 'blog/ho_typeddicts.py',
        'blog/public/__init__.py'})

    assert manager._resolve_prod_merge_conflicts() == []
    taken = [c.args[-1] for c in git.checkout.call_args_list]
    assert taken == ['.hop/config', 'blog/ho_baseclasses.py',
                     'blog/ho_typeddicts.py', 'blog/public/__init__.py']
    assert all(c.args[:2] == ('--theirs', '--') for c in git.checkout.call_args_list)
    # Deleted on ho-prod (the release promoted): deleted here too
    git.rm.assert_called_once_with('-q', '--', '.hop/releases/0.0.1-patches.toml')


def test_the_developers_code_is_left():
    conflicted = ['blog/shared.py', 'blog/public/post.py', 'README.md',
                  'blog/ho_baseclasses.py']
    manager, git = _manager(conflicted, on_ho_prod=set(conflicted))

    assert manager._resolve_prod_merge_conflicts() == [
        'blog/shared.py', 'blog/public/post.py', 'README.md']
    assert [c.args[-1] for c in git.checkout.call_args_list] == ['blog/ho_baseclasses.py']
