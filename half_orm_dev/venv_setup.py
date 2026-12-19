"""
Project virtual environment setup.

Creates a dedicated .venv for a cloned project when it declares its own
runtime dependencies (requirements.txt), so bootstrap scripts and other
project code can import them - separate from whatever environment
half_orm_dev itself happens to be running under.

The dependencies are installed again whenever they change: a release that
adds one to pyproject.toml or requirements.txt brings it into .venv when
it is applied (patch apply, production upgrade), before its scripts run.
"""

import hashlib
import os
import shutil
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path
from typing import Callable, Dict, List, Optional

from half_orm_dev.errors import HalfORMDevError

VENV_DIR = '.venv'
DEPENDENCY_FILES = ('pyproject.toml', 'requirements.txt')
# Fingerprint of DEPENDENCY_FILES at the last successful install.
STAMP_FILE = '.hop-dependencies'


class VenvSetupError(HalfORMDevError):
    """Raised when creating or populating a project virtual environment fails."""
    pass


def _venv_bin_paths(venv_dir: Path) -> tuple[Path, Path]:
    """Return (python, pip) paths for a venv, platform-aware."""
    if sys.platform == 'win32':
        bin_dir = venv_dir / 'Scripts'
        return bin_dir / 'python.exe', bin_dir / 'pip.exe'
    bin_dir = venv_dir / 'bin'
    return bin_dir / 'python', bin_dir / 'pip'


def fingerprint_of(contents: Dict[str, Optional[str]]) -> str:
    """
    Hash of the dependency files' contents ({name: text, or None when the
    file does not exist}). Trailing whitespace is ignored: a file read from
    git (no final newline) and the same file on disk hash alike.
    """
    digest = hashlib.sha256()
    for name in DEPENDENCY_FILES:
        text = contents.get(name)
        if text is not None:
            digest.update(name.encode() + b'\0' + text.rstrip().encode() + b'\0')
    return digest.hexdigest()


def dependencies_fingerprint(project_dir: Path) -> str:
    """Hash of the files declaring the project's dependencies, on disk."""
    return fingerprint_of({
        name: (project_dir / name).read_text() if (project_dir / name).is_file() else None
        for name in DEPENDENCY_FILES
    })


def recorded_fingerprint(project_dir: Path) -> Optional[str]:
    """Fingerprint of the dependencies last installed into .venv, if any."""
    stamp = project_dir / VENV_DIR / STAMP_FILE
    return stamp.read_text().strip() if stamp.is_file() else None


def has_project_venv(project_dir: Path) -> bool:
    venv_python, _ = _venv_bin_paths(project_dir / VENV_DIR)
    return venv_python.exists()


def requirements_of(
    contents: Dict[str, Optional[str]], read_file: Callable[[str], Optional[str]]
) -> List[str]:
    """
    The requirements declared by a version of the project, without the
    project itself: [project].dependencies of pyproject.toml (or, when they
    are dynamic, the files tool.setuptools.dynamic names), then the lines of
    requirements.txt.

    Args:
        contents: {name: text or None} of DEPENDENCY_FILES
        read_file: Reads another file of that version (relative path),
            returning None when it does not exist
    """
    lines: List[str] = []
    pyproject = contents.get('pyproject.toml')
    if pyproject:
        try:
            data = tomllib.loads(pyproject)
        except tomllib.TOMLDecodeError as e:
            raise VenvSetupError(f"Invalid pyproject.toml: {e}") from e
        project = data.get('project', {})
        if 'dependencies' in project.get('dynamic', []):
            files = (data.get('tool', {}).get('setuptools', {}).get('dynamic', {})
                     .get('dependencies', {}).get('file', []))
            for name in [files] if isinstance(files, str) else files:
                text = read_file(name)
                if text is None:
                    raise VenvSetupError(f"Dependency file {name} not found")
                lines += text.splitlines()
        else:
            lines += project.get('dependencies', [])
    requirements = contents.get('requirements.txt')
    if requirements:
        lines += requirements.splitlines()
    return [line for line in (l.strip() for l in lines)
            if line and not line.startswith('#')]


def backup_venv(project_dir: Path, backup: Path) -> Path:
    """
    Copy .venv aside, to put it back as it was if what follows fails.

    A venv cannot move: its scripts and editable installs hold its absolute
    path. The copy is only ever restored at the same place (restore_venv).
    It is a real copy, not hard links: pip rewrites some files in place.
    An earlier copy at the same place (a failed attempt) is replaced.
    """
    backup.parent.mkdir(parents=True, exist_ok=True)
    if backup.exists():
        shutil.rmtree(backup)
    shutil.copytree(project_dir / VENV_DIR, backup, symlinks=True)
    return backup


def restore_venv(project_dir: Path, backup: Path) -> None:
    """Put the copy made by backup_venv back in place of .venv."""
    venv_dir = project_dir / VENV_DIR
    if venv_dir.exists():
        shutil.rmtree(venv_dir)
    backup.rename(venv_dir)


def install_requirements(project_dir: Path, requirements: List[str]) -> None:
    """
    Install requirements into .venv, without (re)installing the project.

    pip resolves, downloads and builds everything before installing: the
    usual failures (no matching version, network, build) leave .venv as it
    was. The fingerprint is not recorded: the project itself is installed
    when its files reach that version (sync_project_venv).
    """
    if not requirements:
        return
    _, venv_pip = _venv_bin_paths(project_dir / VENV_DIR)
    with tempfile.NamedTemporaryFile(
            'w', suffix='.txt', prefix='hop-requirements-', delete=False) as f:
        f.write('\n'.join(requirements) + '\n')
    try:
        subprocess.run(
            [str(venv_pip), 'install', '-r', f.name],
            cwd=project_dir, check=True, capture_output=True, text=True
        )
    except subprocess.CalledProcessError as e:
        raise VenvSetupError(
            f"Failed to install {', '.join(requirements)}: {(e.stderr or '').strip()}"
        ) from e
    finally:
        os.unlink(f.name)


def _install_dependencies(project_dir: Path, venv_dir: Path) -> None:
    """
    Install the project (editable) into the venv, with requirements.txt
    when there is one, then record the dependencies fingerprint.
    """
    _, venv_pip = _venv_bin_paths(venv_dir)
    commands = [[str(venv_pip), 'install', '-e', '.']]
    if (project_dir / 'requirements.txt').is_file():
        commands.append([str(venv_pip), 'install', '-r', 'requirements.txt'])

    for command in commands:
        try:
            subprocess.run(
                command, cwd=project_dir, check=True, capture_output=True, text=True
            )
        except subprocess.CalledProcessError as e:
            raise VenvSetupError(
                f"Failed to install project dependencies into {venv_dir}: "
                f"{(e.stderr or '').strip()}"
            ) from e

    (venv_dir / STAMP_FILE).write_text(dependencies_fingerprint(project_dir))


def create_project_venv(project_dir: Path) -> Path:
    """
    Create project_dir/.venv and install the project into it (editable),
    with requirements.txt when there is one.

    Uses sys.executable (the interpreter running half_orm_dev) to create
    the venv - there is no per-project Python version selection anywhere
    else in half_orm_dev, so this stays consistent with that.

    Args:
        project_dir: Project root (contains pyproject.toml)

    Returns:
        Path to the venv's python executable

    Raises:
        VenvSetupError: If venv creation or the installation fails
    """
    venv_dir = project_dir / VENV_DIR

    try:
        subprocess.run(
            [sys.executable, '-m', 'venv', str(venv_dir)],
            check=True, capture_output=True, text=True
        )
    except subprocess.CalledProcessError as e:
        raise VenvSetupError(
            f"Failed to create virtual environment in {venv_dir}: {e.stderr.strip()}"
        ) from e

    _install_dependencies(project_dir, venv_dir)
    venv_python, _ = _venv_bin_paths(venv_dir)
    return venv_python


def sync_project_venv(project_dir: Path) -> Optional[Path]:
    """
    Bring the project's .venv up to date with its declared dependencies.

    Nothing is created: a project without .venv (a developer managing their
    own environment) is left alone and None is returned. When pyproject.toml
    or requirements.txt changed since the last install, the project is
    installed again; otherwise no pip runs.

    Args:
        project_dir: Project root

    Returns:
        Path to the venv's python executable, or None without .venv

    Raises:
        VenvSetupError: If the installation fails
    """
    if not has_project_venv(project_dir):
        return None

    venv_dir = project_dir / VENV_DIR
    if recorded_fingerprint(project_dir) != dependencies_fingerprint(project_dir):
        _install_dependencies(project_dir, venv_dir)
    return _venv_bin_paths(venv_dir)[0]
