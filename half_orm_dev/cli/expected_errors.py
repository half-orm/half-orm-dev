"""
The errors a command is expected to meet, shown as messages.
"""

import click

from half_orm_dev.errors import HalfORMDevError


class ExpectedErrorsGroup(click.Group):
    """
    A group whose commands end on an error of half_orm_dev with its message
    and exit code 1, not a traceback.

    Any other exception is a defect: its traceback is kept, to report it.
    """

    def invoke(self, ctx):
        try:
            return super().invoke(ctx)
        except HalfORMDevError as e:
            raise click.ClickException(str(e)) from e
