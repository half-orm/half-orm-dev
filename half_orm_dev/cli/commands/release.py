"""
Release command group - Unified release management.

Groups all release-related commands under 'half_orm dev release':
- release create: Create a release and its integration branch
- release promote: Promote a release to rc, production or hotfix
- release hotfix: Reopen the production version for a hotfix
- release apply: Test the whole release, candidate patches included
- release attach-patch: Attach a detached patch to the current release
"""

import click
import sys
from typing import Optional

from half_orm_dev.repo import Repo
from half_orm_dev.release_manager import (
    ReleaseManagerError,
    ReleaseFileError,
    ReleaseVersionError
)
from half_orm_dev.patch_manager import PatchManagerError
from half_orm import utils


@click.group()
def release():
    """
    Release management commands.

    Create a release, promote it to release candidate and to production, or
    reopen the production version for a hotfix.

    \b
    Common workflow:
        1. half_orm dev release create <level>
        2. half_orm dev patch create <patch_id>
        3. half_orm dev patch apply, then commit
        4. half_orm dev patch merge
        5. half_orm dev release promote rc     (optional)
        6. half_orm dev release promote prod
    """
    pass


def _remind_detached_patches(repo) -> None:
    """
    List the detached patches, if any, after `release create`.

    Attaching one is never proposed here: it is a decision of its own,
    taken with `release attach-patch` from the release branch.
    """
    detached = sorted(
        patch_id
        for patch_id, info in repo.patch_manager.get_patch_status_map().items()
        if info.get('status') == 'detached'
    )
    if not detached:
        return
    click.echo(f"{utils.Color.bold('Detached patches')} (not in any release):")
    for patch_id in detached:
        click.echo(f"  • {patch_id}")
    click.echo(f"  To attach one: {utils.Color.bold('half_orm dev release attach-patch <patch_id>')}")
    click.echo()


@release.command('create')
@click.argument(
    'level',
    type=click.Choice(['patch', 'minor', 'major'], case_sensitive=False)
)
@click.option(
    '--force-unstage', is_flag=True, default=False,
    help='Put the staged patches of the higher releases back to candidates')
def release_create(level: str, force_unstage: bool) -> None:
    """
    Create a release and its integration branch.

    LEVEL is the semantic version increment from the latest production tag
    vX.Y.Z (0.0.0 when there is none): patch (1.3.5 → 1.3.6), minor
    (1.3.5 → 1.4.0) or major (1.3.5 → 2.0.0). There is therefore at most
    one release in preparation per level; a level that already has its
    release is refused. So is a release below one that already has staged
    patches: they were validated without it. With --force-unstage, they
    are put back to candidates instead, in the same push, to be merged
    again once the new release is in production: their release branch
    goes back to where it was before its first staging, and a patch
    branch that holds one of them is rebased without it. Never below a
    release that has a release candidate, --force-unstage or not: a
    release candidate is a production, and the next ones are the release
    candidates of that release, then the release itself.

    Run from any branch. On ho-prod, it commits an empty
    .hop/releases/X.Y.Z-patches.toml, creates and pushes ho-release/X.Y.Z,
    and switches to it. Patches are then created for this release and merged
    into its branch. The detached patches, if any, are listed: attaching one
    is left to `release attach-patch`.

    \b
    Examples:
        $ half_orm dev release create patch
        $ half_orm dev release create minor
        $ half_orm dev release create patch --force-unstage
    """
    # Normalize level to lowercase
    level = level.lower()

    try:
        # Get Repo singleton
        repo = Repo()

        # Get ReleaseManager
        release_mgr = repo.release_manager

        click.echo(f"Creating {level} release with integration branch...")
        click.echo()

        # Create new release with integration branch
        result = release_mgr.create_release(level, force_unstage=force_unstage)

        # Extract result info
        version = result['version']
        branch = result['branch']
        patches_file = result['patches_file']

        # Success message
        click.echo(f"✅ {utils.Color.bold('Release created successfully!')}")
        click.echo()
        click.echo(f"  Version:          {utils.Color.bold(version)}")
        click.echo(f"  Release branch:   {utils.Color.bold(branch)}")
        click.echo(f"  Patches file:     {utils.Color.bold(patches_file)}")
        click.echo()
        click.echo(f"📝 Next steps:")
        click.echo(f"  1. Switch to release branch: {utils.Color.bold(f'git checkout {branch}')}")
        click.echo(f"  2. Create patches: {utils.Color.bold(f'half_orm dev patch create <patch_id>')}")
        click.echo(f"  3. Merge patches:  {utils.Color.bold('git checkout ho-patch/<patch_id> && half_orm dev patch merge')}")
        click.echo(f"  4. Promote to RC:  {utils.Color.bold('half_orm dev release promote rc')}")
        click.echo()
        click.echo(f"ℹ️  You are now on {utils.Color.bold(branch)} - patches will be merged here")
        click.echo()

        _remind_detached_patches(repo)

    except ReleaseManagerError as e:
        # Handle validation errors (branch, clean, sync, etc.)
        click.echo(f"❌ {utils.Color.red('Release preparation failed:')}", err=True)
        click.echo(f"   {str(e)}", err=True)
        sys.exit(1)

    except ReleaseFileError as e:
        # Handle file errors (missing schema, stage exists, etc.)
        click.echo(f"❌ {utils.Color.red('File error:')}", err=True)
        click.echo(f"   {str(e)}", err=True)
        sys.exit(1)

    except ReleaseVersionError as e:
        # Handle version errors (invalid format, calculation, etc.)
        click.echo(f"❌ {utils.Color.red('Version error:')}", err=True)
        click.echo(f"   {str(e)}", err=True)
        sys.exit(1)


@release.command('promote')
@click.argument('target', type=click.Choice(['rc', 'prod', 'hotfix'], case_sensitive=False))
def release_promote(target: str) -> None:
    """
    Promote a release to RC, production, or hotfix.

    rc and prod promote the smallest release in preparation (the smallest
    X.Y.Z with a .hop/releases/X.Y.Z-patches.toml): releases reach
    production in order. hotfix promotes the production version reopened
    by `release hotfix`. All three rebuild the database from the
    production schema and apply the release's patches before committing
    anything.

    \b
    TARGET:
        rc      Release candidate: writes X.Y.Z-rcN.txt (the staged patches)
                on ho-release/X.Y.Z and tags it vX.Y.Z-rcN. Optional; may
                be repeated. Once there is one, the release reaches
                production as its last one: prod is refused if a patch was
                staged since, or if a hotfix reached production since.
        prod    Production: candidate patches are detached first, once you
                agree (their branches become ho-detached/<id>). Then merges
                ho-release/X.Y.Z into ho-prod, writes schema-X.Y.Z.sql,
                data-X.Y.Z.sql and X.Y.Z.txt, tags vX.Y.Z, creates
                ho-prod-X.Y.Z (the three latest are kept), and deletes
                ho-release/X.Y.Z and the ho-staged/* branches of the
                release.
        hotfix  Production of the version reopened by `release hotfix`,
                as X.Y.Z.postN, the way prod does it: refused while a
                candidate patch is left. Merges ho-release/X.Y.Z into
                ho-prod, writes schema-X.Y.Z.postN.sql,
                data-X.Y.Z.postN.sql and X.Y.Z.postN.txt, tags
                vX.Y.Z.postN, creates ho-prod-X.Y.Z.postN, and deletes
                ho-release/X.Y.Z and the ho-staged/* branches of the
                hotfix.

    \b
    Examples:
        $ half_orm dev release promote rc
        $ half_orm dev release promote prod
        $ half_orm dev release promote hotfix
    """
    try:
        # Get repository instance
        repo = Repo()
        release_mgr = repo.release_manager

        # Delegate to ReleaseManager
        click.echo(f"Promoting release to {target.upper()}...")
        click.echo()

        # ReleaseManager auto-detects which version to promote
        if target.lower() == 'rc':
            result = release_mgr.promote_to_rc()
        elif target.lower() == 'hotfix':
            result = release_mgr.promote_to_hotfix()
        else:  # prod
            result = release_mgr.promote_to_prod()

        # Display success message
        click.echo(f"✓ {utils.Color.green('Success!')}")
        click.echo()

        # Target-specific output
        if target.lower() == 'rc':
            # RC promotion output
            click.echo(f"  Version:  {utils.Color.bold(result['version'])}")
            click.echo(f"  Tag:      {utils.Color.bold(result['tag'])}")
            click.echo(f"  Branch:   {utils.Color.bold(result['branch'])}")
            click.echo()
            click.echo("📝 Next steps:")
            click.echo(f"  • Test RC thoroughly")
            click.echo(f"  • If fixes needed: {utils.Color.bold('half_orm dev patch create <patch_id>')}")
            click.echo(f"  • Deploy to production: {utils.Color.bold('half_orm dev release promote prod')}")
            click.echo()
            click.echo(f"ℹ️  You are now on {utils.Color.bold(result['branch'])} - patches will be merged here")

        elif target.lower() == 'hotfix':
            # Hotfix promotion output
            click.echo(f"  Version:     {utils.Color.bold(result['version'])}")
            click.echo(f"  Hotfix tag:  {utils.Color.bold(result['hotfix_tag'])}")
            click.echo(f"  Production branch: {utils.Color.bold(result['prod_branch'])}")
            click.echo()
            click.echo("📝 Next steps:")
            click.echo(f"  • Deploy to production servers: {utils.Color.bold('half_orm dev upgrade')}")
            click.echo(f"  • Another fix: {utils.Color.bold('half_orm dev release hotfix')}")
            click.echo()
            click.echo(f"ℹ️  You are on {utils.Color.bold('ho-prod')}; {result['branch']} was deleted")

        else:
            # Production promotion output
            click.echo(f"  Version:          {utils.Color.bold(result['version'])}")
            click.echo(f"  Tag:              {utils.Color.bold(result['tag'])}")
            deleted = result.get('deleted_branches', [])
            if deleted:
                click.echo(f"  Branches deleted: {utils.Color.bold(str(len(deleted)))}")
            click.echo()
            click.echo("📝 Next steps:")
            click.echo(f"  • Deploy to production servers")
            click.echo(f"  • Start next cycle: {utils.Color.bold('half_orm dev release create minor')}")

        click.echo()

    except ReleaseManagerError as e:
        raise click.ClickException(str(e))


@release.command('hotfix')
@click.argument('version', type=str, required=False)
@click.option(
    '--force-unstage', is_flag=True, default=False,
    help='Put the staged patches of the releases in preparation back to candidates')
def release_hotfix(version: Optional[str] = None, force_unstage: bool = False) -> None:
    """
    Reopen the production version for a hotfix.

    Recreates ho-release/X.Y.Z from the tag of the current production
    version (read from .hop/model/schema.sql): vX.Y.Z, or vX.Y.Z.postN
    after a hotfix. It replaces that branch if it exists, adds an empty
    X.Y.Z-patches.toml, and switches to it. Patches
    are then created and merged as usual, and the hotfix is published with
    `release promote hotfix`.

    VERSION is ignored: the current production version is always reopened.

    Refused while a release in preparation has staged patches: they were
    validated without the hotfix, which reaches production before them.
    With --force-unstage, they are put back to candidates instead, in the
    same push (see release create). A release with a release candidate is
    not in the way: its staged patches stay, it gets its own fix in its
    next release candidate, which it needs before production.

    \b
    Example:
        $ half_orm dev release hotfix
    """
    try:
        # Get repository instance
        repo = Repo()

        # Display context
        if version:
            click.echo(f"⚠️  Version parameter is ignored - will reopen current production version")
        click.echo("Reopening current production version for hotfix...")
        click.echo()

        # Delegate to ReleaseManager (auto-detects version)
        result = repo.release_manager.reopen_for_hotfix(force_unstage=force_unstage)

        # Display success message
        click.echo(f"✓ {utils.Color.green('Version reopened for hotfix successfully!')}")
        click.echo()
        click.echo(f"  Version:          {utils.Color.bold(result['version'])}")
        click.echo(f"  Branch:           {utils.Color.bold(result['branch'])}")
        click.echo(f"  Patches file:     {utils.Color.bold(result['patches_file'])}")
        click.echo()
        click.echo("📝 Next steps:")
        click.echo(f"  • Create patches: {utils.Color.bold('half_orm dev patch create <patch_id>')}")
        click.echo(f"  • Merge patches: {utils.Color.bold('git checkout ho-patch/<patch_id> && half_orm dev patch merge')}")
        click.echo(f"  • Promote hotfix: {utils.Color.bold('half_orm dev release promote hotfix')}")
        click.echo()
        click.echo(f"ℹ️  You are now on {utils.Color.bold(result['branch'])} - patches will be merged here")
        click.echo()

    except ReleaseManagerError as e:
        raise click.ClickException(str(e))


@release.command('apply')
@click.option(
    '--skip-tests',
    is_flag=True,
    help='Skip running pytest after applying patches'
)
def release_apply(skip_tests: bool) -> None:
    """
    Test the whole release, candidate patches included.

    Run from ho-release/X.Y.Z, X.Y.Z being the smallest release in
    preparation. On a temporary branch ho-validate/release-X.Y.Z, merges the
    branches of the candidate patches, rebuilds the database from the
    production schema, applies every patch of the release (staged and
    candidates), regenerates the code and runs pytest. The release branch
    is left unchanged; the temporary branch is deleted.

    \b
    Examples:
        $ half_orm dev release apply
        $ half_orm dev release apply --skip-tests
    """
    try:
        # Get repository instance
        repo = Repo()
        release_mgr = repo.release_manager

        # Display context
        click.echo("🔄 Applying all release patches for integration testing...")
        click.echo()

        # Apply release
        result = release_mgr.apply_release(run_tests=not skip_tests)

        # Display results
        version = result['version']
        patches = result['patches_applied']
        candidates = result.get('candidates_merged', [])
        patch_count = len(patches)

        click.echo(f"✓ {utils.Color.green('Patches applied successfully!')}")
        click.echo()
        click.echo(f"  Version:  {utils.Color.bold(version)}")
        click.echo(f"  Patches:  {utils.Color.bold(str(patch_count))}")
        if candidates:
            click.echo(f"  Candidates merged: {utils.Color.bold(str(len(candidates)))}")
        click.echo()

        # Show candidates merged (simulated merges)
        if candidates:
            click.echo("  Candidate branches merged (simulated):")
            for patch_id in candidates:
                click.echo(f"    • ho-patch/{patch_id}")
            click.echo()

        # Show patches applied
        if patches:
            click.echo("  Applied patches (SQL):")
            for patch_id in patches:
                click.echo(f"    • {patch_id}")
            click.echo()

        # Show test results
        if skip_tests:
            click.echo(f"⚠️  {utils.Color.bold('Tests skipped')} (--skip-tests flag)")
        elif result['tests_passed'] is None:
            click.echo(f"⚠️  {utils.Color.bold('Tests not run')} (pytest not found)")
        elif result['tests_passed']:
            click.echo(f"✓ {utils.Color.green('Tests passed!')}")
        else:
            click.echo(f"✗ {utils.Color.red('Tests failed!')}")
            click.echo()
            click.echo("Test output:")
            click.echo(result['test_output'])
            sys.exit(1)

        click.echo()
        click.echo("📝 Next steps:")
        if result['tests_passed'] or result['tests_passed'] is None:
            click.echo(f"  • Promote to RC: {utils.Color.bold('half_orm dev release promote rc')}")
        else:
            click.echo(f"  • Fix failing tests")
            click.echo(f"  • Re-run: {utils.Color.bold('half_orm dev release apply')}")

    except ReleaseManagerError as e:
        click.echo(f"❌ {utils.Color.red('Release apply failed:')}", err=True)
        click.echo(f"   {str(e)}", err=True)
        sys.exit(1)


@release.command('attach-patch')
@click.argument('patch_id', type=str)
@click.option('--force', '-f', is_flag=True, help='Skip confirmation prompt')
def release_attach_patch(patch_id: str, force: bool) -> None:
    """
    Attach a detached patch to the current release.

    Run from ho-release/X.Y.Z. Adds PATCH_ID to the release as a candidate,
    moves Patches/detached/PATCH_ID back to Patches/, renames ho-detached/
    PATCH_ID to ho-patch/PATCH_ID and merges the release branch into it.

    \b
    Examples:
        $ half_orm dev release attach-patch 123-feature
        $ half_orm dev release attach-patch 123-feature --force
    """
    try:
        repo = Repo()

        # Must be on ho-release/* branch
        current_branch = repo.hgit.branch
        if not current_branch.startswith('ho-release/'):
            click.echo(
                f"❌ {utils.Color.red('Must be on ho-release/X.Y.Z branch.')}",
                err=True
            )
            click.echo(
                f"   Current branch: {current_branch}",
                err=True
            )
            sys.exit(1)

        version = current_branch.replace('ho-release/', '')

        # Accept full branch name or short patch ID
        for prefix in ('ho-detached/', 'ho-patch/'):
            if patch_id.startswith(prefix):
                patch_id = patch_id[len(prefix):]

        # Checked again under the lock: say it before asking for a confirmation.
        repo.check_ready_to_change_origin()

        # Confirmation
        if not force:
            click.echo(f"Attaching patch '{patch_id}' to release {version}")
            click.echo("This will:")
            click.echo(f"  • Add patch to {version}-patches.toml as candidate")
            click.echo(f"  • Move directory from Patches/detached/{patch_id}/ to Patches/{patch_id}/")
            click.echo(f"  • Rename branch ho-detached/{patch_id} → ho-patch/{patch_id}")
            click.echo(f"  • Merge ho-release/{version} into ho-patch/{patch_id}")
            if not click.confirm("Continue?", default=True):
                click.echo("Cancelled.")
                return

        # Execute attach
        result = repo.patch_manager.attach_patch(patch_id, version)

        click.echo(utils.Color.green(
            f"✓ Patch '{patch_id}' attached to release {version}"
        ))
        click.echo(f"  Status: candidate")
        click.echo(f"  Directory: {result['patch_path']}")
        click.echo(f"  Branch: {result.get('branch')}")
        if result.get('rebased_without'):
            click.echo(
                f"  Branch rebased without {', '.join(result['rebased_without'])}: "
                f"merged into a release, not into ho-release/{version}.\n"
                f"  Its clones follow at their next half_orm dev command that changes "
                f"the origin; then `half_orm dev patch apply`, and commit what it changes.")
        merge = result.get('merge') or {}
        if merge.get('status') == 'conflict':
            click.echo(f"⚠️  {utils.Color.red(merge['message'])}", err=True)
        elif merge.get('status') == 'merged':
            click.echo(f"  Branch updated with ho-release/{version}")

    except PatchManagerError as e:
        click.echo(f"❌ {utils.Color.red(str(e))}", err=True)
        sys.exit(1)
