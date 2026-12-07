"""
Every command of `half_orm dev`, for the documentation.

The real group (`main.create_cli_group`) only holds the commands the current
repository allows: none of the development ones outside a project, none of
the production ones in development. The command reference documents them
all, so it is built from this group instead, read by mkdocs-click.

mkdocs-click hands the help texts to Markdown as they are, which joins the
lines of the blocks Click keeps verbatim (those after a `\\b` line) and reads
`<id>` as an HTML tag. The commands are therefore copied here with their help
turned into Markdown: verbatim blocks become code blocks, `<` is escaped
elsewhere. The commands themselves are left untouched.
"""

import copy
import inspect

import click

from half_orm_dev.cli.commands import (
    init, clone, check, set_git_origin, migrate, revert_migration,
    patch, release, quick_fix, upgrade, rollback, recover, restore)


def help_to_markdown(text: str) -> str:
    """Click help text → Markdown, keeping Click's verbatim blocks verbatim."""
    out = []
    for paragraph in inspect.cleandoc(text).split('\n\n'):
        lines = paragraph.split('\n')
        if lines[0].strip() != '\b':
            out.append(paragraph.replace('<', '&lt;'))
            continue
        lines = lines[1:]
        if lines and lines[0].rstrip().endswith(':') and lines[0] == lines[0].lstrip():
            out.append(f"**{lines[0].rstrip()[:-1]}**")
            lines = lines[1:]
        out.append('```text\n' + inspect.cleandoc('\n'.join(lines)) + '\n```')
    return '\n\n'.join(out)


def for_docs(command: click.Command) -> click.Command:
    """A copy of `command` (and of its subcommands) with Markdown help."""
    command = copy.copy(command)
    if command.help:
        command.help = help_to_markdown(command.help)
    if isinstance(command, click.Group):
        command.commands = {
            name: for_docs(sub) for name, sub in command.commands.items()}
    return command


@click.group()
def dev():
    """halfORM development tools - Git-centric patch management and database synchronization"""


for _command, _name in (
        (init, 'init'), (clone, 'clone'), (check, 'check'),
        (set_git_origin, 'set-git-origin'), (migrate, 'migrate'),
        (revert_migration, 'revert-migration'), (patch, 'patch'),
        (release, 'release'), (quick_fix, 'quick-fix'), (upgrade, 'upgrade'), (rollback, 'rollback'),
        (recover, 'recover'), (restore, 'restore')):
    dev.add_command(for_docs(_command), _name)
