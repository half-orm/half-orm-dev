# Git origin and mirrors

The origin repository is recorded in `.hop/config` (`git_origin`) at `init`.
half-orm-dev pushes to it, reserves patch numbers and takes its locks there.

## Working locally, without a Git server

The origin can be a bare repository on the same disk: half-orm-dev keeps its
patch number reservations and branch locks there, as it would on a server.

```bash
git init --bare ~/repos/myproject.git
half_orm dev init myproject --git-origin ~/repos/myproject.git
```

The bare repository is then your only copy besides the working tree: back
it up.

## Changing the origin

To move the project to a server, create an empty repository there, then:

```bash
half_orm dev set-git-origin git@github.com:user/myproject.git
```

`set-git-origin` pushes the branches (`ho-*`) and tags of the project to the
new origin, with the new address in `.hop/config` and in the `Homepage` of
`pyproject.toml` (on `ho-prod` and the release branches), in one atomic push.
Then your clone follows. A local origin gives `pyproject.toml` no `Homepage`
(setuptools only accepts a URL); `set-git-origin` adds it.

Nothing is changed, anywhere, when the new origin cannot be reached, refuses
the push, or holds something else than the project. It must be empty, or have
the same branches, up to date or behind: a project you pushed there by hand,
for instance.

The old origin is told of the move. In every other clone, production and
staging servers included, the next command that reads it stops and says what
to run:

```bash
git remote set-url origin git@github.com:user/myproject.git && git fetch --prune
```

Commits of a patch branch that were not pushed to the old origin stay in
their clone: push them once it follows the new one.

If the old origin is gone, `--without-old-origin` moves what your clone
fetched from it last. What others pushed there since is missing, and their
clones are not told.

## Mirrors

A clone whose own `origin` is not the `git_origin` of `.hop/config` is a
*mirror*: for instance a `git clone` of a colleague's working tree, to apply
their patch on another machine. A mirror runs `patch apply`, `check` and
`restore`, and its `ho-patch/*` branch can be committed to with git, but
half-orm-dev pushes nothing from it: reserving a patch number, merging,
releasing and migrating are refused there, with a message naming both
repositories.

The same repository written another way (SSH or HTTPS, with or without
`.git`, path or `file://`) is still the reference.
