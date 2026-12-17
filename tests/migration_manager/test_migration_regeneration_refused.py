"""
The migration does not hide a refusal to regenerate the modules.

When tests/conftest.py (or a generated test) was changed by hand,
modules.generate() refuses (ModifiedGeneratedTestsError, with the files and
what to do). The migration used to write one warning line on stderr and end
"successfully", without the commit "Regenerate modules": the conftest was
never updated, unnoticed. The refusal is now in result['errors'] and
result['regeneration_failures'], with the full message, and `migrate` shows
it and exits with 1.
"""
from unittest.mock import Mock, patch

import click
import pytest

from half_orm_dev.cli.commands.migrate import report_regeneration_failures
from half_orm_dev.generated_tests import ModifiedGeneratedTestsError
from half_orm_dev.migration_manager import MigrationManager
from tests.migration_manager.test_migration_manager_workflow import (  # noqa: F401
    mock_repo_with_migration_files)


def _repo():
    repo = Mock()
    repo.production = False
    repo.name = 'myproject'
    repo.base_dir = '/tmp/myproject'
    repo.hgit.get_active_branches_status.return_value = {
        'patch_branches': [],
        'release_branches': [{'name': 'ho-release/0.1.0', 'exists_on_remote': True}],
        'staged_branches': [],
    }
    repo.release_manager.get_release_context_patches.return_value = []
    return repo


def test_the_refusal_is_returned_with_its_full_message():
    repo = _repo()
    refusal = ModifiedGeneratedTestsError(['tests/conftest.py'])
    with patch('half_orm_dev.modules.generate', side_effect=refusal):
        failures = MigrationManager(repo)._regenerate_modules_after_migration('2.0.0-a9', '2.0.0-a10')

    assert len(failures) == 2  # ho-prod and the release branch
    assert failures[0].startswith('Modules not regenerated on ho-prod:')
    assert failures[1].startswith('Modules not regenerated on ho-release/0.1.0:')
    for failure in failures:
        assert 'tests/conftest.py' in failure
        assert 'tests/custom_conftest.py' in failure  # what to do
    repo.hgit.commit.assert_not_called()


def test_no_failure_when_all_is_regenerated():
    repo = _repo()
    with patch('half_orm_dev.modules.generate'), \
            patch('half_orm_dev.modules.stage_generated_tests'):
        failures = MigrationManager(repo)._regenerate_modules_after_migration('2.0.0-a9', '2.0.0-a10')

    assert failures == []


def test_run_migrations_puts_the_refusal_in_the_result(mock_repo_with_migration_files):
    mock_repo, _tmp_path, migrations_root = mock_repo_with_migration_files
    mock_repo.production = False
    mgr = MigrationManager(mock_repo)
    mgr._migrations_root = migrations_root
    failure = "Modules not regenerated on ho-prod:\n" + str(
        ModifiedGeneratedTestsError(['tests/conftest.py']))

    with patch.object(mgr, '_regenerate_modules_after_migration', return_value=[failure]), \
            patch.object(mgr, '_report_after_migration'), \
            patch.object(mgr, '_create_migration_tag'):
        result = mgr.run_migrations(target_version="0.17.1", create_commit=True)

    assert result['regeneration_failures'] == [failure]
    assert failure in result['errors']


def test_migrate_shows_the_refusal_and_exits_with_1(capsys):
    failure = "Modules not regenerated on ho-prod:\n" + str(
        ModifiedGeneratedTestsError(['tests/conftest.py']))

    with pytest.raises(click.exceptions.Exit) as exit_info:
        report_regeneration_failures({'regeneration_failures': [failure], 'errors': [failure]})

    assert exit_info.value.exit_code == 1
    err = capsys.readouterr().err
    assert 'not regenerated' in err
    assert 'tests/conftest.py' in err
    assert 'tests/custom_conftest.py' in err


def test_migrate_says_nothing_more_when_all_went_well(capsys):
    report_regeneration_failures({'regeneration_failures': [], 'errors': []})

    assert capsys.readouterr().err == ''


def test_a_release_branch_is_regenerated_with_its_staged_patches():
    """The modules of the patches staged in a release are not deleted: its
    context is applied on the production schema before generate()."""
    repo = _repo()
    repo.release_manager.get_release_context_patches.return_value = [
        ('1-author', '0.1.0'), ('2-post', '0.1.0')]
    calls = []
    repo.restore_database_from_schema.side_effect = lambda: calls.append('restore')
    repo.patch_manager.apply_patch_files.side_effect = (
        lambda patch_id, model, status=None: calls.append((patch_id, status)))
    with patch('half_orm_dev.modules.generate', side_effect=lambda r: calls.append('generate')), \
            patch('half_orm_dev.modules.stage_generated_tests'):
        MigrationManager(repo)._regenerate_modules_after_migration('2.0.0-a11', '2.1.0-a1')
    repo.release_manager.get_release_context_patches.assert_called_once_with('0.1.0')
    # ho-prod: production only; ho-release/0.1.0: production + its context.
    assert calls == ['restore', 'generate',
                     'restore', ('1-author', 'staged'), ('2-post', 'staged'), 'generate']
