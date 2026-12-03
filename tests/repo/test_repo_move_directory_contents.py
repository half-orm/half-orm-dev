"""Repo.move_directory_contents: rename a directory entry by entry, never
onto an existing entry (#66)."""

import os
from types import SimpleNamespace

from half_orm_dev.repo import Repo


def _fake_repo(tmp_path):
    hgit = SimpleNamespace(mv=lambda src, dst: os.rename(src, dst))
    return SimpleNamespace(base_dir=str(tmp_path), hgit=hgit)


def test_moves_every_entry_and_removes_the_old_directory(tmp_path):
    (tmp_path / 'Patches/orphaned/1-a').mkdir(parents=True)
    (tmp_path / 'Patches/orphaned/1-a/01.sql').write_text('x')
    (tmp_path / 'Patches/orphaned/2-b').mkdir()

    left = Repo.move_directory_contents(
        _fake_repo(tmp_path), 'Patches/orphaned', 'Patches/detached')

    assert left == []
    assert (tmp_path / 'Patches/detached/1-a/01.sql').read_text() == 'x'
    assert (tmp_path / 'Patches/detached/2-b').is_dir()
    assert not (tmp_path / 'Patches/orphaned').exists()


def test_an_existing_entry_is_left_and_reported(tmp_path):
    (tmp_path / 'Patches/orphaned/1-a').mkdir(parents=True)
    (tmp_path / 'Patches/orphaned/2-b').mkdir()
    (tmp_path / 'Patches/detached/1-a').mkdir(parents=True)

    left = Repo.move_directory_contents(
        _fake_repo(tmp_path), 'Patches/orphaned', 'Patches/detached')

    assert left == ['Patches/orphaned/1-a not moved: Patches/detached/1-a exists']
    assert (tmp_path / 'Patches/orphaned/1-a').is_dir()
    assert not (tmp_path / 'Patches/detached/1-a/1-a').exists()
    assert (tmp_path / 'Patches/detached/2-b').is_dir()


def test_nothing_to_do_without_the_old_directory(tmp_path):
    assert Repo.move_directory_contents(
        _fake_repo(tmp_path), 'Patches/orphaned', 'Patches/detached') == []
