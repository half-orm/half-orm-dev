"""
The names that tell the status of a patch: the prefix of its branch, its
directory under Patches/.
"""

#: Branch of a patch in development (candidate of a release).
PATCH_BRANCH_PREFIX = "ho-patch/"
# A merged patch: its branch, kept until the release reaches production.
STAGED_BRANCH_PREFIX = "ho-staged/"
#: Branch of a detached patch: frozen, left out of the .hop/
#: sync, renamed back to ho-patch/ when the patch is attached again.
DETACHED_BRANCH_PREFIX = "ho-detached/"
#: Directory of the detached patches, under Patches/.
DETACHED_DIR = "detached"
#: Its name before 2.0.0a7 (#66). The migration renames it on ho-prod and
#: the active branches; a ho-detached/ branch, frozen, still has it.
# compat(2.0.0a7, #66): branches frozen before 2.0.0a7 have Patches/orphaned/.
LEGACY_DETACHED_DIR = "orphaned"
