"""
The configuration of a project: .hop/config (Config), shared by every clone;
.hop/local_config (LocalConfig), of this one; the Homepage of pyproject.toml,
which follows the Git origin.
"""

from __future__ import annotations

import os
import re
import sys
import urllib.parse

from configparser import ConfigParser
from pathlib import Path
from typing import Optional

from .utils import hop_version


def _git_origin_to_https(git_origin: str) -> str:
    """Convert a git remote URL to its HTTPS equivalent for use as Homepage.

    Handles:
      - [user@]<host>:<path>          → https://<host>/<path>  (scp-like)
      - https://... / http://...      → unchanged, credentials removed
      - git://...                     → https://...
      - ssh://[user@]<host>[:port]/   → https://<host>/
    Strips trailing .git suffix.

    An origin that is no network address -- a local path, file://... --
    gives '': setuptools only accepts a URL with a host as Homepage, and
    `pip install -e .` fails on anything else.
    """
    if not git_origin or not git_origin.strip():
        return ''
    url = git_origin.strip().removesuffix('/').removesuffix('.git')
    if '://' in url:
        try:
            parts = urllib.parse.urlsplit(url)
            host, port = parts.hostname, parts.port
        except ValueError:  # invalid port
            return ''
        if not host or parts.scheme not in ('http', 'https', 'git', 'ssh'):
            return ''
        if parts.scheme in ('http', 'https'):
            netloc = host + (f':{port}' if port else '')
            return f'{parts.scheme}://{netloc}{parts.path}'
        return f'https://{host}{parts.path}'
    # scp-like [user@]host:path -- not a path (C:\..., ./a:b, /a:b)
    match = re.match(r'^(?:[^@/]+@)?([^:/\\]{2,}):(.+)$', url)
    if match:
        host, path = match.groups()
        return f'https://{host}/{path.lstrip("/")}'
    return ''


_HOMEPAGE_LINE = re.compile(r'^Homepage\s*=.*\n?', re.MULTILINE)


def _set_pyproject_homepage(pyproject: str, homepage: str) -> str:
    """
    pyproject.toml text with its [project.urls] Homepage set to homepage,
    or removed when homepage is '' -- with [project.urls], once empty.
    """
    if homepage:
        line = f'Homepage = "{homepage}"\n'
        if _HOMEPAGE_LINE.search(pyproject):
            return _HOMEPAGE_LINE.sub(lambda m: line, pyproject, count=1)
        header = re.search(r'^\[project\.urls\]\s*\n', pyproject, re.MULTILINE)
        if header:
            return pyproject[:header.end()] + line + pyproject[header.end():]
        return pyproject.rstrip('\n') + '\n\n[project.urls]\n' + line
    pyproject = _HOMEPAGE_LINE.sub('', pyproject, count=1)
    # [project.urls] left with no entry before the next table or the end
    return re.sub(r'^\[project\.urls\]\s*\n(?=\s*(?:\[|\Z))', '',
                  pyproject, count=1, flags=re.MULTILINE)


def _homepage_is_valid(pyproject: str) -> bool:
    """False when [project.urls] Homepage is set to something setuptools
    refuses (no scheme or no host); True when it is a URL or absent."""
    match = re.search(r'^Homepage\s*=\s*"([^"]*)"', pyproject, re.MULTILINE)
    if not match:
        return True
    parts = urllib.parse.urlsplit(match.group(1))
    return bool(parts.scheme and parts.netloc)


def _parse_with_half_orm_meta(raw: str) -> 'bool | str':
    """Parse the raw ".hop/config" `with_half_orm_meta` value.

    Stored either as the literal "True"/"False" (booleans, case-insensitive)
    or as a comma-separated allowlist of fully-qualified half_orm_meta.*
    relation names (e.g. "half_orm_meta.identity.user") — passed through
    as-is, half_orm.model.Model does the actual parsing/validation.
    """
    if raw.strip().lower() == 'true':
        return True
    if raw.strip().lower() == 'false' or not raw.strip():
        return False
    return raw.strip()


class Config:
    """
    Configuration manager for half_orm_dev projects.

    Stores project configuration in .hop/config including:
    - package_name: Python package name (immutable, set at init)
    - hop_version: half_orm_dev version
    - git_origin: Git remote URL
    - devel: Development mode flag

    Note: database_name may differ from package_name when cloning with --database-name.
    The package_name is always used for Python module generation.
    """
    __package_name: Optional[str] = None
    __git_origin: str = ''
    __devel: bool = False
    __hop_version: Optional[str] = None
    __with_half_orm_meta: 'bool | str' = False

    def __init__(self, base_dir, **kwargs):
        Config.__file = os.path.join(base_dir, '.hop', 'config')
        # package_name from kwargs takes priority (used during init)
        self.__package_name = kwargs.get('name')
        self.__devel = kwargs.get('devel', False)
        self.__with_half_orm_meta = kwargs.get('with_half_orm_meta', False)
        if os.path.exists(self.__file):
            sys.path.insert(0, base_dir)
            self.read()
        # Fallback to directory name if not set (new project without config)
        if not self.__package_name:
            self.__package_name = Path(base_dir).name

    def read(self):
        "Sets __package_name and __hop_version from .hop/config"
        config = ConfigParser()
        config.read(self.__file)
        self.__hop_version = config['halfORM'].get('hop_version', '')
        self.__git_origin = config['halfORM'].get('git_origin', '')
        self.__devel = config['halfORM'].getboolean('devel', False)
        self.__with_half_orm_meta = _parse_with_half_orm_meta(
            config['halfORM'].get('with_half_orm_meta', 'False')
        )
        # Read package_name from config (takes priority over directory name)
        stored_package_name = config['halfORM'].get('package_name', '')
        if stored_package_name:
            self.__package_name = stored_package_name

    def write(self):
        "Helper: write file in utf8"
        config = ConfigParser()
        self.__hop_version = hop_version()
        data = {
            'hop_version': self.__hop_version,
            'git_origin': self.__git_origin,
            'devel': self.__devel,
            'package_name': self.__package_name or '',
            'with_half_orm_meta': self.__with_half_orm_meta
        }
        config['halfORM'] = data
        with open(Config.__file, 'w', encoding='utf-8') as configfile:
            config.write(configfile)

    @property
    def package_name(self):
        """Returns the package name (alias for name)."""
        return self.__package_name

    @package_name.setter
    def package_name(self, name):
        self.__package_name = name

    @property
    def git_origin(self):
        return self.__git_origin
    @git_origin.setter
    def git_origin(self, origin):
        "Sets the git origin and register it in .hop/config"
        self.__git_origin = origin
        self.write()

    @property
    def hop_version(self):
        return self.__hop_version
    @hop_version.setter
    def hop_version(self, version):
        self.__hop_version = version
        self.write()

    @property
    def devel(self):
        return self.__devel
    @devel.setter
    def devel(self, devel):
        self.__devel = devel

    @property
    def with_half_orm_meta(self):
        return self.__with_half_orm_meta

    @with_half_orm_meta.setter
    def with_half_orm_meta(self, value):
        self.__with_half_orm_meta = value

class LocalConfig:
    """
    Manages local configuration stored in .hop/local_config (not versioned).

    This file contains machine-specific settings that should not be shared
    via Git, such as custom backup directories.
    """
    __backups_dir: Optional[str] = None

    def __init__(self, base_dir):
        self.__file = os.path.join(base_dir, '.hop', 'local_config')
        if os.path.exists(self.__file):
            self.read()

    def read(self):
        """Read local configuration from .hop/local_config"""
        config = ConfigParser()
        config.read(self.__file)
        if 'local' in config:
            self.__backups_dir = config['local'].get('backups_dir')

    def write(self):
        """Write local configuration to .hop/local_config"""
        config = ConfigParser()
        data = {}
        if self.__backups_dir:
            data['backups_dir'] = self.__backups_dir
        if data:
            config['local'] = data
            os.makedirs(os.path.dirname(self.__file), exist_ok=True)
            with open(self.__file, 'w', encoding='utf-8') as configfile:
                config.write(configfile)

    @property
    def backups_dir(self):
        """Returns the configured backups directory, or None if not set"""
        return self.__backups_dir

    @backups_dir.setter
    def backups_dir(self, path):
        """Set the backups directory and save to local_config"""
        self.__backups_dir = path
        self.write()
