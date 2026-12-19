"""
set-git-origin command - Move the project to another origin
"""

import sys

import click
from half_orm_dev.origin_change import OriginChange
from half_orm_dev.repo import Repo


@click.command('set-git-origin')
@click.argument('new_origin')
@click.option(
    '--without-old-origin', is_flag=True,
    help='The present origin is gone: move what this clone fetched from it last.')
def set_git_origin(new_origin, without_old_origin):
    """Move the project to another origin repository.

    Pushes the branches and tags of the project to NEW_ORIGIN, with the new
    address in .hop/config and in the Homepage of pyproject.toml, in one
    atomic push. Refused, without changing anything, when NEW_ORIGIN cannot
    be reached or holds something else than this project: it must be empty,
    or have the same branches, up to date or behind.

    The old origin is told of the move. Every other clone then has to run:
    git remote set-url origin NEW_ORIGIN

    \b
    Examples:
        half_orm dev set-git-origin git@github.com:user/repo.git
        half_orm dev set-git-origin https://github.com/user/repo.git
    """
    repo = Repo()
    new_origin = new_origin.strip()

    try:
        repo._validate_git_origin_url(new_origin)
    except ValueError as e:
        raise click.BadParameter(str(e), param_hint='new_origin')

    old_origin = repo.git_origin
    if old_origin == new_origin:
        click.echo(f"git-origin is already '{new_origin}'. Nothing to do.")
        return

    result = OriginChange(repo).move_to(new_origin, without_old_origin)

    click.echo(f"  ✓ Branches and tags on the new origin ({result['pushed']} pushed)")
    if result['branches']:
        homepage = f"→ '{result['homepage']}'" if result['homepage'] \
            else "removed (the origin is no URL)"
        click.echo(f"  ✓ pyproject.toml Homepage {homepage} on {', '.join(result['branches'])}")
    click.echo(f"\n✓ git-origin: '{old_origin}' → '{new_origin}'")
    for warning in result['warnings']:
        click.echo(f"\n⚠️  {warning}", err=True)
    click.echo(f"\nIn every other clone: git remote set-url origin {new_origin}")
    if result['warnings']:
        sys.exit(1)
