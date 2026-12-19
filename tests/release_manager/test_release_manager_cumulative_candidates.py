"""
A release candidate lists the patches of the previous ones too
(X.Y.Z-rc2.txt: those of rc1, then its own): rebuilding the release applies
each patch once. Before 2.1 the checkout of a merge commit brought back the
.hop/releases/ of then, which hid the repetition; since 2.1 (#92) .hop/ is
ho-state and does not move with the checkouts.
"""
from pathlib import Path
from unittest.mock import Mock, patch

from half_orm_dev.release_context import ReleaseContext


def test_each_patch_of_the_candidates_is_applied_once():
    mgr = ReleaseContext.__new__(ReleaseContext)
    mgr._repo = Mock()
    mgr._repo.state_is_shared = True
    mgr._repo.transaction.return_value.entries.return_value = {}  # no .hop/ of before 2.1
    mgr._releases_dir = Path('/nonexistent')
    candidates = {
        '0.1.1-rc1.txt': {'2-a': 'aaaa1111'},
        '0.1.1-rc2.txt': {'2-a': 'aaaa1111', '3-b': 'bbbb2222'},
    }
    mgr._get_label_files = Mock(return_value=[Path(name) for name in candidates])
    mgr.read_release_patches_with_commits = lambda name: candidates[name]

    with patch('half_orm_dev.release_context.ReleaseFile') as release_file:
        release_file.return_value.exists.return_value = False
        mgr._apply_patches_for_version('0.1.1')

    applied = [c.args[0] for c in mgr._repo.patch_manager.apply_patch_files.call_args_list]
    assert applied == ['2-a', '3-b']
