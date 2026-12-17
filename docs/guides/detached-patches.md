# Detached patches

A candidate patch that will not make it into its release is **detached**: it
leaves the release, but keeps its work, until it is attached to a release
again.

## Detach

```bash
half_orm dev patch detach                 # the patch of the current branch
half_orm dev patch detach 9-later
```

The patch is removed from `X.Y.Z-patches.toml`, its directory moves to
`Patches/detached/9-later/` on `ho-prod` and the release branches (never on
the patch branches of the other developers), and its branch
`ho-patch/9-later` is renamed `ho-detached/9-later`.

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

`release create` lists the detached patches, but never attaches them by
itself.
