"""
Tests for half_orm_dev.venv_setup: create_project_venv() and
sync_project_venv().

Focused on testing:
- Correct subprocess commands for venv creation and pip install
- Error handling (VenvSetupError) on failure of either step
- Platform-aware python/pip path resolution
- Dependencies installed again only when pyproject.toml or
  requirements.txt changed
"""

import subprocess
import sys
import pytest
from pathlib import Path
from unittest.mock import Mock, patch

from half_orm_dev.venv_setup import (
    create_project_venv, sync_project_venv, dependencies_fingerprint,
    VenvSetupError, _venv_bin_paths, STAMP_FILE, fingerprint_of,
    requirements_of, backup_venv, restore_venv, install_requirements,
)


def _fake_venv(cmd, **kwargs):
    """subprocess.run stand-in: `python -m venv DIR` creates DIR's python."""
    if cmd[1:3] == ['-m', 'venv']:
        python, _ = _venv_bin_paths(Path(cmd[3]))
        python.parent.mkdir(parents=True)
        python.touch()
    return Mock(returncode=0)


def _commands(mock_run):
    return [c.args[0] for c in mock_run.call_args_list]


class TestVenvBinPaths:
    def test_posix_paths(self):
        with patch('half_orm_dev.venv_setup.sys.platform', 'linux'):
            python, pip = _venv_bin_paths(Path('/proj/.venv'))
        assert python == Path('/proj/.venv/bin/python')
        assert pip == Path('/proj/.venv/bin/pip')

    def test_windows_paths(self):
        with patch('half_orm_dev.venv_setup.sys.platform', 'win32'):
            python, pip = _venv_bin_paths(Path('C:/proj/.venv'))
        assert python == Path('C:/proj/.venv/Scripts/python.exe')
        assert pip == Path('C:/proj/.venv/Scripts/pip.exe')


class TestCreateProjectVenv:
    @patch('half_orm_dev.venv_setup.subprocess.run')
    def test_creates_venv_and_installs_project(self, mock_run, tmp_path):
        mock_run.side_effect = _fake_venv

        result = create_project_venv(tmp_path)

        assert mock_run.call_count == 2

        venv_call = mock_run.call_args_list[0]
        assert venv_call.args[0] == [sys.executable, '-m', 'venv', str(tmp_path / '.venv')]

        install_call = mock_run.call_args_list[1]
        python, pip = _venv_bin_paths(tmp_path / '.venv')
        assert install_call.args[0] == [str(pip), 'install', '-e', '.']
        assert install_call.kwargs['cwd'] == tmp_path

        assert result == python

    @patch('half_orm_dev.venv_setup.subprocess.run')
    def test_venv_creation_failure_raises(self, mock_run, tmp_path):
        mock_run.side_effect = subprocess.CalledProcessError(
            1, ['python', '-m', 'venv'], stderr='disk full'
        )

        with pytest.raises(VenvSetupError, match="disk full"):
            create_project_venv(tmp_path)

    @patch('half_orm_dev.venv_setup.subprocess.run')
    def test_pip_install_failure_raises(self, mock_run, tmp_path):
        def side_effect(cmd, **kwargs):
            if 'venv' in cmd:
                return Mock(returncode=0)
            raise subprocess.CalledProcessError(1, cmd, stderr='no such package')

        mock_run.side_effect = side_effect
        (tmp_path / '.venv').mkdir()

        with pytest.raises(VenvSetupError, match="no such package"):
            create_project_venv(tmp_path)

    @patch('half_orm_dev.venv_setup.subprocess.run')
    def test_pip_install_not_attempted_when_venv_creation_fails(self, mock_run, tmp_path):
        mock_run.side_effect = subprocess.CalledProcessError(1, ['python', '-m', 'venv'], stderr='boom')

        with pytest.raises(VenvSetupError):
            create_project_venv(tmp_path)

        assert mock_run.call_count == 1

    @patch('half_orm_dev.venv_setup.subprocess.run')
    def test_installs_requirements_txt_too(self, mock_run, tmp_path):
        """pip install -e . only reads pyproject.toml."""
        mock_run.side_effect = _fake_venv
        (tmp_path / 'requirements.txt').write_text('pillow\n')

        create_project_venv(tmp_path)

        _, pip = _venv_bin_paths(tmp_path / '.venv')
        assert _commands(mock_run)[2] == [str(pip), 'install', '-r', 'requirements.txt']

    @patch('half_orm_dev.venv_setup.subprocess.run')
    def test_records_the_dependencies_fingerprint(self, mock_run, tmp_path):
        mock_run.side_effect = _fake_venv
        (tmp_path / 'pyproject.toml').write_text('dependencies = []\n')

        create_project_venv(tmp_path)

        stamp = (tmp_path / '.venv' / STAMP_FILE).read_text()
        assert stamp == dependencies_fingerprint(tmp_path)


class TestDependenciesFingerprint:
    def test_changes_with_pyproject(self, tmp_path):
        (tmp_path / 'pyproject.toml').write_text('dependencies = []\n')
        before = dependencies_fingerprint(tmp_path)
        (tmp_path / 'pyproject.toml').write_text('dependencies = ["pillow"]\n')
        assert dependencies_fingerprint(tmp_path) != before

    def test_changes_with_requirements(self, tmp_path):
        (tmp_path / 'pyproject.toml').write_text('dependencies = []\n')
        before = dependencies_fingerprint(tmp_path)
        (tmp_path / 'requirements.txt').write_text('pillow\n')
        assert dependencies_fingerprint(tmp_path) != before

    def test_text_read_from_git_matches_the_file_on_disk(self, tmp_path):
        """git show drops the final newline."""
        (tmp_path / 'pyproject.toml').write_text('dependencies = []\n')
        assert fingerprint_of({'pyproject.toml': 'dependencies = []'}) == \
            dependencies_fingerprint(tmp_path)

    def test_content_moved_between_files_is_a_change(self, tmp_path):
        (tmp_path / 'pyproject.toml').write_text('a')
        (tmp_path / 'requirements.txt').write_text('b')
        before = dependencies_fingerprint(tmp_path)
        (tmp_path / 'pyproject.toml').write_text('ab')
        (tmp_path / 'requirements.txt').write_text('')
        assert dependencies_fingerprint(tmp_path) != before


@pytest.fixture
def project(tmp_path):
    """A project whose .venv was installed with the current dependencies."""
    (tmp_path / 'pyproject.toml').write_text('dependencies = []\n')
    python, _ = _venv_bin_paths(tmp_path / '.venv')
    python.parent.mkdir(parents=True)
    python.touch()
    (tmp_path / '.venv' / STAMP_FILE).write_text(dependencies_fingerprint(tmp_path))
    return tmp_path


class TestSyncProjectVenv:
    @patch('half_orm_dev.venv_setup.subprocess.run')
    def test_without_venv_nothing_is_done(self, mock_run, tmp_path):
        (tmp_path / 'requirements.txt').write_text('pillow\n')

        assert sync_project_venv(tmp_path) is None
        mock_run.assert_not_called()
        assert not (tmp_path / '.venv').exists()

    @patch('half_orm_dev.venv_setup.subprocess.run')
    def test_unchanged_dependencies_run_no_pip(self, mock_run, project):
        python = sync_project_venv(project)

        assert python == _venv_bin_paths(project / '.venv')[0]
        mock_run.assert_not_called()

    @patch('half_orm_dev.venv_setup.subprocess.run')
    def test_changed_dependencies_are_installed(self, mock_run, project):
        mock_run.return_value = Mock(returncode=0)
        (project / 'pyproject.toml').write_text('dependencies = ["pillow"]\n')

        sync_project_venv(project)

        _, pip = _venv_bin_paths(project / '.venv')
        assert _commands(mock_run) == [[str(pip), 'install', '-e', '.']]
        assert mock_run.call_args.kwargs['cwd'] == project
        assert ((project / '.venv' / STAMP_FILE).read_text()
                == dependencies_fingerprint(project))

    @patch('half_orm_dev.venv_setup.subprocess.run')
    def test_venv_never_stamped_is_installed(self, mock_run, project):
        """A .venv made by hand: its content is unknown."""
        mock_run.return_value = Mock(returncode=0)
        (project / '.venv' / STAMP_FILE).unlink()

        sync_project_venv(project)

        assert mock_run.called

    @patch('half_orm_dev.venv_setup.subprocess.run')
    def test_failed_install_is_retried_next_time(self, mock_run, project):
        (project / 'pyproject.toml').write_text('dependencies = ["nowhere"]\n')
        mock_run.side_effect = subprocess.CalledProcessError(
            1, ['pip'], stderr='No matching distribution found for nowhere')

        with pytest.raises(VenvSetupError, match="No matching distribution"):
            sync_project_venv(project)

        assert ((project / '.venv' / STAMP_FILE).read_text()
                != dependencies_fingerprint(project))


class TestRequirementsOf:
    def test_project_dependencies_then_requirements_txt(self):
        contents = {
            'pyproject.toml': '[project]\ndependencies = ["half_orm_dev==2.0.0", "pillow"]\n',
            'requirements.txt': '# pinned\nredis==8.1.0\n\n',
        }
        assert requirements_of(contents, lambda path: None) == [
            'half_orm_dev==2.0.0', 'pillow', 'redis==8.1.0']

    def test_dynamic_dependencies_read_from_their_files(self):
        contents = {'pyproject.toml': (
            '[project]\ndynamic = ["dependencies"]\n'
            '[tool.setuptools.dynamic]\ndependencies = {file = ["deps.txt"]}\n')}
        files = {'deps.txt': 'pillow==13.0.0\n'}
        assert requirements_of(contents, files.get) == ['pillow==13.0.0']

    def test_missing_dynamic_file_is_an_error(self):
        contents = {'pyproject.toml': (
            '[project]\ndynamic = ["dependencies"]\n'
            '[tool.setuptools.dynamic]\ndependencies = {file = "deps.txt"}\n')}
        with pytest.raises(VenvSetupError, match="deps.txt not found"):
            requirements_of(contents, lambda path: None)

    def test_invalid_pyproject_is_an_error(self):
        with pytest.raises(VenvSetupError, match="Invalid pyproject.toml"):
            requirements_of({'pyproject.toml': '[project'}, lambda path: None)


class TestBackupRestore:
    def test_restored_copy_replaces_the_modified_venv(self, project):
        python = _venv_bin_paths(project / '.venv')[0]
        python.write_text('before')
        backup = backup_venv(project, project / '.hop' / 'backups' / 'venv-1.0.0')

        python.write_text('half installed')
        (project / '.venv' / 'added').touch()
        restore_venv(project, backup)

        assert python.read_text() == 'before'
        assert not (project / '.venv' / 'added').exists()
        assert not backup.exists()

    def test_symlinks_are_copied_as_links(self, project):
        """A venv's python is a link to the base interpreter."""
        link = project / '.venv' / 'bin' / 'python3'
        link.symlink_to('python')

        backup = backup_venv(project, project / 'venv-copy')

        assert (backup / 'bin' / 'python3').is_symlink()


class TestInstallRequirements:
    @patch('half_orm_dev.venv_setup.subprocess.run')
    def test_requirements_go_through_a_temporary_file(self, mock_run, project):
        seen = []

        def run(cmd, **kwargs):
            seen.append(Path(cmd[-1]).read_text())
            return Mock(returncode=0)
        mock_run.side_effect = run

        install_requirements(project, ['pillow==13.0.0', 'redis'])

        _, pip = _venv_bin_paths(project / '.venv')
        cmd = mock_run.call_args.args[0]
        assert cmd[:3] == [str(pip), 'install', '-r']
        assert seen == ['pillow==13.0.0\nredis\n']
        assert not Path(cmd[-1]).exists()
        assert mock_run.call_args.kwargs['cwd'] == project

    @patch('half_orm_dev.venv_setup.subprocess.run')
    def test_failure_names_the_requirements(self, mock_run, project):
        mock_run.side_effect = subprocess.CalledProcessError(
            1, ['pip'], stderr='No matching distribution')

        with pytest.raises(VenvSetupError, match="pillow==99.*No matching distribution"):
            install_requirements(project, ['pillow==99'])

    @patch('half_orm_dev.venv_setup.subprocess.run')
    def test_nothing_to_install_runs_no_pip(self, mock_run, project):
        install_requirements(project, [])
        mock_run.assert_not_called()
