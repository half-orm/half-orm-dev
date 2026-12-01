"""
Migration 2.0.0a6 — duplicated or nested patch directories reported (#62)

Before 2.0.0a5, moving a patch directory (Patches/<id> → staged/ or
orphaned/, and back) reached the other branches by a sync that copied the
new path without removing the old one: some branches can hold the same
patch at two paths. A move into an existing directory nested it
(Patches/staged/<id>/<id>).

The moves now refuse an existing destination. This migration lists, for
ho-prod and every active branch, the patches found at two paths or nested,
read from git (no checkout). Nothing is removed: which copy is right is the
developer's call.

Self-contained on purpose: the leftovers it looks for come from old
versions only, so this code lives here and nowhere else.
"""

from pathlib import PurePosixPath

from git.exc import GitCommandError

PATCHES = 'Patches'
SUBDIRS = ('staged', 'orphaned')


def get_description():
    return "report duplicated or nested patch directories (#62)"


def anomalies(git_repo, ref):
    """Duplicated or nested patch directories of `ref`, one line each."""
    try:
        listing = git_repo.git.ls_tree('-r', '-d', '--name-only', ref, '--', PATCHES)
    except GitCommandError:
        return []
    directories = set(listing.splitlines())

    locations = {}
    for directory in sorted(directories):
        parts = PurePosixPath(directory).parts[1:]
        if len(parts) == 1 and parts[0] not in SUBDIRS:
            patch_id = parts[0]
        elif len(parts) == 2 and parts[0] in SUBDIRS:
            patch_id = parts[1]
        else:
            continue
        locations.setdefault(patch_id, []).append(directory)

    found = []
    for patch_id, paths in sorted(locations.items()):
        if len(paths) > 1:
            found.append(f"{patch_id} duplicated: {', '.join(paths)}")
        for path in paths:
            if f"{path}/{patch_id}" in directories:
                found.append(f"{patch_id} nested: {path}/{patch_id}")
    return found


def report(repo):
    """The anomalies of ho-prod and every active branch; '' if none."""
    hgit = repo.hgit
    git_repo = hgit._HGit__git_repo
    status = hgit.get_active_branches_status()
    branches = ['ho-prod']
    for kind in ('release_branches', 'patch_branches'):
        branches.extend(b['name'] for b in status.get(kind, []))

    lines = []
    for branch in dict.fromkeys(branches):
        ref = branch if hgit.branch_exists(branch) else f"origin/{branch}"
        found = anomalies(git_repo, ref)
        if found:
            lines.append(f"  {branch}")
            lines.extend(f"    • {line}" for line in found)
    if not lines:
        return ''
    return '\n'.join([
        "  ⚠️  Patch directories duplicated or nested "
        "(a single Patches/[staged/|orphaned/]<id> expected):",
        *lines,
        "  Keep the copy matching the patch status in .hop/releases/ "
        "(git rm -r the other, or move the nested one up), commit, push.",
    ])


def migrate(repo):
    try:
        text = report(repo)
    except Exception as e:
        # A report: it never blocks the migration.
        print(f"  ⚠️  Patch directories not checked: {e}")
        return {}
    if text:
        print(text)
    return {}
