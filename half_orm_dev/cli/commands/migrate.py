"""
Migrate command - Apply repository migrations after half_orm_dev upgrade.

This command runs pending migrations when the installed half_orm_dev version
is newer than the repository's hop_version in .hop/config.
"""

from pathlib import Path

import click
from half_orm_dev import migration_manager as migration_manager_module
from half_orm_dev.repo import Repo, RepoError
from half_orm_dev.migration_manager import (
    MigrationManager, BREAKING_CHANGES_NOTE_URL, HALF_ORM_BREAKING_CHANGES_URL)
from half_orm import utils


def announce_breaking_changes(repo, config_version: str, installed_version: str) -> bool:
    """Say what a migration breaks, before it is confirmed.

    Two kinds of breaking change, shown differently:

    * half-orm's, when its major version changes: what the application's
      code must change. They are documented on half-orm's site, so a link
      is enough -- migrating happens on a development machine.
    * half_orm_dev's: what the migration about to run does to the
      repository. The title of each change, since that is what is being
      confirmed, and a link to the note.

    Returns:
        True when there was something to announce, and the migration calls
        for an explicit "yes" rather than a y/n.
    """
    mgr = MigrationManager(repo)
    major_change = mgr.half_orm_major_change(config_version, installed_version)
    notes = mgr.get_breaking_changes(config_version, installed_version)

    if major_change:
        from_major, to_major = major_change
        click.echo(utils.Color.bold(
            f"⚠️  half-orm {from_major}.x → {to_major}.x: a major release, "
            "which may require changes to your code."))
        click.echo("   Read what changed, and what to write instead, before going on:")
        click.echo(f"   {HALF_ORM_BREAKING_CHANGES_URL.format(major=to_major)}")
        click.echo()

    if notes:
        click.echo(notes_text(notes, installed_version))

    return bool(major_change or notes)


def note_label(note: dict, installed_version: str) -> str:
    """The version a note is headed with: its own.

    A note named after a final version (1.0.0) is also shown when migrating
    to one of its pre-releases (1.0.0-a1): it is then headed with the
    version being installed, not with one that does not exist yet.
    """
    from packaging import version
    try:
        if version.parse(note['version']) > version.parse(installed_version):
            return installed_version
    except Exception:  # pylint: disable=broad-except
        pass
    return note['version']


def note_titles(content: str) -> list:
    """The titles of the changes a note describes: its `##` headings."""
    titles, in_code = [], False
    for line in content.splitlines():
        if line.startswith('```'):
            in_code = not in_code
        elif line.startswith('## ') and not in_code:
            titles.append(line[3:].strip())
    return titles


def notes_text(notes: list, installed_version: str) -> str:
    """What the migration breaks, oldest version first: the title of each
    change, and the link to the note that explains it.

    Printed, not paged: a pager clears the screen when it is closed, and
    quitting it on the first screen skips every note after it -- the "yes"
    that follows would confirm notes nobody saw (#96).
    """
    width = 70
    lines = ['━' * width, "  ⚠️  BREAKING CHANGES", '━' * width]
    for note in notes:
        lines.append(f"\n  half-orm-dev {note_label(note, installed_version)}")
        lines.extend(f"    • {title}" for title in note_titles(note['content']))
        url = BREAKING_CHANGES_NOTE_URL.format(
            line='.'.join(installed_version.split('.')[:2]), version=note['version'])
        lines.append(f"    {url}")
    lines.append(f"\n{'━' * width}")
    notes_dir = Path(migration_manager_module.__file__).parent / 'migrations' / 'hop'
    lines.append("  Read them before going on. Without a network, they are in")
    lines.append(f"  {notes_dir}/BREAKING_CHANGES-<version>.md")
    return '\n'.join(lines) + '\n'


def confirm_breaking_migration() -> bool:
    "Ask for the explicit \"yes\" a breaking migration calls for."
    click.echo("Type \"yes\" to confirm you have read the breaking changes and want to proceed.")
    answer = click.prompt("Proceed?", default="no")
    return answer.strip().lower() == "yes"


@click.command()
@click.option(
    '--verbose', '-v',
    is_flag=True,
    help='Show detailed migration information'
)
def migrate(verbose: bool) -> None:
    """
    Migrate the repository to the installed half-orm-dev.

    Run after upgrading half-orm-dev, from ho-prod, with a clean working
    tree. Runs the migrations between the repository's version (hop_version
    in .hop/config) and the installed one, commits them, and pushes them
    to the origin. Breaking changes, if any, are shown
    first and must be confirmed with "yes". `half_orm dev` alone offers the
    same migration.

    \b
    Examples:
        $ pip install --upgrade half-orm-dev
        $ half_orm dev migrate
    """
    try:
        repo = Repo()

        # Check if we're in a repository
        if not repo.checked:
            click.echo(utils.Color.red("❌ Not in a hop repository"), err=True)
            raise click.Abort()

        # Get current versions
        from half_orm_dev.utils import hop_version
        installed_version = hop_version()
        config_version = repo.config.hop_version

        # Migration needed (comparison > 0)
        click.echo(f"⚠️  {utils.Color.bold('Migration needed:')}")
        click.echo(f"  half_orm_dev {config_version} → {installed_version}")

        # Check current branch
        current_branch = repo.hgit.branch if repo.hgit else 'unknown'
        click.echo(f"  Current branch: {current_branch}")
        click.echo()

        # Check for breaking changes between current and target version
        if announce_breaking_changes(repo, config_version, installed_version):
            confirmed = confirm_breaking_migration()
        else:
            confirmed = click.confirm("Do you want to proceed?", default=False)

        if not confirmed:
            click.echo()
            click.echo("If you want to revert half_orm_dev run:")
            click.echo(f"  pip install half-orm-dev=={config_version}")
        else:
            try:
                click.echo("  Running migrations...")
                result = repo.run_migrations_if_needed(silent=False)

                if result['migration_run']:
                    click.echo(f"\n✓ {utils.Color.green('Migration completed')}")
                    click.echo(f"  Updated .hop/config: hop_version = {installed_version}")

                    warnings = [error for error in result.get('errors', [])
                                if error not in (result.get('regeneration_failures') or [])]
                    if verbose and warnings:
                        click.echo(f"\n⚠️  Warnings during migration:")
                        for error in warnings:
                            click.echo(f"  • {error}")


                    deleted = result.get('orphaned_staged_deleted', [])
                    if deleted:
                        click.echo(f"✓ Deleted {len(deleted)} orphaned ho-staged branch(es)")
                    report_regeneration_failures(result)
                else:
                    click.echo(f"✓ {utils.Color.green('Repository is up to date')}")

            except RepoError as e:
                # Migration failed or branch check failed
                click.echo(utils.Color.red(f"\n❌ {e}"), err=True)
                raise click.Abort()

    except RepoError as e:
        click.echo(utils.Color.red(f"❌ Error: {e}"), err=True)
        raise click.Abort()
    except click.exceptions.Exit:
        raise
    except Exception as e:
        click.echo(utils.Color.red(f"❌ Unexpected error: {e}"), err=True)
        if verbose:
            import traceback
            traceback.print_exc()
        raise click.Abort()


def report_regeneration_failures(result) -> None:
    """The branches where the migration could not regenerate the modules,
    with the full message, then exit with 1. The migration itself is done and pushed:
    once the files are fixed, the next commands that regenerate the modules
    (patch apply, patch merge, release promote) bring the branches up to
    date."""
    failures = result.get('regeneration_failures') or []
    if not failures:
        return
    click.echo(utils.Color.red(
        "\n❌ The repository is migrated, but its modules were not regenerated "
        "on every branch:"), err=True)
    for failure in failures:
        click.echo("", err=True)
        click.echo(failure, err=True)
    raise click.exceptions.Exit(1)
