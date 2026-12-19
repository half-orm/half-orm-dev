"""
Tests for MigrationManager._create_migration_tag() and revert_migration().
"""
import pytest
from unittest.mock import Mock
from packaging import version as pkg_version
from half_orm_dev.migration_manager import MigrationManager, MigrationManagerError


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_mock_tag(name: str, annotation: str):
    """Return a Mock that behaves like a GitPython Tag object."""
    tag = Mock()
    tag.name = name
    tag.tag = Mock()
    tag.tag.message = annotation
    return tag


def _make_mgr(extra_tags=None):
    """
    Build a MigrationManager wired to a minimal mock repo.

    extra_tags: list of Mock tag objects present in git_repo.tags
    """
    mock_repo = Mock()
    mock_repo.base_dir = '/fake/repo'

    # Config
    mock_config = Mock()
    mock_config.hop_version = '0.18.0'
    mock_repo.config = mock_config

    # hgit
    mock_git = Mock()
    mock_git_repo = Mock()
    mock_git_repo.git = mock_git
    mock_git_repo.tags = extra_tags or []
    mock_git_repo.head = Mock()
    mock_git_repo.head.commit = Mock()
    mock_git_repo.head.commit.hexsha = 'aabbcc001122'

    mock_hgit = Mock()
    mock_hgit._HGit__git_repo = mock_git_repo
    mock_hgit.acquire_branch_lock = Mock(return_value='lock-ho-prod-99999')
    mock_hgit.release_branch_lock = Mock()
    mock_repo.hgit = mock_hgit

    def compare_versions(v1, v2):
        p1 = pkg_version.parse(v1)
        p2 = pkg_version.parse(v2)
        return 0 if p1 == p2 else (1 if p1 > p2 else -1)
    mock_repo.compare_versions = compare_versions

    mgr = MigrationManager(mock_repo)
    return mgr, mock_repo, mock_git_repo


# ---------------------------------------------------------------------------
# Tests for _create_migration_tag()
# ---------------------------------------------------------------------------

class TestCreateMigrationTag:

    def test_tag_created_with_correct_annotation(self):
        """Tag annotation encodes ho-prod SHA and branch→SHA pairs."""
        mgr, mock_repo, mock_git_repo = _make_mgr()
        mock_repo.hgit.tag_exists.return_value = False
        mock_git_repo.head.commit.hexsha = 'prod111'

        sync_result = {
            'sync_result': {
                'branch_commits': {
                    'ho-patch/3-foo': 'patch333',
                    'ho-release/0.18.0': 'rel444',
                }
            }
        }
        mgr._create_migration_tag('0.17.0', '0.18.0', sync_result)

        mock_repo.hgit.create_tag.assert_called_once()
        tag_name, = [c.args[0] for c in mock_repo.hgit.create_tag.call_args_list]
        assert tag_name == 'ho-migration/0.18.0'

        annotation = mock_repo.hgit.create_tag.call_args[1]['message']
        assert 'Migration from 0.17.0 to 0.18.0' in annotation
        assert 'ho-prod:prod111' in annotation
        assert 'ho-patch/3-foo:patch333' in annotation
        assert 'ho-release/0.18.0:rel444' in annotation

    def test_tag_pushed_to_remote(self):
        """Tag is pushed after creation."""
        mgr, mock_repo, _ = _make_mgr()
        mock_repo.hgit.tag_exists.return_value = False

        mgr._create_migration_tag('0.17.0', '0.18.0', {'sync_result': {'branch_commits': {}}})

        mock_repo.hgit.push_tag.assert_called_once_with('ho-migration/0.18.0')

    def test_stale_tag_deleted_before_creation(self):
        """If a stale tag exists, it is deleted before creating a fresh one."""
        mgr, mock_repo, _ = _make_mgr()
        mock_repo.hgit.tag_exists.return_value = True

        mgr._create_migration_tag('0.17.0', '0.18.0', {'sync_result': {'branch_commits': {}}})

        mock_repo.hgit.delete_local_tag.assert_called_once_with('ho-migration/0.18.0')
        mock_repo.hgit.create_tag.assert_called_once()


# ---------------------------------------------------------------------------
# Tests for revert_migration()
# ---------------------------------------------------------------------------

class TestRevertMigration:
    """Which commits are reverted. On real repositories, end to end:
    tests/e2e/test_revert_migration.py."""

    def _mgr(self, *versions, branches=(), subject=None):
        tags = []
        for from_v, to_v in versions:
            lines = [f"Migration from {from_v} to {to_v}", "ho-prod:prodSHA"]
            tags.append(_make_mock_tag(
                f'ho-migration/{to_v}', '\n'.join(lines + [f"{b}:{sha}" for b, sha in branches])))
        mgr, mock_repo, _ = _make_mgr(extra_tags=tags)
        tx = mock_repo.transaction.return_value
        tx.remote_sha.side_effect = lambda b: None if b == 'ho-release/gone' else f'head of {b}'
        subjects = [f"[HOP] Migration from {f} to {t}" for f, t in versions]
        tx._out.side_effect = lambda *args: (
            '\n'.join(f'state{i} {s}' for i, s in enumerate(subjects))
            if args[1] != '-1' else subject or subjects[-1])
        tx.revert.side_effect = lambda sha, onto: f'revert of {sha}'
        return mgr, mock_repo, tx

    def test_the_branches_the_state_and_the_tag_in_one_push(self):
        mgr, repo, tx = self._mgr(
            ('2.1.0-a1', '2.1.0-a2'), branches=[('ho-release/1.0.0', 'relSHA')])

        assert mgr.revert_migration() == '2.1.0-a1'

        assert [c.args for c in tx.update.call_args_list] == [
            ('ho-state', 'revert of state0'), ('ho-prod', 'revert of prodSHA'),
            ('ho-release/1.0.0', 'revert of relSHA')]
        tx.delete_tag.assert_called_once_with('ho-migration/2.1.0-a2')
        tx.publish.assert_called_once()
        repo.hgit.acquire_branch_lock.assert_called_once_with('ho-prod', timeout_minutes=30)
        repo.hgit.release_branch_lock.assert_called_once()

    def test_the_commit_of_someone_else_is_not_reverted(self):
        "Nothing to commit on ho-prod: the tag has the commit that was there."
        mgr, _, tx = self._mgr(('2.1.0-a1', '2.1.0-a2'), subject='[HOP] Merge release 1.0.0')

        mgr.revert_migration()

        assert [c.args[0] for c in tx.update.call_args_list] == ['ho-state']

    def test_a_branch_no_longer_on_the_origin_is_skipped(self):
        mgr, _, tx = self._mgr(
            ('2.1.0-a1', '2.1.0-a2'), branches=[('ho-release/gone', 'relSHA')])

        mgr.revert_migration()

        assert [c.args[0] for c in tx.update.call_args_list] == ['ho-state', 'ho-prod']

    def test_the_last_migration_first(self):
        mgr, _, tx = self._mgr(('2.1.0-a1', '2.1.0-a2'), ('2.1.0-a2', '2.1.0-a10'))

        assert mgr.revert_migration() == '2.1.0-a2'

        tx.delete_tag.assert_called_once_with('ho-migration/2.1.0-a10')
        assert tx.update.call_args_list[0].args == ('ho-state', 'revert of state1')

    @pytest.mark.parametrize('from_v, to_v', [('2.0.0-a12', '2.1.0-a2'), ('1.0.0', '2.1.0')])
    def test_the_migration_to_2_1_is_refused(self, from_v, to_v):
        mgr, _, tx = self._mgr((from_v, to_v))

        with pytest.raises(MigrationManagerError, match="cannot be reverted.*ho-state"):
            mgr.revert_migration()
        tx.publish.assert_not_called()

    def test_no_tag_raises_error(self):
        mgr, _, _ = _make_mgr(extra_tags=[])

        with pytest.raises(MigrationManagerError, match="No migration tag found"):
            mgr.revert_migration()

    @pytest.mark.parametrize('annotation', [
        "Migration from 2.1.0-a1 to 2.1.0-a2\nho-release/1.0.0:relSHA",
        "something else\nho-prod:prodSHA"])
    def test_malformed_tag_raises_error(self, annotation):
        mgr, _, _ = _make_mgr(extra_tags=[_make_mock_tag('ho-migration/2.1.0-a2', annotation)])

        with pytest.raises(MigrationManagerError, match="malformed"):
            mgr.revert_migration()
