"""
An error half_orm_dev raises on purpose ends the command with its message,
not a traceback; any other exception keeps its traceback.
"""
import ast
import builtins
from pathlib import Path
from unittest.mock import patch

import click
import pytest
from click.testing import CliRunner

import half_orm_dev
from half_orm_dev import cli_extension
from half_orm_dev.cli.expected_errors import ExpectedErrorsGroup
from half_orm_dev.errors import PatchManagerError, ReleaseFileError, RepoError
from half_orm_dev.git_transaction import GitTransactionError
from half_orm_dev.hop_state import HopStateError
from half_orm_dev.migration_manager import MigrationManagerError
from half_orm_dev.unstaging import UnstageError

PACKAGE = Path(half_orm_dev.__file__).parent


@pytest.fixture(autouse=True)
def _no_extension_discovery(monkeypatch):
    """halfORM looks for the installed extensions when it looks up a
    command, and may warn about them: not what is tested here."""
    monkeypatch.setattr('half_orm.cli.discover_extensions', dict)


def _main_with(error):
    """`half_orm dev patch merge`, registered as halfORM does, raising `error`."""
    dev_group = ExpectedErrorsGroup('dev', callback=lambda: None)

    @dev_group.group('patch')
    def patch_group():
        pass

    @patch_group.command('merge')
    def merge():
        raise error

    main = click.Group('half_orm')
    with patch.object(cli_extension, 'create_cli_group', return_value=dev_group):
        cli_extension.add_commands(main)
    return main


@pytest.mark.parametrize('error_class', [
    RepoError, PatchManagerError, ReleaseFileError, MigrationManagerError,
    GitTransactionError, HopStateError, UnstageError])
def test_an_expected_error_is_a_message(error_class):
    result = CliRunner().invoke(
        _main_with(error_class('Dirty files:\n M a.py')), ['dev', 'patch', 'merge'])

    assert result.exit_code == 1
    assert isinstance(result.exception, SystemExit)
    assert result.output == 'Error: Dirty files:\n M a.py\n'


def test_a_defect_keeps_its_traceback():
    result = CliRunner().invoke(
        _main_with(KeyError('version')), ['dev', 'patch', 'merge'])

    assert isinstance(result.exception, KeyError)


def test_every_error_of_the_package_is_expected():
    """An exception class added later must derive from HalfORMDevError."""
    plain = {name for name, obj in vars(builtins).items()
             if isinstance(obj, type) and issubclass(obj, BaseException)}
    strays = [
        f'{path.relative_to(PACKAGE)}: {node.name}'
        for path in PACKAGE.rglob('*.py')
        for node in ast.walk(ast.parse(path.read_text(encoding='utf-8')))
        if isinstance(node, ast.ClassDef) and node.name != 'HalfORMDevError'
        and any(isinstance(base, ast.Name) and base.id in plain for base in node.bases)]

    assert strays == []
