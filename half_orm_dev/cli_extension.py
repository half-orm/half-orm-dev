#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
CLI extension integration for half-orm-dev

Provides the halfORM development tools through the unified half_orm CLI interface.
Generates/Patches/Synchronizes a hop Python package with a PostgreSQL database.
"""

import sys
from half_orm.cli import CustomGroup
from .cli import create_cli_group
from .cli.expected_errors import ExpectedErrorsGroup


def add_commands(main_group):
    """
    Required entry point for halfORM extensions.

    Args:
        main_group: The main Click group for the half_orm command
    """

    # Create the dev CLI group with all commands
    dev_group = create_cli_group()

    class DevGroup(ExpectedErrorsGroup, CustomGroup):
        """The registered `dev` group, answering like dev_group does.

        Only commands, callback and options are copied below: a name
        dev_group resolves without registering it (a command refused in a
        mirror, any command while a migration is pending, while
        half_orm_dev is too old) would otherwise be "No such command".
        """

        def get_command(self, ctx, cmd_name):
            cmd = super().get_command(ctx, cmd_name)
            if cmd is not None:
                return cmd
            return dev_group.get_command(ctx, cmd_name)

    # Register it as an extension
    @main_group.group(name='dev', cls=DevGroup)
    def dev():
        """halfORM development tools - project management, patches, and database synchronization"""
        pass

    # Copy all commands from the created group to the registered extension
    for name, command in dev_group.commands.items():
        dev.add_command(command)

    # Copy the callback from the created group
    dev.callback = dev_group.callback

    # ...and the group's own options, which the registration above would
    # otherwise drop: create_cli_group() declares --version there, and a
    # group rebuilt from commands and callback alone would not have it.
    dev.params = list(dev_group.params)

    # ...and what it runs once a command is done: it ends a command whose
    # .hop/ sync is incomplete with an error (#80).
    dev._result_callback = dev_group._result_callback