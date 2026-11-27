"""
Tests for the commands a mirror may run.

A mirror (a clone whose origin is not the reference repository) runs only
the commands listed in MIRROR_COMMANDS; the others are refused with a
message saying where to run them, not "No such command".
"""

from unittest.mock import Mock, patch

import pytest
from click.testing import CliRunner

from half_orm_dev.cli.main import MIRROR_COMMANDS, Hop, create_cli_group


def _mirror_repo(needs_migration=False):
    repo = Mock()
    repo.checked = True
    repo.devel = True
    repo.database.production = False
    repo.needs_migration.return_value = needs_migration
    repo.config.hop_version = '0.0.1'
    repo.hgit.is_mirror = True
    repo.hgit.origin_url = 'git@git.example.com:team/project.git'
    repo.hgit.remote_origin = '/home/dev/project'
    repo.state = '[repo state]'
    return repo


@pytest.fixture
def mirror_cli():
    with patch('half_orm_dev.cli.main.Repo', return_value=_mirror_repo()):
        yield create_cli_group()


class TestMirrorCommands:

    def test_available_commands_are_the_mirror_ones(self):
        with patch('half_orm_dev.cli.main.Repo', return_value=_mirror_repo()):
            assert Hop().available_commands == list(MIRROR_COMMANDS)

    def test_no_command_while_a_migration_is_needed(self):
        with patch('half_orm_dev.cli.main.Repo',
                   return_value=_mirror_repo(needs_migration=True)):
            assert Hop().available_commands == []

    def test_patch_group_offers_apply_only(self, mirror_cli):
        assert list(mirror_cli.commands['patch'].commands) == ['apply']

    @pytest.mark.parametrize('args, command_path', [
        (['patch', 'create', '42'], 'patch create'),
        (['patch', 'merge'], 'patch merge'),
        (['release', 'create', 'minor'], 'release'),
        (['migrate'], 'migrate'),
        (['set-git-origin', 'git@x:y.git'], 'set-git-origin'),
    ])
    def test_reserved_command_is_refused_with_a_reason(self, mirror_cli, args, command_path):
        result = CliRunner().invoke(mirror_cli, args)

        assert result.exit_code == 1
        assert f"'{command_path}' is not available in a mirror" in result.output
        assert '/home/dev/project' in result.output
        assert 'git@git.example.com:team/project.git' in result.output

    def test_migration_is_left_to_the_reference(self):
        with patch('half_orm_dev.cli.main.Repo',
                   return_value=_mirror_repo(needs_migration=True)):
            cli = create_cli_group()

        result = CliRunner().invoke(cli, ['patch', 'apply'])

        assert result.exit_code == 1
        assert 'reference repository' in result.output
        assert 'pip install half-orm-dev==0.0.1' in result.output

    def test_no_subcommand_lists_the_mirror_commands(self, mirror_cli):
        result = CliRunner().invoke(mirror_cli, [])

        assert 'Mirror' in result.output
        assert 'patch apply' in result.output
        assert 'release' not in result.output
