# Detached patches

A candidate patch that will not make it into its release is **detached**: it
leaves the release, but keeps its work, until it is attached to a release
again.

## Detach

```bash
half_orm dev patch detach                 # the patch of the current branch
half_orm dev patch detach 9-later
```

The patch leaves the release, its directory moves to
`Patches/detached/9-later/`, and its branch
`ho-patch/9-later` is renamed `ho-detached/9-later`, with the commits you had
not pushed yet. All of it is published in one push, or nothing is.

The `ho-detached/*` branch is frozen: it no longer receives
commits, and the commit hook refuses commits on it. To also block
force-pushes, protect `ho-detached/*` on your Git forge.

`release promote prod` detaches the candidates still in the release, once you
agree: a release reaches production with its staged patches only.

## Attach

From the branch of the release that should receive it:

```bash
git checkout ho-release/1.5.0
half_orm dev release attach-patch 9-later
```

The patch becomes a candidate of 1.5.0, its directory moves back to
`Patches/9-later/`, its branch is renamed `ho-patch/9-later` and the release
branch is merged into it, so that it starts from the release as it stands.
All of it is published in one push, or nothing is.

A detached branch can hold another patch that was merged into a release but
that 1.5.0 does not hold: one put back to candidates by `--force-unstage`
while it was detached (see [Team collaboration](team.md)), or one staged in
the release it was detached from. Merged as it is, it would bring that patch
into 1.5.0 without it ever being merged there: the branch is first rebased
without it (its own commits replayed, without the merges of the release
branch), and its owner's clone follows at its next `half_orm dev` command
that changes the origin; then `patch apply` on it. If a commit of the branch
conflicts without the other patch in code you wrote, nothing is done.

`release create` lists the detached patches, but never attaches them by
itself.
