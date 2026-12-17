"""
Main CLI module - Creates and configures the CLI group
"""

import click
import functools
import os
import subprocess
import sys
from pathlib import Path

import half_orm_dev as _half_orm_dev
from half_orm_dev.utils import hop_version, is_production_checkout
from half_orm_dev.repo import Repo, OutdatedHalfORMDevError
from half_orm_dev.decorators import pop_incomplete_sync
from half_orm_dev import sync_lock
from half_orm import utils
from .commands import ALL_COMMANDS


# What a mirror (a clone whose origin is not the reference repository, see
# HGit.is_mirror) may run: a command, with None for all of it, or the tuple
# of its subcommands. Everything else is reserved to the reference, and a
# command added later is reserved until it is listed here.
MIRROR_COMMANDS = {
    'patch': ('apply',),
    'check': None,
    'restore': None,
}


def _refuse_in_mirror(hgit, command_path):
    """Explain why `command_path` is not run here, and exit."""
    allowed = ', '.join(
        f"{name} {' '.join(subs)}" if subs else name
        for name, subs in MIRROR_COMMANDS.items())
    click.echo(
        f"\n⚠️  '{command_path}' is not available in a mirror.\n\n"
        f"  This clone's origin is not the project's reference repository:\n"
        f"    origin:    {hgit.remote_origin}\n"
        f"    reference: {hgit.origin_url}\n\n"
        f"  A mirror runs only: {allowed}.\n"
        f"  Run '{command_path}' in a clone of the reference repository.\n",
        err=True)
    sys.exit(1)


def _refusal_command(cmd_name, refuse):
    """A placeholder that accepts any arguments and runs `refuse`."""
    @click.command(
        cmd_name,
        context_settings={'allow_extra_args': True, 'ignore_unknown_options': True},
    )
    def _refused():
        refuse()
    return _refused


class _MirrorGroup(click.Group):
    """A command group cut down to the subcommands a mirror may run."""

    def __init__(self, full_group, allowed, hgit):
        super().__init__(
            name=full_group.name, help=full_group.help,
            callback=full_group.callback, params=full_group.params,
            commands={name: full_group.commands[name] for name in allowed})
        self.__full_group = full_group
        self.__hgit = hgit

    def get_command(self, ctx, cmd_name):
        cmd = super().get_command(ctx, cmd_name)
        if cmd is None and cmd_name in self.__full_group.commands:
            return _refusal_command(
                cmd_name,
                lambda: _refuse_in_mirror(self.__hgit, f"{self.name} {cmd_name}"))
        return cmd


class Hop:
    """Sets the options available to the hop command"""

    def __init__(self):
        self.__repo: Repo = None
        self.__hop_upgrade_error: OutdatedHalfORMDevError = None

        # Try to initialize Repo, catch version errors
        try:
            self.__repo = Repo()  # Utilise le singleton
        except OutdatedHalfORMDevError as e:
            # Capture the error but don't raise it yet
            self.__hop_upgrade_error = e

        self.__available_cmds = self._determine_available_commands()

    def _determine_available_commands(self):
        """
        Determine which commands are available based on context.

        Returns different command sets based on:
        - Repository status (checked/unchecked)
        - Development mode (devel flag - metadata presence)
        - Environment (production flag)

        Note: When needs_hop_upgrade is true, commands will still be added
        but will be blocked by the decorator at execution time.
        """
        if self.needs_hop_upgrade:
            return []  # handled at invocation time in the dev group callback

        if not self.repo_checked:
            # Outside hop repository - commands for project initialization
            return ['init', 'clone']

        # PRODUCTION ENVIRONMENT — read-only, no migrations, no dev commands
        if self.__repo.database.production:
            return ['upgrade', 'rollback']

        # MIRROR — a migration commits and pushes on every branch: it is the
        # reference repository's to run (see get_command for the message).
        if self.is_mirror:
            if self.__repo.needs_migration():
                return []
            return list(MIRROR_COMMANDS)

        if self.__repo.needs_migration():
            return ['migrate']

        # Inside hop repository
        if not self.__repo.devel:
            # Sync-only mode (no metadata)
            return ['sync-package', 'check']

        # DEVELOPMENT ENVIRONMENT - Patch development
        return ['patch', 'release', 'quick-fix', 'check', 'set-git-origin',
                'revert-migration', 'recover', 'restore']

    @property
    def repo_checked(self):
        """Returns whether we are in a repo or not."""
        return self.__repo and self.__repo.checked

    @property
    def is_mirror(self):
        """Whether this clone is a mirror of the reference repository."""
        hgit = self.__repo.hgit if self.repo_checked else None
        return bool(hgit and hgit.is_mirror)

    @property
    def hgit(self):
        """The repository's HGit, if any."""
        return self.__repo.hgit if self.repo_checked else None

    @property
    def needs_hop_upgrade(self):
        """Returns whether half_orm_dev needs to be upgraded."""
        return self.__hop_upgrade_error is not None

    @property
    def hop_upgrade_error(self):
        """Returns the upgrade error if any."""
        return self.__hop_upgrade_error

    @property
    def state(self):
        """Returns the state of the repo."""
        return self.__repo.state if self.__repo else "Not in a repository"

    @property
    def available_commands(self):
        """Returns the list of available commands."""
        return self.__available_cmds


def create_cli_group():
    """
    Creates and returns the CLI group with appropriate commands.

    Returns:
        click.Group: Configured CLI group
    """
    hop = Hop()

    def check_version_before_invoke(f, allow_on_downgrade=False):
        """Decorator to check version before invoking any command.

        Args:
            f: Function to wrap
            allow_on_downgrade: If True, allow this command even when version is outdated
        """
        @functools.wraps(f)
        def wrapper(*args, **kwargs):
            if hop.needs_hop_upgrade and not allow_on_downgrade:
                # Display formatted error message for version downgrade
                error = hop.hop_upgrade_error
                click.echo("=" * 70, err=True)
                click.echo(f"{utils.Color.red('❌ OUTDATED half_orm_dev VERSION')}", err=True)
                click.echo("=" * 70, err=True)
                click.echo(f"\n  Repository requires: {utils.Color.bold(error.required_version)}", err=True)
                click.echo(f"  Installed version:   {utils.Color.bold(error.installed_version)}", err=True)
                click.echo(f"\n  Your installed version is OLDER than the repository requirement.", err=True)
                click.echo(f"  All commands are blocked for safety.", err=True)
                click.echo(f"\n  Please upgrade half_orm_dev:", err=True)
                click.echo(f"    {utils.Color.bold(f'pip install --upgrade half_orm_dev=={error.required_version}')}", err=True)
                click.echo("\n" + "=" * 70 + "\n", err=True)
                sys.exit(1)
                raise click.Abort()
            return f(*args, **kwargs)
        return wrapper

    # Create custom Group that auto-decorates commands
    class VersionCheckGroup(click.Group):
        def add_command(self, cmd, name=None):
            """Override to decorate all commands with version check."""
            if isinstance(cmd, click.Command) and cmd.callback:
                cmd.callback = check_version_before_invoke(cmd.callback)
            super().add_command(cmd, name)

        def get_command(self, ctx, cmd_name):
            cmd = super().get_command(ctx, cmd_name)
            if cmd is not None:
                return cmd
            if hop.needs_hop_upgrade:
                # No command is registered while half_orm_dev is too old, so
                # `half_orm dev upgrade` answered "No such command 'upgrade'"
                # before the group callback could say why -- and install the
                # right version, or refuse to on a production server. Resolve
                # the name to a placeholder, and let the callback speak.
                @click.command(
                    cmd_name,
                    context_settings={
                        'allow_extra_args': True,
                        'ignore_unknown_options': True,
                    },
                )
                def _outdated():
                    sys.exit(1)  # not reached: the callback exits or restarts

                return _outdated
            if hop.is_mirror and hop._Hop__repo.needs_migration():
                config_version = hop._Hop__repo.config.hop_version

                def refuse():
                    click.echo(
                        f"\n⚠️  Command '{cmd_name}' is not available: this repository "
                        f"is at half-orm-dev {config_version}, and its migration "
                        f"to {hop_version()} is run in the reference repository, "
                        f"not in a mirror.\n\n"
                        f"  Either pull the migrated repository, or install the "
                        f"version it requires:\n"
                        f"    pip install half-orm-dev=={config_version}\n",
                        err=True)
                    sys.exit(1)

                return _refusal_command(cmd_name, refuse)
            if hop.is_mirror and cmd_name in ALL_COMMANDS:
                return _refusal_command(
                    cmd_name, lambda: _refuse_in_mirror(hop.hgit, cmd_name))
            # Unknown command — show a specific message when migration is needed.
            if hop.repo_checked and hop._Hop__repo.needs_migration():
                installed_version = hop_version()
                config_version = hop._Hop__repo.config.hop_version

                @click.command(
                    cmd_name,
                    context_settings={
                        'allow_extra_args': True,
                        'ignore_unknown_options': True,
                    },
                )
                @click.pass_context
                def _migration_required(ctx):
                    click.echo(
                        f"\n⚠️  Command '{cmd_name}' is not available: migration required.\n\n"
                        f"  Repository version: {config_version}\n"
                        f"  Installed version:  {installed_version}\n\n"
                        f"  Apply migration:  half_orm dev migrate\n"
                        f"  Revert version:   pip install half-orm-dev=={config_version}\n",
                        err=True,
                    )
                    sys.exit(1)

                return _migration_required
            return None

    @click.group(cls=VersionCheckGroup, invoke_without_command=True)
    @click.version_option(
        version=hop_version(),
        prog_name='half_orm dev',
        # The package path is what settles the recurring question: an
        # editable install runs the working tree, a released wheel does
        # not, and `half_orm --version` answers for the ORM, not for
        # half_orm_dev.
        message=f'%(prog)s %(version)s ({Path(_half_orm_dev.__file__).resolve().parent})',
    )
    @click.pass_context
    def dev(ctx):
        """halfORM development tools - Git-centric patch management and database synchronization"""
        # Nothing left over from an earlier run in the same process (#80).
        pop_incomplete_sync()
        # Which half_orm_dev is running, on every command: a stale
        # install silently answers for the working tree otherwise, and
        # the output looks like a bug in the tool rather than in the
        # environment. `check` is left out - it already opens with the
        # same version plus whether a newer one exists.
        if ctx.invoked_subcommand not in (None, 'check'):
            click.echo(utils.Color.blue(f"half_orm dev {hop_version()}"))

        if hop.needs_hop_upgrade:
            error = hop.hop_upgrade_error
            required = error.required_version
            installed = error.installed_version
            if error.base_dir and is_production_checkout(error.base_dir):
                # Nothing is installed behind an operator's back on a
                # production server: the version is a decision.
                click.echo(utils.Color.red(
                    f"\n  This repository requires half-orm-dev {required} "
                    f"(installed: {installed})."), err=True)
                click.echo("  Production server: nothing is installed automatically.", err=True)
                click.echo("  Install it, then run the command again:", err=True)
                click.echo(f"    pip install half-orm-dev=={required}", err=True)
                sys.exit(1)
            click.echo(f"\n  This repository requires half-orm-dev {required} "
                       f"(installed: {installed}).")
            click.echo(f"  Installing the required version...")
            try:
                subprocess.run(
                    [sys.executable, '-m', 'pip', 'install', f'half-orm-dev=={required}'],
                    check=True,
                )
            except subprocess.CalledProcessError:
                click.echo(f"\n  Installation failed.", err=True)
                click.echo(f"  Run manually: pip install half-orm-dev=={required}", err=True)
                sys.exit(1)
            click.echo(f"  ✓ half-orm-dev {required} installed. Restarting...\n")
            os.execv(sys.argv[0], sys.argv)
            return

        if ctx.invoked_subcommand is None:
            # Show repo state when no subcommand is provided
            if hop.is_mirror:
                click.echo(hop.state)
                click.echo(f"\n{utils.Color.bold('Mirror')}: this clone's origin is not "
                           "the reference repository.")
                if hop._Hop__repo.needs_migration():
                    click.echo("  Its migration is run in the reference repository: "
                               "pull it once migrated.")
                else:
                    click.echo(f"\n{utils.Color.bold('Available commands:')}")
                    for name, subs in MIRROR_COMMANDS.items():
                        label = f"{name} {' '.join(subs)}" if subs else name
                        click.echo(f"  • {utils.Color.bold(label)}")
                click.echo()
            elif hop.repo_checked:
                # Check if migration is needed
                if hop._Hop__repo.needs_migration():
                    # Propose automatic migration
                    from half_orm_dev.repo import RepoError
                    installed_version = hop_version()
                    config_version = hop._Hop__repo.config.hop_version
                    current_branch = hop._Hop__repo.hgit.branch if hop._Hop__repo.hgit else 'unknown'

                    click.echo(f"\n{'='*70}")
                    click.echo(f"✨ {utils.Color.bold('Repository Migration Available')} ✨")
                    click.echo(f"{'='*70}")
                    click.echo(f"\n  Repository version: {config_version}")
                    click.echo(f"  Installed version:  {installed_version}")
                    click.echo(f"  Current branch:     {current_branch}")
                    click.echo(f"\n  A migration is needed to update the repository structure.")
                    click.echo(f"  This will:")
                    click.echo(f"    • Switch to ho-prod branch (if not already there)")
                    click.echo(f"    • Update repository configuration")
                    click.echo(f"    • Sync changes to all active branches")
                    click.echo(f"\n  💡 You can interrupt (Ctrl+C) to backup .git/ if needed.")
                    click.echo(f"\n{'='*70}\n")

                    # What the migration breaks, if anything: this path used
                    # to migrate without showing any breaking change at all.
                    from half_orm_dev.cli.commands.migrate import (
                        announce_breaking_changes, confirm_breaking_migration)
                    if announce_breaking_changes(
                            hop._Hop__repo, config_version, installed_version):
                        apply = confirm_breaking_migration()
                    else:
                        apply = click.confirm("Apply migration now?", default=True)

                    # Ask for confirmation
                    if apply:
                        click.echo()

                        # Switch to ho-prod if needed
                        if current_branch != 'ho-prod':
                            try:
                                click.echo(f"  Switching to ho-prod...")
                                hop._Hop__repo.hgit.checkout('ho-prod')
                                click.echo(f"  ✓ Now on ho-prod")
                                click.echo()
                            except Exception as e:
                                click.echo(utils.Color.red(f"  ❌ Failed to switch to ho-prod: {e}"), err=True)
                                click.echo(f"\n  Please switch manually: git checkout ho-prod", err=True)
                                click.echo(f"  Then run: half_orm dev migrate\n", err=True)
                                raise click.Abort()

                        # Run migration
                        try:
                            click.echo(f"  Running migrations...")
                            result = hop._Hop__repo.run_migrations_if_needed(silent=False)

                            if result['migration_run']:
                                click.echo(f"\n✓ {utils.Color.green('Migration completed')}")
                                click.echo(f"  Updated .hop/config: hop_version = {installed_version}")
                                click.echo(f"  Synced .hop/ to active branches")
                                click.echo()

                                # Return to original branch if we switched
                                if current_branch != 'ho-prod':
                                    try:
                                        click.echo(f"  Returning to {current_branch}...")
                                        hop._Hop__repo.hgit.checkout(current_branch)
                                        click.echo(f"  ✓ Back on {current_branch}\n")
                                    except Exception:
                                        click.echo(f"  ⚠️  Could not return to {current_branch}", err=True)
                                        click.echo(f"  You are now on ho-prod\n", err=True)
                                from half_orm_dev.cli.commands.migrate import (
                                    report_regeneration_failures)
                                report_regeneration_failures(result)
                            else:
                                click.echo(f"✓ {utils.Color.green('Repository is up to date')}\n")

                        except RepoError as e:
                            click.echo(utils.Color.red(f"\n❌ Migration failed: {e}\n"), err=True)
                            raise click.Abort()
                    else:
                        # User declined migration
                        click.echo(f"\n  Migration declined.")
                        click.echo(f"  All commands are blocked until migration is complete.")
                        click.echo(f"\n  To apply migration later, run:")
                        click.echo(f"    {utils.Color.bold('half_orm dev migrate')}")
                        click.echo(f"\n{'='*70}\n")
                else:
                    # Normal display
                    click.echo(hop.state)
                    click.echo(f"\n{utils.Color.bold('Available commands:')}")

                    # Adapt displayed commands based on environment
                    if hop._Hop__repo.database.production:
                        # Production commands
                        click.echo(f"  • {utils.Color.bold('update')} - Fetch and list available releases")
                        click.echo(f"  • {utils.Color.bold('upgrade [--to-release=X.Y.Z]')} - Apply releases to production")
                    else:
                        # Development commands
                        click.echo(f"  • {utils.Color.bold('patch')}")
                        click.echo(f"  • {utils.Color.bold('release create <level>')} - Create next release (patch/minor/major)")
                        click.echo(f"  • {utils.Color.bold('release promote <target>')} - Promote stage to rc or prod")

                    click.echo(f"\nTry {utils.Color.bold('half_orm dev <command> --help')} for more information.\n")
            else:
                click.echo(hop.state)
                click.echo("\nNot in a hop repository.")
                click.echo(f"\n{utils.Color.bold('Available commands:')}")
                click.echo(f"\n  • {utils.Color.bold('init <package_name>')} - Create new halfORM project.")
                click.echo(f"\n  • {utils.Color.bold('clone <git origin>')} - Clone an existing halfORM project.\n")

    # Add only available commands to the group
    for cmd_name in hop.available_commands:
        if cmd_name in ALL_COMMANDS:
            cmd = ALL_COMMANDS[cmd_name]
            subcommands = MIRROR_COMMANDS.get(cmd_name) if hop.is_mirror else None
            if subcommands:
                cmd = _MirrorGroup(cmd, subcommands, hop.hgit)
            dev.add_command(cmd)

    @dev.result_callback()
    def _end_on_incomplete_sync(*_args, **_kwargs):
        # The command was done but left its .hop/ sync incomplete: say it
        # last, where it is seen, and fail (#80).
        info = pop_incomplete_sync()
        if info:
            click.echo(
                "\n" + utils.Color.red(f"❌ {sync_lock.describe(info)}"), err=True)
            sys.exit(1)

    return dev
