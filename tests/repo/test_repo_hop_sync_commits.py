"""
The .hop/ sync built as commits of a GitTransaction (#87): the same rules
as sync_hop_to_active_branches, without a checkout.
"""

import subprocess
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from half_orm_dev.git_transaction import GitTransaction
from half_orm_dev.repo import Repo


def _git(cwd, *args):
    return subprocess.run(['git', *args], cwd=cwd, check=True,
                          capture_output=True, text=True).stdout.strip()


E = ('100644', 'x' * 40)
F = ('100644', 'y' * 40)


class TestHopCopyChanges:

    def test_source_files_are_copied_and_unchanged_ones_left(self):
        changes = Repo.hop_copy_changes(
            {'.hop/config': E, '.hop/releases/1.0.0-patches.toml': F},
            {'.hop/config': E})
        assert changes == {'.hop/releases/1.0.0-patches.toml': F}

    def test_a_file_the_source_does_not_have_is_removed(self):
        changes = Repo.hop_copy_changes({'.hop/config': E},
                                        {'.hop/config': E, '.hop/old': F})
        assert changes == {'.hop/old': None}

    def test_a_release_the_source_does_not_know_of_is_kept(self):
        """A later release, on a release branch, stays there."""
        changes = Repo.hop_copy_changes(
            {'.hop/releases/1.0.0-patches.toml': E},
            {'.hop/releases/1.0.0-patches.toml': E, '.hop/releases/1.1.0-patches.toml': F})
        assert changes == {}

    def test_a_release_file_of_a_version_the_source_has_is_removed(self):
        """1.0.0 went to rc: its patches file is gone from the source."""
        changes = Repo.hop_copy_changes(
            {'.hop/releases/1.0.0-rc1.txt': E},
            {'.hop/releases/1.0.0-patches.toml': F})
        assert changes == {'.hop/releases/1.0.0-rc1.txt': E,
                           '.hop/releases/1.0.0-patches.toml': None}


@pytest.fixture
def clone(tmp_path):
    """A clone of a bare origin with ho-prod, ho-release/1.0.0 and ho-patch/1-a."""
    origin = tmp_path / 'origin.git'
    _git(tmp_path, 'init', '-q', '--bare', '-b', 'ho-prod', str(origin))
    _git(tmp_path, 'clone', '-q', str(origin), 'a')
    a = tmp_path / 'a'
    for key, value in (('user.email', 't@example.com'), ('user.name', 'T'),
                       ('commit.gpgsign', 'false')):
        _git(a, 'config', key, value)
    (a / '.hop').mkdir()
    (a / '.hop' / 'config').write_text('[halfORM]\n')
    (a / 'code.py').write_text('x = 1\n')
    _git(a, 'add', '.')
    _git(a, 'commit', '-q', '-m', 'init')
    _git(a, 'push', '-q', 'origin', 'HEAD:ho-prod')
    for branch in ('ho-release/1.0.0', 'ho-patch/1-a'):
        _git(a, 'push', '-q', 'origin', f'ho-prod:refs/heads/{branch}')
    _git(a, 'fetch', '-q')
    return a


def _repo(targets, skipped=()):
    repo = SimpleNamespace()
    repo.hop_sync_targets = Mock(return_value=(list(targets), list(skipped)))
    repo.hop_copy_changes = Repo.hop_copy_changes
    repo.add_hop_sync = Repo.add_hop_sync.__get__(repo)
    return repo


def test_add_hop_sync_commits_on_each_target_the_hop_of_the_source(clone):
    tx = GitTransaction(clone)
    prod = tx.local_sha('ho-prod')
    new_prod = tx.commit(prod, 'release', {'.hop/releases/1.0.0-patches.toml': tx.blob('[patches]\n')})
    repo = _repo(['ho-release/1.0.0', 'ho-patch/1-a'], ['ho-patch/0-old (merged)'])

    result = repo.add_hop_sync(tx, 'ho-prod', new_prod, 'new release 1.0.0')

    assert result['synced_branches'] == ['ho-release/1.0.0', 'ho-patch/1-a']
    assert result['skipped_branches'] == ['ho-patch/0-old (merged)']
    for update in tx.updates:
        assert _git(clone, 'show', f'{update.new}:.hop/releases/1.0.0-patches.toml') == '[patches]'
        assert _git(clone, 'show', f'{update.new}:code.py') == 'x = 1'
        assert _git(clone, 'log', '-1', '--format=%s', update.new) == \
            '[HOP] Sync .hop/ from ho-prod (new release 1.0.0)'
        assert update.expected == prod


def test_a_branch_already_in_sync_gets_no_commit(clone):
    tx = GitTransaction(clone)
    result = _repo(['ho-release/1.0.0']).add_hop_sync(tx, 'ho-prod', tx.local_sha('ho-prod'), 'x')
    assert result == {'synced_branches': [], 'skipped_branches': ['ho-release/1.0.0']}
    assert tx.updates == []
