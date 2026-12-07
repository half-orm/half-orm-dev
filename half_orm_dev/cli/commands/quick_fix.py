"""
quick-fix command - Put a change production does not run on ho-prod (#78)
"""

import click

from half_orm import utils
from half_orm_dev.repo import Repo, RepoError
from half_orm_dev.release_manager import ReleaseManagerError


@click.command('quick-fix')
def quick_fix() -> None:
    """
    Put the commits of the current branch on ho-prod, without a version.

    For what production does not run: the README, documentation, an
    example. Run it from a branch of your own, based on ho-prod, whose
    commits touch no file of half_orm_dev (Patches/, .hop/, generated
    code). Under the ho-prod lock, ho-prod is fast-forwarded to the
    branch and merged into every release in preparation (ho-release/*);
    all of them are pushed at once, and the branch is deleted. A conflict
    with a release, or a refused push, leaves every branch as it was.

    No version and no tag: production servers run the frozen
    ho-prod-X.Y.Z branches, so the change reaches them with the next
    release. An urgent fix of running code is a hotfix
    (`release hotfix`).

    \b
    Example:
        $ git switch -c fix-readme ho-prod
        $ git commit -am "README: fix the crontab example"
        $ half_orm dev quick-fix
    """
    try:
        result = Repo().release_manager.quick_fix()
    except (ReleaseManagerError, RepoError) as e:
        raise click.ClickException(str(e))

    click.echo(f"✓ {utils.Color.green('Quick-fix put on ho-prod')}")
    for sha, subject in result['commits']:
        click.echo(f"  {sha[:8]} {subject}")
    for branch in result['merged_releases']:
        click.echo(f"  ✓ Merged into {branch}")
    click.echo(f"  ✓ Deleted {result['branch']}; you are on ho-prod")
