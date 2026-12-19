"""
Tests for the message of `patch create` when the patch number is taken (#64).

The reservation tag ho-patch/N is never deleted, so a number is used only
once. The refusal used to say "Another developer is using this patch
number" whatever held it. It now names the patch holding the number, its
state and what to do.
"""

from unittest.mock import Mock

import pytest

from half_orm_dev.patch_manager import PatchManagerError
from half_orm_dev.release_file import ReleaseFile


@pytest.fixture
def mgr(patch_manager):
    """PatchManager whose tag ho-patch/12 exists, release 1.1.0 in progress."""
    patch_mgr, repo, _, _ = patch_manager
    releases_dir = patch_mgr._releases_dir
    releases_dir.mkdir(parents=True, exist_ok=True)
    repo.hgit = Mock()
    repo.hgit.tag_exists.return_value = True
    repo.hgit.branch_exists.return_value = False
    repo.hgit.get_remote_branches.return_value = []
    repo.release_manager = Mock()
    repo.release_manager.releases_in_preparation.side_effect = lambda: sorted(
        f.stem.replace('-patches', '') for f in releases_dir.glob('*-patches.toml'))
    ReleaseFile('1.1.0', releases_dir).create_empty()
    return patch_mgr, repo


def _refusal(patch_mgr, patch_id='12-add-index'):
    with pytest.raises(PatchManagerError) as exc:
        patch_mgr.patch_create._check_patch_id_available(patch_id)
    message = str(exc.value)
    assert 'Another developer' not in message
    return message


def test_candidate_in_progress(mgr):
    patch_mgr, _ = mgr
    ReleaseFile('1.1.0', patch_mgr._releases_dir).add_patch('12-add-index')

    message = _refusal(patch_mgr)

    assert 'Patch 12-add-index is already in release 1.1.0 (candidate)' in message
    assert 'git checkout ho-patch/12-add-index' in message
    assert 'Choose a different patch number' not in message


def test_staged_in_progress(mgr):
    patch_mgr, _ = mgr
    release = ReleaseFile('1.1.0', patch_mgr._releases_dir)
    release.add_patch('12-add-index')
    release.move_to_staged('12-add-index', 'abc123')

    assert 'already in release 1.1.0 (staged)' in _refusal(patch_mgr)


def test_detached_with_its_branch(mgr):
    patch_mgr, repo = mgr
    (patch_mgr._schema_patches_dir / 'detached' / '12-add-index').mkdir(parents=True)
    repo.hgit.get_remote_branches.return_value = ['origin/ho-detached/12-add-index']

    message = _refusal(patch_mgr)

    assert 'Patch 12-add-index is detached (branch ho-detached/12-add-index)' in message
    assert 'half_orm dev release attach-patch 12-add-index' in message
    assert 'Choose a different patch number' not in message


def test_detached_without_branch(mgr):
    patch_mgr, _ = mgr
    (patch_mgr._schema_patches_dir / 'detached' / '12-add-index').mkdir(parents=True)

    message = _refusal(patch_mgr)

    assert 'Patch 12-add-index is detached.' in message
    assert 'ho-detached/' not in message


def test_released(mgr):
    patch_mgr, _ = mgr
    (patch_mgr._releases_dir / '1.0.0.txt').write_text('12-add-index\n')

    message = _refusal(patch_mgr)

    assert 'Patch 12-add-index was released in 1.0.0' in message
    assert 'used only once' in message
    assert 'Choose a different patch number' in message


def test_no_known_patch(mgr):
    patch_mgr, _ = mgr

    message = _refusal(patch_mgr)

    assert 'Patch number 12 already reserved' in message
    assert 'Tag ho-patch/12 exists' in message
    assert 'Choose a different patch number' in message


def test_other_slug_same_number(mgr):
    patch_mgr, _ = mgr
    ReleaseFile('1.1.0', patch_mgr._releases_dir).add_patch('12-add-index')

    message = _refusal(patch_mgr, '12-other-name')

    assert 'Patch 12-add-index is already in release 1.1.0' in message


def test_same_prefix_other_number_ignored(mgr):
    """Patch 120-x does not hold number 12."""
    patch_mgr, _ = mgr
    ReleaseFile('1.1.0', patch_mgr._releases_dir).add_patch('120-x')

    assert 'Patch number 12 already reserved' in _refusal(patch_mgr)
