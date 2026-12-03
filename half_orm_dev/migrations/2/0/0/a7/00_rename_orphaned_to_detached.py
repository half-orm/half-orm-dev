"""
Migration 2.0.0a7 — Patches/orphaned/ is Patches/detached/ (#66)

A detached patch was detached everywhere (patch detach, its ho-detached/<id>
branch, the documentation) except on disk, where its directory was
Patches/orphaned/<id>/ and its status "orphaned".

This migration renames the directory on ho-prod, then on every active
branch with that branch's own content (the sync does not copy ho-prod's).
A patch already at Patches/detached/<id> on a branch is left at both paths
and reported: which copy is right is the developer's call.

The ho-detached/<id> branches are frozen and keep Patches/orphaned/<id>:
`release attach-patch` takes the directory from either name.
"""

OLD = 'Patches/orphaned'
NEW = 'Patches/detached'


def get_description():
    return "rename Patches/orphaned/ to Patches/detached/ (#66)"


def migrate(repo):
    left = repo.move_directory_contents(OLD, NEW)
    if left:
        print(f"  ⚠️  Left in {OLD}/ on ho-prod (move them by hand):")
        for line in left:
            print(f"    • {line}")
    return {'moved_paths': [(OLD, NEW)], 'left': left}
