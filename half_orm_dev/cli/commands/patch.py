"""
Patch command group - Unified patch development and management.

Groups all patch-related commands under 'half_orm dev patch':
- patch create: Create a patch: its branch, its directory, its release
- patch apply: Rebuild the database with the current patch
- patch merge: Merge the current patch into its release, once validated
- patch detach: Detach a candidate patch from its release
"""

import os
import sys

import click
from pathlib import Path
from typing import Optional

from half_orm_dev.repo import Repo
from half_orm_dev.patch_manager import PatchManagerError
from half_orm_dev.release_manager import ReleaseManagerError
from half_orm import utils


@click.group()
def patch():
    """
    Patch development and management commands.

    A patch is a database change: the SQL and Python files of
    Patches/<patch_id>/, developed on the branch ho-patch/<patch_id>, as a
    candidate of a release until it is merged.

    \b
    Common workflow:
        1. half_orm dev patch create <patch_id>
        2. half_orm dev patch apply, then commit
        3. half_orm dev patch merge
    """
    pass


@patch.command('create')
@click.argument('patch_id', type=str)
@click.option(
    '--description', '-d',
    type=str,
    default=None,
    help='Optional description for the patch'
)
@click.option(
    '--before',
    type=str,
    default=None,
    help='Insert patch before this patch ID in the application order'
)
@click.option(
    '--release', 'release',
    type=str,
    default=None,
    help='Release in progress (X.Y.Z) the patch goes into'
)
@click.option(
    '--new-release', 'new_release',
    type=click.Choice(['patch', 'minor', 'major'], case_sensitive=False),
    default=None,
    help='Create a release of this level for the patch'
)
def patch_create(
    patch_id: str,
    description: Optional[str] = None,
    before: Optional[str] = None,
    release: Optional[str] = None,
    new_release: Optional[str] = None,
) -> None:
    """
    Create a patch: its branch, its directory, its place in a release.

    PATCH_ID starts with a number, reserved on the origin repository so that
    no one else takes it (e.g. 456 or 456-user-auth; the number usually is
    the issue the patch closes). The patch is added as a candidate to a
    release, the branch ho-patch/PATCH_ID is created from the release branch
    with its directory Patches/PATCH_ID/, and you are switched to it.

    \b
    Release of the patch:
    • On ho-release/X.Y.Z: release X.Y.Z.
    • Elsewhere, interactively: on a patch branch, its release is offered
      first; otherwise the releases in progress are listed to choose
      from, or, when there is none, the creation of one is offered.
    • --release X.Y.Z or --new-release LEVEL choose up front, from any
      branch. Without a terminal and off a release branch, one of them
      is required.

    \b
    Examples:
        $ half_orm dev patch create 456
        $ half_orm dev patch create 456-user-auth -d "Add user authentication"
        Insert before another patch (application order):
        $ half_orm dev patch create 457-hotfix --before 456-user-auth
        In release 1.4.0, from any branch:
        $ half_orm dev patch create 458-fix --release 1.4.0
        In a new minor release:
        $ half_orm dev patch create 459-feature --new-release minor
    """
    try:
        # Get repository instance
        repo = Repo()

        # Choose the release and check out its branch
        repo.patch_manager.select_release_for_new_patch(
            patch_id, release=release,
            new_release=new_release.lower() if new_release else None,
            interactive=sys.stdin.isatty(),
        )

        # Delegate to PatchManager
        result = repo.patch_manager.create_patch(patch_id, description, before=before)

        # Display success message
        click.echo(f"✓ Created patch branch: {utils.Color.bold(result['branch_name'])}")
        patch_dir = os.path.relpath(result['patch_dir'], repo.base_dir)
        click.echo(f"✓ Created patch directory: {utils.Color.bold(patch_dir)}")
        click.echo(f"✓ Added to candidates: {utils.Color.bold('.hop/releases/' + result['version'] + '-patches.toml')}")
        click.echo(f"✓ Switched to branch: {utils.Color.bold(result['on_branch'])}")
        click.echo()
        click.echo("📝 Next steps:")
        click.echo(f"  1. Add SQL/Python files to {patch_dir}/")
        click.echo(f"  2. Run: {utils.Color.bold('half_orm dev patch apply')}")
        click.echo("  3. Test your changes")
        click.echo(f"  4. Run: {utils.Color.bold('half_orm dev patch merge')} (when ready to integrate)")

    except PatchManagerError as e:
        raise click.ClickException(str(e))


@patch.command('apply')
@click.option(
    '--from-dump',
    type=click.Path(exists=True, dir_okay=False, resolve_path=True),
    help='Restore from pg_dump SQL file instead of schema.sql. '
         'Useful for testing with production data.'
)
def patch_apply(from_dump: Optional[str]) -> None:
    """
    Rebuild the database with the current patch, and regenerate the code.

    Run from ho-patch/PATCH_ID. Restores the database from the production
    schema (.hop/model/schema.sql and its data), applies the staged patches
    of the releases in preparation up to the patch's own (patch, then
    minor, then major), then the files of Patches/PATCH_ID/ in
    lexicographic order (.sql on the connection, .psql with psql, .py with
    the project's Python), and
    regenerates the halfORM classes of the package.

    Uncommitted business code in a module whose relation no longer exists
    stops the command before anything is changed: commit it or move it.

    With --from-dump, the database is restored from that pg_dump file and
    only the current patch is applied.

    \b
    Examples:
        $ half_orm dev patch apply
        $ half_orm dev patch apply --from-dump /path/to/prod_dump.sql
    """
    try:
        # Get repository instance
        repo = Repo()

        # Get current branch
        current_branch = repo.hgit.branch

        # Validate branch format
        if not current_branch.startswith('ho-patch/'):
            raise click.ClickException(
                f"Must be on ho-patch/* branch. Current branch: {current_branch}\n"
                f"Use: half_orm dev patch create <patch_id>"
            )

        # Extract patch_id from branch name
        patch_id = current_branch.replace('ho-patch/', '')

        # Display current context
        click.echo(f"✓ Current branch: {utils.Color.bold(current_branch)}")
        click.echo(f"✓ Detected patch: {utils.Color.bold(patch_id)}")
        if from_dump:
            click.echo(f"✓ Using dump file: {utils.Color.bold(from_dump)}")
        click.echo()

        # Delegate to PatchManager
        click.echo("Applying patch...")
        dump_path = Path(from_dump) if from_dump else None
        result = repo.patch_manager.apply_patch_complete_workflow(patch_id, from_dump=dump_path)

        # Display success
        click.echo(f"✓ {utils.Color.green('Patch applied successfully!')}")
        if result.get('used_dump'):
            click.echo(f"✓ Database restored from dump file")
        else:
            click.echo(f"✓ Database restored from model/schema.sql")
        click.echo()

        # Display applied files
        applied_files = result.get('applied_release_files', []) + result.get('applied_current_files', [])
        if applied_files:
            click.echo(f"✓ Applied {len(applied_files)} patch file(s):")
            for filename in applied_files:
                click.echo(f"  • {filename}")
            click.echo()
        else:
            click.echo("ℹ No patch files to apply (empty patch)")
            click.echo()

        # Display generated files
        if result['generated_files']:
            click.echo(f"✓ Generated {len(result['generated_files'])} Python file(s):")
            for filepath in result['generated_files']:
                click.echo(f"  • {filepath}")
            click.echo()
        else:
            click.echo("ℹ No Python files generated (no schema changes)")
            click.echo()

        # Undefined names: shown here, refused by patch merge (#77)
        for line in result.get('undefined_names', []):
            click.echo(line)
        if result.get('undefined_names'):
            click.echo()

        # The constraints no test names: a reminder, never a refusal
        for line in result.get('constraints_warning', []):
            click.echo(line)
        if result.get('constraints_warning'):
            click.echo()

        # Display next steps
        click.echo("📝 Next steps:")
        click.echo("  1. Review generated code")
        click.echo("  2. Implement business logic stubs")
        click.echo(f"  3. Run the tests: {utils.Color.bold('pytest')}")
        click.echo(f"""  4. Commit: {utils.Color.bold('git add . && git commit -m "Implement business logic"')}""")
        click.echo()

    except PatchManagerError as e:
        raise click.ClickException(str(e))


@patch.command('merge')
@click.option(
    '--force', '-f',
    is_flag=True,
    default=False,
    help='Skip confirmation prompt'
)
def patch_merge(force: bool) -> None:
    """
    Merge the current patch into its release, once validated.

    Run from ho-patch/PATCH_ID, with the work committed. On a temporary
    branch ho-validate/PATCH_ID, the patch is merged into the release branch,
    `patch apply` is run (it must change no file: generated code must be up
    to date) and then the tests. Only if all of this passes is the patch
    merged into ho-release/X.Y.Z, marked staged, its directory moved to
    Patches/staged/, and its branch renamed ho-staged/PATCH_ID. Otherwise
    nothing is committed.

    Refused while a smaller release is in preparation, even an empty one:
    promote it first. A staged patch is validated on top of the releases
    below it, which must not change afterwards.

    \b
    Examples:
        $ half_orm dev patch merge
        $ half_orm dev patch merge --force    (no confirmation)
    """
    try:
        repo = Repo()

        # Get all patch information from PatchManager
        info = repo.patch_manager.get_patch_close_info()

        # Checked again under the lock: say it before asking for a confirmation.
        repo.check_ready_to_change_origin()

        # Display context
        click.echo(f"Current branch: {utils.Color.bold(info['current_branch'])}")
        click.echo(f"Patch: {utils.Color.bold(info['patch_id'])}")
        click.echo()

        # Display README if exists
        if info['readme']:
            click.echo("━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━")
            click.echo(f"{utils.Color.bold('README.md:')}")
            click.echo(info['readme'])
            click.echo("━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━")
            click.echo()
        else:
            click.echo("ℹ No README.md found")
            click.echo()

        # Display files
        if info['files']:
            click.echo(f"{utils.Color.bold('Files:')}")
            for file_info in info['files']:
                file_type = ""
                if file_info['is_sql']:
                    file_type = " (SQL)"
                elif file_info['is_python']:
                    file_type = " (Python)"
                click.echo(f"  • {file_info['name']}{file_type}")
            click.echo()
        else:
            click.echo("ℹ No files in patch")
            click.echo()

        # Display synchronization status
        sync = info['sync_status']
        if sync['status'] == 'synced':
            click.echo(f"✓ {sync['message']}")
            click.echo()
        elif sync['status'] == 'behind':
            # The merge brings it up to date first, under the lock (#70).
            click.echo(f"ℹ {sync['message']}: it is brought up to date before the merge")
            click.echo()
        elif sync['status'] == 'diverged':
            # The merge would refuse it under the lock (#70): say it now.
            raise click.ClickException(
                f"{info['current_branch']} has diverged from origin/{info['current_branch']}.\n"
                f"Reconcile it first: git pull --rebase, then run the merge again."
            )
        elif sync['status'] in ('ahead', 'no_remote', 'fetch_failed', 'check_failed'):
            click.echo(f"ℹ {sync['message']}")
            click.echo()

        # Show what will happen
        click.echo(f"{utils.Color.bold('⚠ This will:')}")
        for i, action in enumerate(info['actions'], 1):
            click.echo(f"  {i}. {action}")
        click.echo()

        # Ask for confirmation (unless --force)
        if not force:
            if not click.confirm(f"Close patch {info['patch_id']}?", default=False):
                click.echo("Cancelled.")
                return

        # Execute merge
        click.echo()
        click.echo("Merging patch...")
        result = repo.patch_manager.merge_patch()

        # Display success message
        click.echo(f"✓ {utils.Color.green('Patch closed successfully!')}")
        click.echo()
        click.echo(f"  Version:         {utils.Color.bold(result['version'])}")
        click.echo(f"  Patches file:    {utils.Color.bold(result['patches_file'])}")
        click.echo(f"  Merged into:     {utils.Color.bold(result['merged_into'])}")

        if result.get('notified_branches'):
            click.echo(f"  Notified:        {len(result['notified_branches'])} active branch(es)")

        click.echo()
        click.echo("📝 Next steps:")
        click.echo(f"""  • Other developers: {utils.Color.bold(f'git pull && git merge origin/{result["merged_into"]}')}""")
        click.echo(f"  • Continue development: {utils.Color.bold('half_orm dev patch create <next_patch_id>')}")
        click.echo(f"  • Promote to RC: {utils.Color.bold('half_orm dev release promote rc')}")
        click.echo()

    except PatchManagerError as e:
        raise click.ClickException(str(e))


@patch.command('detach')
@click.argument('patch_id', type=str, required=False)
@click.option('--force', '-f', is_flag=True, help='Skip confirmation prompt')
def patch_detach(patch_id: Optional[str], force: bool) -> None:
    """
    Detach a candidate patch from its release.

    Removes the patch from its release, moves its directory to
    Patches/detached/, and renames its branch ho-patch/PATCH_ID to
    ho-detached/PATCH_ID: the branch is kept, frozen (no .hop/ sync, no
    commits), until `release attach-patch` attaches it to a release.

    Without PATCH_ID, detaches the patch of the current branch.

    \b
    Examples:
        $ half_orm dev patch detach
        $ half_orm dev patch detach 123-feature
        $ half_orm dev patch detach 123-feature --force
    """
    try:
        repo = Repo()

        # Auto-detect patch_id from current branch if not provided
        if not patch_id:
            branch = repo.hgit.branch
            if not branch.startswith('ho-patch/'):
                raise click.UsageError(
                    "Not on a patch branch. Provide PATCH_ID or checkout ho-patch/* branch."
                )
            patch_id = branch.replace('ho-patch/', '')

        # Get patch info for confirmation
        status_map = repo.patch_manager.get_patch_status_map()
        if patch_id not in status_map:
            click.echo(utils.Color.red(f"Patch '{patch_id}' not found"))
            raise click.Abort()

        patch_info = status_map[patch_id]
        version = patch_info.get('version', 'unknown')
        status = patch_info.get('status', 'unknown')

        # Check if patch can be detached
        if status == 'staged':
            click.echo(utils.Color.red(
                f"Cannot detach staged patch '{patch_id}'. "
                "Only candidate patches can be detached."
            ))
            raise click.Abort()

        if status == 'detached':
            click.echo(utils.Color.red(f"Patch '{patch_id}' is already detached."))
            raise click.Abort()

        # Checked again under the lock: say it before asking for a confirmation.
        repo.check_ready_to_change_origin()

        # Confirmation
        if not force:
            click.echo(f"Detaching patch '{utils.Color.bold(patch_id)}' from release {utils.Color.bold(version)}")
            click.echo()
            click.echo("This will:")
            click.echo(f"  • Remove patch from {version}-patches.toml")
            click.echo(f"  • Move directory to Patches/detached/{patch_id}/")
            click.echo(f"  • Rename git branch ho-patch/{patch_id} → ho-detached/{patch_id} (frozen)")
            click.echo()
            if not click.confirm("Continue?", default=True):
                click.echo("Cancelled.")
                return

        # Execute detach
        result = repo.patch_manager.detach_patch(patch_id)

        click.echo()
        click.echo(utils.Color.green(f"✓ Patch '{patch_id}' detached from release {version}"))
        click.echo(f"  Directory moved to: {result['detached_path']}")
        if result.get('branch'):
            click.echo(f"  Branch frozen as: {result['branch']}")
        click.echo()
        click.echo("To reattach later: half_orm dev release attach-patch <patch_id>")

    except PatchManagerError as e:
        click.echo(utils.Color.red(f"Error: {e}"), err=True)
        raise click.Abort()


@patch.command('unstage')
@click.argument('patch_id', type=str, required=False)
@click.option('--force', '-f', is_flag=True, help='Skip confirmation prompt')
def patch_unstage(patch_id: Optional[str], force: bool) -> None:
    """
    Put a staged patch back to candidates, to rework it.

    The patches staged after PATCH_ID were validated with it: they go back
    to candidates too, and are merged again (and validated again) after it.
    The release branch goes back to just before the staging of PATCH_ID;
    the patches staged before it stay. Their branches are ho-patch/<id>
    again; a patch branch that holds a patch put back is rebased without
    it, and the clones of its owner follow at their next command. All of it
    is published in one push, or nothing is. Not once the release has a
    release candidate.

    Without PATCH_ID, the patch of the current branch (ho-staged/<id> or
    ho-patch/<id>).

    \b
    Examples:
        $ half_orm dev patch unstage 123-feature
        $ half_orm dev patch unstage 123-feature --force
    """
    try:
        repo = Repo()
        if not patch_id:
            branch = repo.hgit.branch
            for prefix in ('ho-staged/', 'ho-patch/'):
                if branch.startswith(prefix):
                    patch_id = branch[len(prefix):]
            if not patch_id:
                raise click.UsageError(
                    "Not on a patch branch. Provide PATCH_ID or checkout ho-staged/<id>.")
        for prefix in ('ho-staged/', 'ho-patch/'):
            if patch_id.startswith(prefix):
                patch_id = patch_id[len(prefix):]

        version, patches = repo.patch_manager.unstage_plan(patch_id)

        # Checked again under the lock: say it before asking for a confirmation.
        repo.check_ready_to_change_origin()

        if not force:
            click.echo(f"Putting back to candidates in {utils.Color.bold(version)}:")
            for unstaged in patches:
                click.echo(f"  • {unstaged}")
            if len(patches) > 1:
                click.echo(f"The patches after {patch_id} were validated with it: "
                           f"each one is merged again after it (half_orm dev patch merge).")
            click.echo(f"ho-release/{version} goes back to just before the staging "
                       f"of {patch_id}.")
            if not click.confirm("Continue?", default=True):
                click.echo("Cancelled.")
                return

        result = repo.patch_manager.unstage_patch(patch_id)

        click.echo(utils.Color.green(
            f"✓ Put back to candidates in {result['version']}: {', '.join(result['patches'])}"))
        click.echo(result['report'])

    except PatchManagerError as e:
        click.echo(utils.Color.red(f"Error: {e}"), err=True)
        sys.exit(1)
