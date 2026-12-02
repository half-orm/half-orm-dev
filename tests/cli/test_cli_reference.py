"""The command reference of the documentation (half_orm_dev.cli.reference)."""

import click

from half_orm_dev.cli.commands import ALL_COMMANDS
from half_orm_dev.cli.reference import dev, help_to_markdown

# Placeholders that raise NotImplementedError: not documented.
STUBS = {'apply_release', 'sync-package'}


def test_reference_documents_every_implemented_command():
    assert set(dev.commands) == set(ALL_COMMANDS) - STUBS


def test_reference_leaves_the_commands_untouched():
    real = ALL_COMMANDS['release']
    assert dev.commands['release'] is not real
    assert dev.commands['release'].commands['promote'] is not real.commands['promote']
    assert '```' not in real.commands['promote'].help


def test_verbatim_block_becomes_a_code_block():
    text = "Summary.\n\n\b\nExamples:\n    $ hop a <id>\n    $ hop b\n\nSee <id>."
    assert help_to_markdown(text) == (
        "Summary.\n\n**Examples**\n\n```text\n$ hop a <id>\n$ hop b\n```"
        "\n\nSee &lt;id>.")


def test_every_help_renders_without_verbatim_marker():
    def walk(command):
        yield command
        if isinstance(command, click.Group):
            for sub in command.commands.values():
                yield from walk(sub)
    for command in walk(dev):
        assert '\b' not in (command.help or ''), command.name
