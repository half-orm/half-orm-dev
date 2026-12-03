"""Hotfix files are ordered by number: X.Y.Z.post10 after X.Y.Z.post9."""

from unittest.mock import Mock

from half_orm_dev.release_manager import ReleaseManager


def test_hotfix_patches_in_numeric_order(tmp_path):
    releases = tmp_path / ".hop" / "releases"
    releases.mkdir(parents=True)
    (releases / "1.2.0.txt").write_text("a\n")
    for n in (1, 2, 9, 10):
        (releases / f"1.2.0.post{n}.txt").write_text(f"fix{n}\n")
    repo = Mock()
    repo.base_dir = str(tmp_path)
    repo.releases_dir = str(releases)
    repo.model_dir = str(tmp_path / ".hop" / "model")

    patches = ReleaseManager(repo)._collect_all_version_patches("1.2.0")

    assert patches == ["a", "fix1", "fix2", "fix9", "fix10"]
